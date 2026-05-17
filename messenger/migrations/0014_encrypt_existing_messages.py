"""
Идемпотентно шифрует существующие сообщения и их вложения.
Безопасно прогонять повторно: каждая запись/файл проверяется через is_encrypted().
"""
from pathlib import Path

from django.conf import settings
from django.db import migrations


def _encrypt_messages(apps, schema_editor):
    from messenger.crypto import encrypt_bytes, encrypt_str, is_encrypted

    connection = schema_editor.connection
    quote = connection.ops.quote_name
    table = quote('messenger_message')
    cols = [quote(c) for c in ('id', 'text', 'sender_name', 'attachment_name', 'attachment')]

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {', '.join(cols)} FROM {table}")
        rows = cursor.fetchall()

        for pk, text, sender_name, attachment_name, attachment_path in rows:
            updates = {}
            if text and not is_encrypted(text):
                updates['text'] = encrypt_str(text)
            if sender_name and not is_encrypted(sender_name):
                updates['sender_name'] = encrypt_str(sender_name)
            if attachment_name and not is_encrypted(attachment_name):
                updates['attachment_name'] = encrypt_str(attachment_name)
            if updates:
                set_clause = ', '.join(f"{quote(k)} = %s" for k in updates)
                cursor.execute(
                    f"UPDATE {table} SET {set_clause} WHERE {quote('id')} = %s",
                    list(updates.values()) + [pk],
                )

            if attachment_path:
                full = Path(settings.MEDIA_ROOT) / attachment_path
                if not full.exists():
                    continue
                blob = full.read_bytes()
                if blob[:1] == b'\x01' and len(blob) >= 1 + 12 + 16:
                    # уже зашифрован (магический префикс совпадает с VERSION_V1)
                    continue
                full.write_bytes(encrypt_bytes(blob))


def _noop_reverse(apps, schema_editor):
    # Расшифровывать обратно специально не делаем: восстановление при необходимости
    # выполняется management-командой или вручную.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('messenger', '0013_alter_message_attachment_and_more'),
    ]

    operations = [
        migrations.RunPython(_encrypt_messages, _noop_reverse),
    ]
