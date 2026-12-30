from django.db import migrations, models


def switch_on(apps, schema_editor):
    """Rows saved while the step was off by default get the new default (spec v4, step 2.2)."""
    apps.get_model('site_settings', 'SiteSettings').objects.update(confirm_materials_provider=True)


class Migration(migrations.Migration):

    dependencies = [
        ('site_settings', '0002_quotation_details'),
    ]

    operations = [
        migrations.AlterField(
            model_name='sitesettings',
            name='confirm_materials_provider',
            field=models.BooleanField(default=True, verbose_name='Admin confirms who provides the materials'),
        ),
        migrations.RunPython(switch_on, migrations.RunPython.noop),
    ]
