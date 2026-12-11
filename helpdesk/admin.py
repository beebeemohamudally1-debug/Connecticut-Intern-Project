from django.contrib import admin

from .models import Ticket, TicketMessage


class TicketMessageInline(admin.TabularInline):
    model = TicketMessage
    extra = 0
    can_delete = False

    readonly_fields = (
        'author',
        'from_admin',
        'body',
        'created_at',
    )

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = (
        'reference',
        'subject',
        'opened_by',
        'category',
        'status',
        'outcome',
        'created_at',
    )

    list_filter = ('status', 'outcome', 'category')

    search_fields = (
        'reference',
        'subject',
        'opened_by__username',
        'opened_by__email',
    )

    readonly_fields = (
        'reference',
        'opened_by',
        'category',
        'subject',
        'job',
        'status',
        'outcome',
        'created_at',
        'updated_at',
        'closed_at',
        'closed_by',
        'archived_at',
    )

    inlines = [TicketMessageInline]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False