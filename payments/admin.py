from django import forms
from django.contrib import admin

from .models import (DocumentCounter, HandymanSubscription, Invoice, InvoicePayment, LabourEstimate, MaterialPurchaseRequest,
                     MaterialReceipt, Payment, Quotation, QuotationLine, Receipt, Refund, SubscriptionPlan,
                     SubscriptionReminder)
from .plans import plan_choices

admin.site.register(LabourEstimate)
admin.site.register(MaterialPurchaseRequest)
admin.site.register(MaterialReceipt)


class QuotationLineInline(admin.TabularInline):
    model = QuotationLine
    extra = 0


@admin.register(Quotation)
class QuotationAdmin(admin.ModelAdmin):
    list_display = ('id', 'request', 'quotation_type', 'total_amount', 'status', 'created_at')
    list_filter = ('status', 'quotation_type')
    inlines = [QuotationLineInline]


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ('id', 'quotation', 'amount', 'method', 'date_received', 'recorded_by')


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ('number', 'invoice_type', 'request', 'total_amount', 'due_date', 'status')
    list_filter = ('invoice_type', 'status')
    search_fields = ('number',)
    readonly_fields = ('number',)


@admin.register(InvoicePayment)
class InvoicePaymentAdmin(admin.ModelAdmin):
    list_display = ('invoice', 'amount', 'method', 'date_received', 'status', 'recorded_by')


@admin.register(Receipt)
class ReceiptAdmin(admin.ModelAdmin):
    list_display = ('number', 'invoice', 'issued_at')
    readonly_fields = ('number',)


@admin.register(Refund)
class RefundAdmin(admin.ModelAdmin):
    list_display = ('invoice', 'kind', 'reason', 'amount', 'status', 'created_by', 'created_at')
    list_filter = ('kind', 'reason', 'status')


admin.site.register(DocumentCounter)


@admin.register(HandymanSubscription)
class HandymanSubscriptionAdmin(admin.ModelAdmin):
    list_display = ('handyman', 'plan', 'expires_on', 'auto_renew', 'cancelled_at')
    list_filter = ('plan', 'auto_renew')
    search_fields = ('handyman__username', 'handyman__email')

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == 'plan':                     # only a plan that exists
            return forms.ChoiceField(choices=plan_choices(), label='Plan')
        return super().formfield_for_dbfield(db_field, request, **kwargs)


@admin.register(SubscriptionPlan)
class SubscriptionPlanAdmin(admin.ModelAdmin):
    """Read only: plans are changed on the Manage plans page, which checks the rules."""
    list_display = ('name', 'code', 'price', 'months', 'is_active', 'updated_by', 'updated_at')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.register(SubscriptionReminder)
