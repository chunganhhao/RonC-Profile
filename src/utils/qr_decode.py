"""Cross-platform QR code decoder for images and macOS clipboard without mandatory extra deps."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile

MAX_QR_IMAGE_BYTES = 10 * 1024 * 1024

_JXA_JSON_MARKER = "__RONC_QR_JSON__:"

_MACOS_VISION_FILE_JXA = r"""
ObjC.import("Vision");
ObjC.import("Foundation");
function run(argv) {
  if (!argv || argv.length < 1) return "__RONC_QR_JSON__:" + JSON.stringify([]);
  var path = argv[0];
  var url = $.NSURL.fileURLWithPath(path);
  var req = $.VNDetectBarcodesRequest.alloc.init;
  req.symbologies = $.NSArray.arrayWithObject($.VNBarcodeSymbologyQR);
  var handler = $.VNImageRequestHandler.alloc.initWithURLOptions(url, $.NSDictionary.dictionary);
  var err = Ref();
  var ok = handler.performRequestsError($.NSArray.arrayWithObject(req), err);
  if (!ok) return "__RONC_QR_JSON__:" + JSON.stringify([]);
  var results = req.results;
  var out = [];
  if (results) {
    for (var i = 0; i < results.count; i++) {
      var s = results.objectAtIndex(i).payloadStringValue;
      if (s && !s.isNil()) {
        var val = ObjC.unwrap(s);
        if (val) out.push(val);
      }
    }
  }
  return "__RONC_QR_JSON__:" + JSON.stringify(out);
}
"""

_MACOS_CLIPBOARD_JXA = r"""
ObjC.import("AppKit");
ObjC.import("Vision");
ObjC.import("Foundation");
function run(argv) {
  var maxBytes = (argv && argv.length > 0) ? parseInt(argv[0], 10) : 10485760;
  var pb = $.NSPasteboard.generalPasteboard;
  var imgData = pb.dataForType($.NSPasteboardTypePNG);
  if (!imgData || imgData.isNil()) {
    imgData = pb.dataForType($.NSPasteboardTypeTIFF);
  }
  if (imgData && !imgData.isNil() && imgData.length > 0) {
    if (imgData.length > maxBytes) {
      return "__RONC_QR_JSON__:" + JSON.stringify({ kind: "too_large", size: Number(imgData.length), payloads: [] });
    }
    var req = $.VNDetectBarcodesRequest.alloc.init;
    req.symbologies = $.NSArray.arrayWithObject($.VNBarcodeSymbologyQR);
    var handler = $.VNImageRequestHandler.alloc.initWithDataOptions(imgData, $.NSDictionary.dictionary);
    var err = Ref();
    var ok = handler.performRequestsError($.NSArray.arrayWithObject(req), err);
    if (ok && req.results) {
      var out = [];
      for (var i = 0; i < req.results.count; i++) {
        var s = req.results.objectAtIndex(i).payloadStringValue;
        if (s && !s.isNil()) {
          var val = ObjC.unwrap(s);
          if (val) out.push(val);
        }
      }
      if (out.length > 0) {
        return "__RONC_QR_JSON__:" + JSON.stringify({ kind: "image", payloads: out });
      }
    }
  }
  var txt = pb.stringForType($.NSPasteboardTypeString);
  if (txt && !txt.isNil()) {
    var str = ObjC.unwrap(txt);
    if (str && (str.toLowerCase().indexOf("otpauth://") !== -1 || str.toLowerCase().indexOf("otpauth-migration://") !== -1)) {
      return "__RONC_QR_JSON__:" + JSON.stringify({ kind: "text", payloads: [str] });
    }
  }
  return "__RONC_QR_JSON__:" + JSON.stringify({ kind: "none", payloads: [] });
}
"""


def _parse_jxa_json(stdout: str, default: str):
    """Parse JSON payload from osascript stdout, ignoring noisy Vision/CoreML VM diagnostics."""
    raw = stdout or ""
    if _JXA_JSON_MARKER in raw:
        payload = raw.rsplit(_JXA_JSON_MARKER, 1)[1].strip()
    else:
        payload = raw.strip() or default
    return json.loads(payload)


class QRDecodeError(RuntimeError):
    """Base error for QR decoding failures."""


class QRDecodeUnavailableError(QRDecodeError):
    """Raised when no QR decoding backend is available on the current host."""


class QRNotFoundError(QRDecodeError):
    """Raised when decoding succeeded but no QR code was found."""


def _try_zxing(data: bytes) -> list[str] | None:
    try:
        from io import BytesIO

        import zxingcpp  # type: ignore[import-not-found]
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        with Image.open(BytesIO(data)) as img:
            results = zxingcpp.read_barcodes(img)
    except Exception as exc:
        raise QRDecodeError(f"Could not decode image: {exc}") from exc
    return [r.text for r in results if getattr(r, "text", None)]


def _try_cv2(data: bytes) -> list[str] | None:
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        arr = np.frombuffer(data, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return []
        detector = cv2.QRCodeDetector()
        ok, decoded_info, _points, _straight = detector.detectAndDecodeMulti(img)
        if ok and decoded_info:
            return [s for s in decoded_info if s]
        single, _pts, _st = detector.detectAndDecode(img)
        return [single] if single else []
    except Exception as exc:
        raise QRDecodeError(f"Could not decode image: {exc}") from exc


def _try_pyzbar(data: bytes) -> list[str] | None:
    try:
        from io import BytesIO

        from PIL import Image  # type: ignore[import-not-found]
        from pyzbar.pyzbar import decode as zbar_decode  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        with Image.open(BytesIO(data)) as img:
            results = zbar_decode(img)
    except Exception as exc:
        raise QRDecodeError(f"Could not decode image: {exc}") from exc
    out: list[str] = []
    for r in results:
        raw = getattr(r, "data", b"")
        if raw:
            out.append(raw.decode("utf-8", errors="replace"))
    return out


def _try_macos_vision(data: bytes) -> list[str] | None:
    if sys.platform != "darwin":
        return None
    fd, tmp_path = tempfile.mkstemp(prefix="ronc_qr_", suffix=".img")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        proc = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", _MACOS_VISION_FILE_JXA, tmp_path],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            raise QRDecodeError(
                f"macOS Vision QR decoder failed: {(proc.stderr or proc.stdout).strip()[:200]}"
            )
        parsed = _parse_jxa_json(proc.stdout, "[]")
        if not isinstance(parsed, list):
            return []
        return [str(item) for item in parsed if item]
    except subprocess.TimeoutExpired as exc:
        raise QRDecodeError("QR decoding timed out") from exc
    except json.JSONDecodeError as exc:
        raise QRDecodeError(f"Malformed QR decoder output: {exc}") from exc
    finally:
        if os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def decode_qr_image_bytes(data: bytes) -> list[str]:
    """Decode QR code payloads from raw image bytes using available local backends."""
    if not data or not isinstance(data, (bytes, bytearray)):
        raise ValueError("Empty image payload")
    raw = bytes(data)
    if len(raw) > MAX_QR_IMAGE_BYTES:
        raise ValueError("Image exceeds 10 MB limit")

    backend_ran = False
    for decoder in (_try_zxing, _try_cv2, _try_pyzbar, _try_macos_vision):
        res = decoder(raw)
        if res is not None:
            backend_ran = True
            cleaned = [s.strip() for s in res if s and s.strip()]
            if cleaned:
                return cleaned

    if not backend_ran:
        raise QRDecodeUnavailableError(
            "No local QR decoder available (install zxing-cpp/opencv-python/pyzbar or use macOS/Chrome)"
        )
    raise QRNotFoundError("No QR code found in image")


def decode_qr_from_clipboard_macos() -> tuple[list[str], str]:
    """Inspect macOS pasteboard for a QR screenshot/image or OTP URI string."""
    if sys.platform != "darwin":
        raise QRDecodeUnavailableError("Clipboard QR image scanning is only supported on macOS")
    try:
        proc = subprocess.run(
            [
                "osascript",
                "-l",
                "JavaScript",
                "-e",
                _MACOS_CLIPBOARD_JXA,
                str(MAX_QR_IMAGE_BYTES),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise QRDecodeError("Clipboard QR scan timed out") from exc
    if proc.returncode != 0:
        raise QRDecodeError(
            f"Clipboard QR scan failed: {(proc.stderr or proc.stdout).strip()[:200]}"
        )
    try:
        info = _parse_jxa_json(proc.stdout, "{}")
    except json.JSONDecodeError as exc:
        raise QRDecodeError(f"Malformed clipboard QR output: {exc}") from exc
    kind = str(info.get("kind") or "none")
    if kind == "too_large":
        raise ValueError("Image exceeds 10 MB limit")
    payloads = [str(p).strip() for p in (info.get("payloads") or []) if str(p).strip()]
    if kind in ("image", "text") and payloads:
        return payloads, kind
    raise QRNotFoundError("No QR image or otpauth:// URI found in clipboard")
