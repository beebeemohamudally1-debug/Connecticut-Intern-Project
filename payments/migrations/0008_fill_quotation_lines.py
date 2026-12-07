"""Give every existing quotation its lines and amounts, so the older labour and material
quotations show the same way as the new Service Quotation. Nothing else changes: their type,
status, total, payments and invoices stay as they are.

  labour quotation   -> a labour line (the handyman's estimate) and a fee line (the rest of the total)
  material quotation -> one material line at the quoted total
"""
from decimal import Decimal, ROUND_HALF_UP

from django.db import migrations

CENT = Decimal('0.01')


def fill_lines(apps, schema_editor):
    Quotation = apps.get_model('payments', 'Quotation')
    QuotationLine = apps.get_model('payments', 'QuotationLine')
    MaterialPurchaseRequest = apps.get_model('payments', 'MaterialPurchaseRequest')

    for q in Quotation.objects.select_related('labour_estimate'):
        if q.lines.exists():
            continue
        total = q.total_amount
        if q.quotation_type == 'material':
            purchase = MaterialPurchaseRequest.objects.filter(quotation_id=q.pk).first()
            QuotationLine.objects.create(quotation=q, line_type='material', position=1,
                                         description=(purchase.items if purchase else '') or q.work_description,
                                         quantity=1, unit_price=total, total=total)
            q.materials_amount = total
        else:
            estimate = q.labour_estimate
            labour = estimate.amount if estimate and estimate.amount <= total else total
            fee = total - labour
            QuotationLine.objects.create(quotation=q, line_type='labour', position=1,
                                         description=(estimate.breakdown if estimate else '') or q.work_description,
                                         quantity=1, unit_price=labour, total=labour)
            if fee > 0:
                percent = (fee / labour * 100).quantize(CENT, ROUND_HALF_UP) if labour > 0 else None
                QuotationLine.objects.create(quotation=q, line_type='fee', position=2,
                                             description='Processing fee', quantity=1, unit_price=fee, total=fee)
                q.fee_percent = percent
            q.labour_amount, q.fee_amount = labour, fee
        if q.status != 'draft' and q.sent_at is None:
            q.sent_at = q.created_at          # the send time was not stored before; the creation time is the closest
        q.save(update_fields=['labour_amount', 'fee_amount', 'fee_percent', 'materials_amount', 'sent_at'])


def clear_lines(apps, schema_editor):
    apps.get_model('payments', 'QuotationLine').objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0007_service_quotation_lines'),
    ]

    operations = [
        migrations.RunPython(fill_lines, clear_lines),
    ]
