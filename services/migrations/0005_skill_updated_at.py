from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('services', '0004_service_price_range'),
    ]

    operations = [
        # Add the nullable column without auto_now first: Django would otherwise
        # use the migration time for older skills, whose actual edit date is unknown.
        migrations.AddField(
            model_name='skill',
            name='updated_at',
            field=models.DateTimeField(null=True, blank=True, editable=False),
        ),
        # auto_now is an ORM behaviour, not a database constraint or default.
        # Changing only the migration state avoids rebuilding the table.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name='skill',
                    name='updated_at',
                    field=models.DateTimeField(auto_now=True, null=True),
                ),
            ],
        ),
    ]
