from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('payments', '0023_materialpurchaserequest_no_materials_purchased'),
    ]

    operations = [
        migrations.AddField(
            model_name='materialreceipt',
            name='replacement_required',
            field=models.BooleanField(default=True),
        ),
    ]
