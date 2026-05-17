"""
Шифрованное файловое хранилище для вложений чата.
Файл на диске лежит в виде [версия|nonce|ciphertext|tag], имя сохраняется как обычно.
"""

from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage

from .crypto import decrypt_bytes, encrypt_bytes


class EncryptedFileSystemStorage(FileSystemStorage):
    def _save(self, name, content):
        content.seek(0)
        plaintext = content.read()
        encrypted = encrypt_bytes(plaintext)
        return super()._save(name, ContentFile(encrypted))

    def read_decrypted(self, name) -> bytes:
        with self.open(name, 'rb') as fh:
            blob = fh.read()
        return decrypt_bytes(blob)


def encrypted_storage():
    """Callable для FileField(storage=...) — нужен для корректной сериализации миграций."""
    return EncryptedFileSystemStorage()
