"""
AES-256-GCM шифрование для сообщений.

Формат блока в БД (после base64):
    [1 байт версии][12 байт nonce][ciphertext][16 байт GCM auth tag]

Ключ берётся из settings.MESSAGE_ENCRYPTION_KEY (32 байта в base64).
Nonce уникален на каждое значение (os.urandom).
"""

import base64
import os
from functools import lru_cache

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


VERSION_V1 = b'\x01'
NONCE_LEN = 12
TAG_LEN = 16
MIN_BLOB_LEN = len(VERSION_V1) + NONCE_LEN + TAG_LEN


def _load_aesgcm(setting_name: str) -> AESGCM:
    key_b64 = getattr(settings, setting_name, None) or os.getenv(setting_name)
    if not key_b64:
        raise ImproperlyConfigured(
            f'{setting_name} не задан. Сгенерируйте: '
            'python -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"'
        )
    try:
        key = base64.b64decode(key_b64)
    except Exception as exc:
        raise ImproperlyConfigured(f'{setting_name} должен быть в base64.') from exc
    if len(key) != 32:
        raise ImproperlyConfigured(f'{setting_name} должен декодироваться в 32 байта (AES-256).')
    return AESGCM(key)


@lru_cache(maxsize=1)
def _cipher() -> AESGCM:
    return _load_aesgcm('MESSAGE_ENCRYPTION_KEY')


@lru_cache(maxsize=1)
def _transport_cipher() -> AESGCM:
    return _load_aesgcm('MESSAGE_TRANSPORT_KEY')


def transport_key_b64() -> str:
    """Транспортный ключ как base64 — отдаётся клиенту в /api/me/ ответе."""
    return getattr(settings, 'MESSAGE_TRANSPORT_KEY', None) or os.getenv('MESSAGE_TRANSPORT_KEY') or ''


def transport_encrypt_str(plaintext) -> str:
    if plaintext is None:
        return None
    if plaintext == '':
        return ''
    nonce = os.urandom(NONCE_LEN)
    ct = _transport_cipher().encrypt(nonce, str(plaintext).encode('utf-8'), None)
    return base64.b64encode(VERSION_V1 + nonce + ct).decode('ascii')


def transport_decrypt_str(ciphertext) -> str:
    """Не используется на сервере, оставлено для тестов и возможной симметрии."""
    if not ciphertext:
        return ciphertext
    raw = base64.b64decode(ciphertext, validate=True)
    if len(raw) < MIN_BLOB_LEN or raw[:1] != VERSION_V1:
        return ciphertext
    nonce = raw[1:1 + NONCE_LEN]
    ct = raw[1 + NONCE_LEN:]
    try:
        return _transport_cipher().decrypt(nonce, ct, None).decode('utf-8')
    except InvalidTag:
        return ciphertext


def is_encrypted(value) -> bool:
    """True, если строка похожа на наш зашифрованный блок (для идемпотентных миграций)."""
    if not isinstance(value, str) or not value:
        return False
    try:
        raw = base64.b64decode(value, validate=True)
    except Exception:
        return False
    return len(raw) >= MIN_BLOB_LEN and raw[:1] == VERSION_V1


def encrypt_str(plaintext) -> str:
    if plaintext is None:
        return None
    if plaintext == '':
        return ''
    nonce = os.urandom(NONCE_LEN)
    ct = _cipher().encrypt(nonce, str(plaintext).encode('utf-8'), None)
    return base64.b64encode(VERSION_V1 + nonce + ct).decode('ascii')


def decrypt_str(ciphertext) -> str:
    if ciphertext is None:
        return None
    if ciphertext == '':
        return ''
    if not isinstance(ciphertext, str):
        return ciphertext
    try:
        raw = base64.b64decode(ciphertext, validate=True)
    except Exception:
        return ciphertext
    if len(raw) < MIN_BLOB_LEN or raw[:1] != VERSION_V1:
        return ciphertext
    nonce = raw[1:1 + NONCE_LEN]
    ct = raw[1 + NONCE_LEN:]
    try:
        return _cipher().decrypt(nonce, ct, None).decode('utf-8')
    except InvalidTag:
        return ciphertext


def encrypt_bytes(data: bytes) -> bytes:
    nonce = os.urandom(NONCE_LEN)
    ct = _cipher().encrypt(nonce, data, None)
    return VERSION_V1 + nonce + ct


def decrypt_bytes(data: bytes) -> bytes:
    if not data or len(data) < MIN_BLOB_LEN or data[:1] != VERSION_V1:
        return data
    nonce = data[1:1 + NONCE_LEN]
    ct = data[1 + NONCE_LEN:]
    return _cipher().decrypt(nonce, ct, None)
