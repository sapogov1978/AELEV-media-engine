"""Ключ шифрования копий одной установки."""

import base64
from hmac import digest


def archive_key_from_installation_key(key: bytes) -> str:
    master = base64.b64decode(key, altchars=b"-_", validate=True)
    if len(master) != 32:
        raise ValueError("Проверьте ключ установки.")
    return base64.b64encode(digest(master, b"media-engine:backup:v1", "sha256")).decode()
