#!/usr/bin/env python
"""Generate an Ed25519 key pair for QWeather JWT authentication.

Upload the PUBLIC key to the QWeather console (Project Management →
credentials); it hands back a Credential ID (JWT "kid") and a Project ID
(JWT "sub"). Keep the private key local — secrets/ is gitignored.

    uv run python scripts/generate_qweather_key.py
"""

import argparse
import os
import stat
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def public_key_fingerprint(public_pem: bytes) -> str:
    """SHA-256 the console displays: the PEM text minus the trailing newline."""
    import hashlib

    return hashlib.sha256(public_pem.decode().strip().encode()).hexdigest()


class Options(argparse.Namespace):
    out_dir: str = "secrets"
    name: str = "qweather_ed25519"
    force: bool = False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--out-dir", default="secrets", help="where to write the key pair")
    _ = parser.add_argument("--name", default="qweather_ed25519", help="base filename")
    _ = parser.add_argument("--force", action="store_true", help="overwrite an existing key")
    args = parser.parse_args(namespace=Options())

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    private_path = out_dir / f"{args.name}_private.pem"
    public_path = out_dir / f"{args.name}_public.pem"

    if private_path.exists() and not args.force:
        print(f"refusing to overwrite {private_path} (pass --force if you really mean it)")
        return 1

    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    # Create private key atomically with 0600 permissions to avoid TOCTOU exposure.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if not args.force:
        flags |= os.O_EXCL
    descriptor = os.open(private_path, flags, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(descriptor, "wb") as handle:
        _ = handle.write(private_pem)
        handle.flush()
        os.fsync(handle.fileno())
    _ = public_path.write_bytes(public_pem)

    print(public_pem.decode().strip())
    print()
    print(f"private key: {private_path} (mode 0600, keep it secret)")
    print(f"public key:  {public_path} — paste this into the QWeather console")
    # The console shows SHA-256 of the PEM text without its trailing newline;
    # compare it to confirm the right key landed there.
    print(f"SHA-256:     {public_key_fingerprint(public_pem)}")
    print("             (compare with the fingerprint shown in the console)")
    print()
    print("then set in .env:")
    print(f"  QWEATHER_JWT_PRIVATE_KEY_FILE={private_path}")
    print("  QWEATHER_JWT_KID=<Credential ID from the console>")
    print("  QWEATHER_JWT_SUB=<Project ID from the console>")
    return 0


if __name__ == "__main__":
    sys.exit(main())
