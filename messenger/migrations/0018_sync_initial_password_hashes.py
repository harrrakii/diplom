from django.contrib.auth.hashers import make_password
from django.db import migrations


def sync_initial_password_hashes(apps, schema_editor):
    User = apps.get_model('auth', 'User')
    for model_name in ('Teacher', 'Parent', 'Student'):
        Model = apps.get_model('messenger', model_name)
        for obj in Model.objects.exclude(user_id__isnull=True).exclude(initial_password=''):
            password = str(obj.initial_password or '')
            if not password:
                continue
            User.objects.filter(pk=obj.user_id).update(password=make_password(password), is_active=True)


class Migration(migrations.Migration):

    dependencies = [
        ('messenger', '0017_direct_chat_rooms'),
    ]

    operations = [
        migrations.RunPython(sync_initial_password_hashes, migrations.RunPython.noop),
    ]
