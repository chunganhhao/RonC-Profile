"""Exercise the CI layer check without invoking a Docker daemon."""

import io
import json
import runpy
import tarfile
from pathlib import Path

import pytest

audit = runpy.run_path(str(Path(__file__).resolve().parents[1] / "deploy/check-build-context.py"))


def archive(files, mode="w"):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode=mode) as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return output.getvalue()


def test_check_docker_save_finds_seed_even_under_another_name_in_a_deleted_layer(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    audit["seed"]()
    with pytest.raises(FileExistsError):
        audit["seed"]()
    marker = Path("src/assets/unrelated.png").read_bytes()
    layers = {
        "first/layer.tar": archive({"renamed": marker}, "w:gz"),
        "second/layer.tar": archive({"app/src/server.py": b"server", ".wh.renamed": b""}),
    }
    manifest = json.dumps([{"Layers": list(layers)}]).encode()
    with pytest.raises(SystemExit, match="Build context fixture"):
        audit["check"](io.BytesIO(archive({**layers, "manifest.json": manifest})))
    layers["first/layer.tar"] = archive({"unrelated": b"x" * len(marker)}, "w:gz")
    audit["check"](io.BytesIO(archive({**layers, "manifest.json": manifest})))
    layers["second/layer.tar"] = archive({})
    with pytest.raises(SystemExit, match="Missing app"):
        audit["check"](io.BytesIO(archive({**layers, "manifest.json": manifest})))
