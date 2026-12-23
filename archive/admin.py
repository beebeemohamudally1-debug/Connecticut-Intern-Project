from django.contrib import admin

from .models import ArchiveEntry


@admin.register(ArchiveEntry)
class ArchiveEntryAdmin(admin.ModelAdmin):
    list_display = ('kind', 'object_id', 'user', 'archived_at', 'automatic')
    list_filter = ('kind', 'automatic')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
