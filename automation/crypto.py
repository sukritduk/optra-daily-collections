"""Encryption for stored secrets, backups and archived photos.

Two keys, both kept in the server's environment (never in Drive or the code):
  FIELD_ENCRYPTION_KEY   protects the Telegram token and Drive sign-in stored in the database
  BACKUP_ENCRYPTION_KEY  protects backup files and archived photos sent to Google Drive
Generate a key with:  python manage.py generate_key
Keep a printed copy of BACKUP_ENCRYPTION_KEY somewhere safe: without it a backup cannot be opened.
"""
import base64
import hashlib
import os
import struct

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

MAGIC = b"OPTRAENC1"
CHUNK = 4 * 1024 * 1024


class MissingKey(Exception):
    pass


def _derive(label):
    digest = hashlib.sha256(f"{label}:{settings.SECRET_KEY}".encode()).digest()
    return base64.urlsafe_b64encode(digest)


def _key(env_name):
    value = os.environ.get(env_name)
    if value:
        return value.encode()
    if settings.DEBUG:
        return _derive(env_name)  # offline development only
    raise MissingKey(f"{env_name} is not set on the server.")


def field_fernet():
    return Fernet(_key("FIELD_ENCRYPTION_KEY"))


def backup_fernet():
    return Fernet(_key("BACKUP_ENCRYPTION_KEY"))


def encrypt_text(value):
    if not value:
        return ""
    return field_fernet().encrypt(value.encode()).decode()


def decrypt_text(token):
    if not token:
        return ""
    try:
        return field_fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return ""


def encrypt_stream(src, dst, fernet=None):
    """Encrypt a file in 4 MB pieces so large backups never sit fully in memory."""
    f = fernet or backup_fernet()
    dst.write(MAGIC)
    while True:
        block = src.read(CHUNK)
        if not block:
            break
        token = f.encrypt(block)
        dst.write(struct.pack(">I", len(token)))
        dst.write(token)


def decrypt_stream(src, dst, fernet=None):
    f = fernet or backup_fernet()
    if src.read(len(MAGIC)) != MAGIC:
        raise ValueError("Not an Optra encrypted file.")
    while True:
        head = src.read(4)
        if not head:
            break
        (n,) = struct.unpack(">I", head)
        dst.write(f.decrypt(src.read(n)))


def encrypt_bytes(data, fernet=None):
    from io import BytesIO
    out = BytesIO()
    encrypt_stream(BytesIO(data), out, fernet)
    return out.getvalue()


def decrypt_bytes(data, fernet=None):
    from io import BytesIO
    out = BytesIO()
    decrypt_stream(BytesIO(data), out, fernet)
    return out.getvalue()
