from django.db import migrations, models
import django.db.models


class Migration(migrations.Migration):

    dependencies = [
        ('messenger', '0020_message_sender'),
    ]

    operations = [
        migrations.AlterField(
            model_name='holiday',
            name='date',
            field=models.DateField(),
        ),
        migrations.AddConstraint(
            model_name='holiday',
            constraint=models.UniqueConstraint(
                condition=django.db.models.Q(('group__isnull', True)),
                fields=('date',),
                name='unique_global_holiday_date',
            ),
        ),
        migrations.AddConstraint(
            model_name='holiday',
            constraint=models.UniqueConstraint(
                condition=django.db.models.Q(('group__isnull', False)),
                fields=('date', 'group'),
                name='unique_group_holiday_date',
            ),
        ),
    ]
