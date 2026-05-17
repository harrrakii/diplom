from django.db import migrations, models


SYSTEM_ROLES = [
    ('admin', 'Админ'),
    ('methodist', 'Методист'),
    ('manager', 'Менеджер учебного процесса'),
    ('parent', 'Родитель'),
    ('student', 'Студент'),
    ('teacher', 'Преподаватель'),
]


def seed_roles(apps, schema_editor):
    AppRole = apps.get_model('messenger', 'AppRole')
    for key, name in SYSTEM_ROLES:
        AppRole.objects.update_or_create(
            key=key,
            defaults={'name': name, 'is_system': True},
        )


class Migration(migrations.Migration):

    dependencies = [
        ('messenger', '0022_global_events_feed'),
    ]

    operations = [
        migrations.CreateModel(
            name='AppRole',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('key', models.SlugField(max_length=40, unique=True)),
                ('name', models.CharField(max_length=120)),
                ('is_system', models.BooleanField(default=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'ordering': ['name'],
            },
        ),
        migrations.AlterField(
            model_name='userprofile',
            name='role',
            field=models.CharField(max_length=40),
        ),
        migrations.RunPython(seed_roles, migrations.RunPython.noop),
    ]
