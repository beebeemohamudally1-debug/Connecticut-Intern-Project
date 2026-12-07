from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bookings', '0008_servicerequestattachment'),
    ]

    operations = [
        migrations.AddField(
            model_name='servicerequest',
            name='materials_provider',
            field=models.CharField(blank=True, choices=[('customer', 'Customer provides the materials'), ('handyman', 'Handyman buys the materials, customer repays')], max_length=10),
        ),
    ]
