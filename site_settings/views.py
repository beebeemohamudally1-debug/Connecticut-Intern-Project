from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils import timezone

from dashboard.permissions import role_required

from bookings.waiting import somebody_may_be_free
from .forms import TABS, SiteSettingsForm
from .models import SiteSettings
from .values import Site

TAB_NAMES = list(TABS)


@role_required('admin')
def settings_page(request):
    """Admin Settings: company details, logo, BRN, VAT and payment values, in three tabs."""
    row = SiteSettings.objects.filter(pk=1).first() or SiteSettings(pk=1)
    tab = request.POST.get('tab') or request.GET.get('tab') or 'company'
    if tab not in TAB_NAMES:
        tab = 'company'

    if request.method == 'POST':
        old_logo = row.logo.name if row.logo else ''
        form = SiteSettingsForm(request.POST, request.FILES, instance=row)
        if form.is_valid():
            saved = form.save(commit=False)
            if form.cleaned_data.get('remove_logo') and not request.FILES.get('logo'):
                saved.logo = None
            saved.updated_by = request.user
            saved.updated_at = timezone.now()
            saved.save()
            somebody_may_be_free()                  # the job limit may be higher now
            new_logo = saved.logo.name if saved.logo else ''
            if old_logo and old_logo != new_logo:
                SiteSettings._meta.get_field('logo').storage.delete(old_logo)   # the replaced or removed picture
            messages.success(request, 'Settings saved. Pages and PDFs now use the new details.')
            return redirect(f"{request.path}?tab={tab}")
        tab = form.tab_with_error() or tab
        # Nothing was saved, but the form has already changed `row`: show what is really saved
        row = SiteSettings.objects.filter(pk=1).first() or SiteSettings(pk=1)
        # The browser does not keep a chosen file after an error, so the admin must choose the logo again
        logo_lost = bool(request.FILES.get('logo')) and 'logo' not in form.errors
        # Keep "Remove logo" ticked (a new picture wins over it, as when saving)
        remove_ticked = bool(form['remove_logo'].value()) and not request.FILES.get('logo')
    else:
        form = SiteSettingsForm(instance=row)
        logo_lost = remove_ticked = False

    return render(request, 'site_settings/admin_settings.html', {
        'form': form,
        'tab': tab,
        'saved': Site(row),
        'row': row,
        'logo_lost': logo_lost,
        'remove_ticked': remove_ticked,
    })
