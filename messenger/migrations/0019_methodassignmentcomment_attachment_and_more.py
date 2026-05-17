import messenger.fields
import messenger.storage
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('messenger', '0018_sync_initial_password_hashes'),
    ]

    operations = [
        migrations.AddField(
            model_name='methodassignmentcomment',
            name='attachment',
            field=models.FileField(blank=True, null=True, storage=messenger.storage.encrypted_storage, upload_to='method_assignment_comments/'),
        ),
        migrations.AddField(
            model_name='methodassignmentcomment',
            name='attachment_name',
            field=messenger.fields.EncryptedCharField(blank=True),
        ),
        migrations.AlterField(
            model_name='methodassignmentcomment',
            name='text',
            field=messenger.fields.EncryptedTextField(blank=True),
        ),
    ]
