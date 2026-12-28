"""Manage Users row actions (section 6.12, Action buttons): Suspend, Reactivate, Delete and Add admin.

The actions themselves are accounts/admin_actions.py (also used by the Customer Details and Handyman Profile
pop-ups), which checks the same rules again when the form is sent:
  - a handyman whose registration is not reviewed yet: Verify first (no Suspend or Delete)
  - Delete: refused while the account still has open work, money or offers (row_actions.open_work)
  - Suspend: allowed, with the open work listed as a warning (an account sometimes has to be stopped at once)
  - never an administrator or yourself (only customers and handymen are listed)
Add admin: a new administrator account with no password; the person sets it with "Forgot password?" on the
admin sign-in page (the emailed code proves the address), so nobody types a password for someone else.
"""
from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from dashboard.permissions import role_required

from .admin_actions import user_blockers
from .models import HandymanProfile
from .row_actions import open_notes, open_work
from .verification import normalise
from .views import EMAIL_RE

User = get_user_model()


def _name(u):
    return u.get_full_name() or u.username


def row_actions(u, view_url):
    """The buttons of one Manage Users row, after View / Verify."""
    name = _name(u)
    who = 'handyman' if u.role == 'handyman' else 'customer'
    urls = {k: reverse(f'accounts_admin:{k}_user', args=[u.pk]) for k in ('suspend', 'reactivate', 'delete')}
    profile = getattr(u, 'handyman_profile', None) if u.role == 'handyman' else None
    pending = profile is not None and profile.status == HandymanProfile.STATUS_PENDING
    rejected = profile is not None and profile.status == HandymanProfile.STATUS_REJECTED
    acts = []
    if not u.is_active:              # deleted: it can only be brought back
        acts.append({'label': 'Reactivate', 'tone': 'ok', 'url': urls['reactivate'],
                     'title': f'Reactivate {name}?', 'confirm': 'Reactivate',
                     'text': f'The deleted account is restored. The {who} can sign in again.'})
        return acts
    if pending:
        if u.is_suspended:
            acts.append({'label': 'Reactivate', 'tone': 'ok', 'url': urls['reactivate'],
                         'title': f'Reactivate {name}?', 'confirm': 'Reactivate',
                         'text': f'The {who} can sign in again. The registration still needs your review.'})
        reason = user_blockers(u, 'delete')[0]
        for label in (['Delete'] if u.is_suspended else ['Suspend', 'Delete']):
            acts.append({'label': label, 'tone': 'bad', 'title': f'{label} {name}?', 'blocked': reason,
                         'link': view_url, 'link_label': 'Review registration'})
        return acts
    work, extra = open_work(u), open_notes(u)
    if u.is_suspended:
        acts.append({'label': 'Reactivate', 'tone': 'ok', 'url': urls['reactivate'],
                     'title': f'Reactivate {name}?', 'confirm': 'Reactivate',
                     'text': f'The {who} gets normal access to the platform again.'})
    elif not rejected:
        acts.append({'label': 'Suspend', 'tone': 'warn', 'url': urls['suspend'],
                     'title': f'Suspend {name}?', 'confirm': 'Suspend',
                     'text': f'The {who} is signed out and cannot sign in until an administrator reactivates the account.',
                     'notes': ([f'Still open: {w}.' for w in work]
                               + ['These stay as they are: check them after suspending.'] if work else []) + extra})
    blocked = user_blockers(u, 'delete', work)
    acts.append({'label': 'Delete', 'tone': 'bad', 'url': urls['delete'], 'title': f'Delete {name}?',
                 'confirm': 'Delete account', 'blocked': blocked[0] if blocked else '',
                 'link': view_url if blocked else '', 'link_label': f'Open {who}',
                 'notes': [] if blocked else extra,
                 'text': (f'The {who} can no longer sign in. Their jobs, payments and messages are kept, '
                          'and an administrator can reactivate the account later.')})
    return acts


# ---------------------------------------------------------------- Add admin
class AdminForm(forms.Form):
    first_name = forms.CharField(max_length=150, strip=True)
    last_name = forms.CharField(max_length=150, strip=True)
    email = forms.EmailField(max_length=254)

    def clean_first_name(self):
        return _letters(self.cleaned_data['first_name'], 'first name')

    def clean_last_name(self):
        return _letters(self.cleaned_data['last_name'], 'last name')

    def clean_email(self):
        email = normalise(self.cleaned_data['email'])
        if not EMAIL_RE.fullmatch(email):             # the rule of "Forgot password?", which they need to sign in
            raise forms.ValidationError('Enter a full email address, like name@example.com.')
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError('An account with this email already exists.')
        return email


def _letters(value, label):
    if not value.replace(' ', '').replace('-', '').replace("'", '').isalpha():
        raise forms.ValidationError(f'Use letters only for the {label}.')
    return value


def _username(email):
    base = email.split('@')[0][:140] or 'admin'
    name, n = base, 1
    while User.objects.filter(username__iexact=name).exists():
        n += 1
        name = f'{base}{n}'
    return name


@role_required('admin')
@require_http_methods(['GET', 'POST'])
def add_admin(request):
    form = AdminForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            with transaction.atomic():
                user = User(username=_username(data['email']), email=data['email'], first_name=data['first_name'],
                            last_name=data['last_name'], role='admin', is_staff=True, must_change_password=True)
                user.set_unusable_password()
                user.save()
        except IntegrityError:
            form.add_error('email', 'An account with this email already exists.')
        else:
            login_url = request.build_absolute_uri(reverse('accounts:admin_login'))
            try:
                send_mail('Your HandyConnect administrator account',
                          f'Hello {data["first_name"]},\n\n{_name(request.user)} created a HandyConnect administrator '
                          f'account for you.\n\nTo set your password, open {login_url}, choose "Forgot password?" '
                          'and enter this email address. You will get a code to confirm it is you.\n',
                          None, [user.email])
                sent = True
            except Exception:
                sent = False
            messages.success(request, f'Administrator account created for {_name(user)}. '
                             + ('An email explains how to set the password.' if sent else
                                'The email could not be sent: ask them to use "Forgot password?" on the admin sign-in page.'))
            return redirect('accounts_admin:users')
    return render(request, 'accounts/admin_add_admin.html', {'form': form})
