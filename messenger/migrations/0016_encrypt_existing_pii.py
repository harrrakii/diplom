"""
Идемпотентно шифрует существующие PII-поля и комментарии методиста.
Безопасно прогонять повторно: каждое значение проверяется через is_encrypted().
"""
from django.db import migrations


PII_TABLES = {
    'messenger_teacher': ['first_name', 'last_name', 'email', 'phone', 'initial_password'],
    'messenger_parent': ['first_name', 'last_name', 'email', 'phone', 'initial_password'],
    'messenger_student': ['first_name', 'last_name', 'notes', 'initial_password'],
    'messenger_methodassignmentcomment': ['sender_name', 'text'],
}


def _encrypt_pii(apps, schema_editor):
    from messenger.crypto import encrypt_str, is_encrypted

    connection = schema_editor.connection
    quote = connection.ops.quote_name

    for table, columns in PII_TABLES.items():
        col_list = ', '.join(quote(c) for c in ['id'] + columns)
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT {col_list} FROM {quote(table)}")
            rows = cursor.fetchall()
            for row in rows:
                pk = row[0]
                values = row[1:]
                updates = {}
                for col, val in zip(columns, values):
                    if val is None or val == '':
                        continue
                    if is_encrypted(val):
                        continue
                    updates[col] = encrypt_str(val)
                if updates:
                    set_clause = ', '.join(f"{quote(k)} = %s" for k in updates)
                    cursor.execute(
                        f"UPDATE {quote(table)} SET {set_clause} WHERE {quote('id')} = %s",
                        list(updates.values()) + [pk],
                    )


def _noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('messenger', '0015_alter_methodassignmentcomment_sender_name_and_more'),
    ]

    operations = [
        migrations.RunPython(_encrypt_pii, _noop_reverse),
    ]
