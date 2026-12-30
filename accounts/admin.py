from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin

from bookings.waiting import somebody_may_be_free

from .models import HandymanProfile, User

PROFILE_FIELDS = ('role', 'phone', 'additional_names', 'address', 'region',
                  'is_suspended', 'must_change_password')


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    fieldsets = DjangoUserAdmin.fieldsets + (('HandyConnect profile', {'fields': PROFILE_FIELDS}),)
    add_fieldsets = DjangoUserAdmin.add_fieldsets + (('HandyConnect profile', {'fields': ('role', 'phone')}),)
    list_display = ('username', 'email', 'first_name', 'last_name', 'role', 'is_staff', 'is_active', 'is_suspended')
    list_filter = ('role', 'is_staff', 'is_superuser', 'is_active', 'is_suspended')
    search_fields = ('username', 'email', 'first_name', 'last_name', 'phone')


@admin.register(HandymanProfile)
class HandymanProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'status', 'created_at')
    list_filter = ('status', 'categories', 'service_areas')
    search_fields = ('user__username', 'user__email', 'user__first_name', 'user__last_name')
    filter_horizontal = ('categories', 'services', 'skills', 'service_areas')
    actions = ['approve_selected', 'reject_selected']

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        somebody_may_be_free()                       # for example a new category

    @admin.action(description='Approve selected handymen')
    def approve_selected(self, request, queryset):
        # The same rule as Registration Verification: no approval without the ID card photo, BRN document and BRN number
        ready = [profile.pk for profile in queryset if not profile.missing_requirements()]
        skipped = queryset.count() - len(ready)
        HandymanProfile.objects.filter(pk__in=ready).update(status=HandymanProfile.STATUS_ACTIVE, rejection_reason='')
        somebody_may_be_free()
        if skipped:
            self.message_user(request, f'{skipped} not approved: the ID card photo, BRN document or BRN number is missing.',
                              messages.WARNING)

    @admin.action(description='Reject selected handymen')
    def reject_selected(self, request, queryset):
        queryset.update(status=HandymanProfile.STATUS_REJECTED)