"""
Прозрачные шифрованные поля для модели Message.
На уровне БД хранится TEXT (base64 от шифрблока), на уровне Python — обычная строка.
"""

from django.db import models

from .crypto import decrypt_str, encrypt_str, is_encrypted


class _EncryptedMixin:
    def from_db_value(self, value, expression, connection):
        if value is None:
            return value
        return decrypt_str(value)

    def to_python(self, value):
        if value is None:
            return value
        if is_encrypted(value):
            return decrypt_str(value)
        return value

    def get_prep_value(self, value):
        if value is None:
            return value
        if value == '':
            return ''
        if is_encrypted(value):
            return value
        return encrypt_str(str(value))


class EncryptedTextField(_EncryptedMixin, models.TextField):
    description = 'TextField, зашифрованный AES-256-GCM'


class EncryptedCharField(_EncryptedMixin, models.TextField):
    """
    Семантически замена CharField, но в БД остаётся TEXT — иначе шифроблок не влезет
    в исходный max_length. Plaintext-длину при необходимости валидируем отдельно.
    """
    description = 'CharField (зашифрованный), хранится как TEXT'
