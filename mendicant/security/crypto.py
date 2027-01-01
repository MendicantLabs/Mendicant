"""AES-256-GCM secret encryption for SQL columns (PRD 6.1 and FR-SEC-03).

Master key resolution order:
1. ``MENDICANT_SECRET_KEY`` env var (32-byte raw/hex/base64 or arbitrary
   passphrase stretched via SHA-256 with domain separation).
2. Docker secret file ``/run/secrets/mendicant_secret_key``.
3. Auto-generated ``secret.key`` inside the Mendicant data dir (mode 0600).

Backing up only the SQLite DB without the key file loses decryptability.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_DOMAIN = b"mendicant-master-key-v1\x00"
_cache_source: str | None = None
_cache_key: bytes | None = None


def _decode_key_material(raw: bytes) -> bytes:
    raw = raw.strip()
    try:
        text = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        text = ""
    if len(text) == 64:
        try:
            b = bytes.fromhex(text)
            if len(b) == 32:
                return b
        except ValueError:
            pass
    if text:
        for decoder in (base64.urlsafe_b64decode, base64.b64decode):
            try:
                padded = text + "=" * (-len(text) % 4)
                b = decoder(padded.encode("ascii"))
                if len(b) == 32:
                    return b
            except (ValueError, binascii.Error):
                pass
    if len(raw) == 32:
        return raw
    return hashlib.sha256(_DOMAIN + raw).digest()


def _key_file_path() -> Path:
    from mendicant.db.base import default_data_dir

    configured = os.environ.get("MENDICANT_SECRET_KEY_FILE")
    if configured:
        return Path(configured).expanduser().resolve()
    return default_data_dir() / "secret.key"


def master_key_source() -> str:
    if os.environ.get("MENDICANT_SECRET_KEY", "").strip():
        return "env:MENDICANT_SECRET_KEY"
    docker_secret = Path("/run/secrets/mendicant_secret_key")
    if docker_secret.is_file():
        return f"docker-secret:{docker_secret}"
    return f"file:{_key_file_path()}"


def _load_master_key() -> bytes:
    global _cache_source, _cache_key
    source = master_key_source()
    if _cache_key is not None and _cache_source == source:
        return _cache_key
    env_key = os.environ.get("MENDICANT_SECRET_KEY", "").strip()
    if env_key:
        key = _decode_key_material(env_key.encode("utf-8"))
    elif Path("/run/secrets/mendicant_secret_key").is_file():
        key = _decode_key_material(Path("/run/secrets/mendicant_secret_key").read_bytes())
    else:
        path = _key_file_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass
        if not path.exists():
            generated = base64.urlsafe_b64encode(AESGCM.generate_key(bit_length=256))
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, generated + b"\n")
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                path.chmod(0o600)
            except OSError:
                pass
        key = _decode_key_material(path.read_bytes())
    try:
        path_obj = _key_file_path()
        if source.startswith("file:") and path_obj.exists():
            path_obj.chmod(0o600)
    except OSError:
        pass
    _cache_source = source
    _cache_key = key
    return key


def reset_crypto_cache() -> None:
    global _cache_source, _cache_key
    _cache_source = None
    _cache_key = None


def master_key_fingerprint() -> str:
    return hashlib.sha256(_load_master_key()).hexdigest()[:16]


def encrypt_value(plaintext: str, *, aad: str = "") -> tuple[str, str]:
    """Return ``(ciphertext_b64, nonce_b64)`` with random 96-bit nonce."""
    nonce = os.urandom(12)
    ct = AESGCM(_load_master_key()).encrypt(
        nonce, plaintext.encode("utf-8"), aad.encode("utf-8") if aad else None
    )
    return base64.b64encode(ct).decode("ascii"), base64.b64encode(nonce).decode("ascii")


def decrypt_value(ciphertext_b64: str, nonce_b64: str, *, aad: str = "") -> str:
    try:
        ct = base64.b64decode(ciphertext_b64.encode("ascii"), validate=True)
        nonce = base64.b64decode(nonce_b64.encode("ascii"), validate=True)
        raw = AESGCM(_load_master_key()).decrypt(
            nonce, ct, aad.encode("utf-8") if aad else None
        )
        return raw.decode("utf-8")
    except (InvalidTag, ValueError, binascii.Error) as exc:
        raise ValueError("secret decryption failed") from exc


def pack_secret(ciphertext_b64: str, nonce_b64: str) -> str:
    """Pack separate nonce/ciphertext strings into one TEXT column value."""
    return f"v1:{nonce_b64}:{ciphertext_b64}"


def unpack_secret(packed: str) -> tuple[str, str]:
    """Inverse of ``pack_secret``: returns ``(ciphertext_b64, nonce_b64)``."""
    if packed.startswith("v1:"):
        parts = packed.split(":", 2)
        if len(parts) == 3:
            _, nonce_b64, ct_b64 = parts
            return ct_b64, nonce_b64
    raise ValueError("invalid packed secret format")
