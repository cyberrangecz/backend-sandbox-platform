from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('sandbox_instance_app', '0029_pool_size_backfill'),
    ]

    operations = [
        migrations.AddField(
            model_name='pool',
            name='hidden',
            field=models.BooleanField(
                default=False,
                help_text=(
                    'If True, the pool is left out of the pool list unless explicitly requested.'
                ),
            ),
        ),
    ]
