"""CI only: seed a disposable checkout, then inspect every layer of docker save."""

import json
import os
import sys
import tarfile
from pathlib import Path

FIXTURES = (
    "data/camoufox_data/example/cookies.sqlite",
    "vault-archived-20261229-010203-abcdef12/secrets_vault.json",
    ".ronc-vault-archived-20261229-010203-abcdef12-totp/original",
    ".totp_vault_demo.tmp",
    ".proxies_demo.tmp",
    ".ronc_vault_reset_pending.json",
    "totp_vault.json",
    "secrets_vault.json",
    ".env.local",
    "private.key",
    "unrelated.png",
    "src/assets/unrelated.png",
    "src/services/vault/export.roncvault.json",
    "chrome_engine/local.pem",
)
MARKER = b"RONC_SYNTHETIC_BUILD_CONTEXT_CANARY=1\n"


def seed():
    if os.getenv("GITHUB_ACTIONS") != "true":
        sys.exit("Only seed disposable CI checkouts")
    for name in FIXTURES:
        path = Path(name)
        if any(parent.is_symlink() for parent in path.parents):
            sys.exit(f"Refusing symlinked fixture directory: {name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(MARKER)


def check(stream):
    # Read the manifest, not just the final filesystem: later deletes hide leaks.
    with tarfile.open(fileobj=stream, mode="r:") as image:
        (manifest,) = json.load(image.extractfile("manifest.json"))
        found_server = False
        for name in manifest["Layers"]:
            with tarfile.open(fileobj=image.extractfile(name), mode="r|*") as layer:
                for item in layer:
                    if not item.isfile():
                        continue
                    if item.name.removeprefix("./") == "app/src/server.py":
                        found_server = True
                    if item.size == len(MARKER) and layer.extractfile(item).read() == MARKER:
                        sys.exit(f"Build context fixture in layer {name}: {item.name}")
        if not found_server:
            sys.exit("Missing app/src/server.py in saved image")


if __name__ == "__main__":
    if sys.argv[1:] == ["seed"]:
        seed()
    elif sys.argv[1:] == ["check"]:
        check(sys.stdin.buffer)
    else:
        sys.exit("Expected seed or check < saved-image.tar")
