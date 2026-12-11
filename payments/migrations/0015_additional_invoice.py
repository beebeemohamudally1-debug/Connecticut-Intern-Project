from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0014_refund_system_created'),
    ]

    operations = [
        migrations.AlterField(
            model_name='invoice',
            name='invoice_type',
            field=models.CharField(
                choices=[('job', 'Job invoice'), ('inspection', 'Inspection fee'),
                         ('subscription', 'Handyman subscription'), ('additional', 'Extra materials')],
                default='job', max_length=12),
        ),
    ]
