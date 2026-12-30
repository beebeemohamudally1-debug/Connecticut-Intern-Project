import logging
import re
import time
import uuid
from contextlib import contextmanager

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.db import DatabaseError, IntegrityError, OperationalError, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.core.mail import send_mail
from notifications.services import notify_admins
from services.models import ServiceArea, ServiceCategory

from . import auth_messages as M
from . import validators, verification
from .models import HandymanProfile, ProviderDocument
from .permissions import get_role, role_required

User = get_user_model()
logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
LOCK_SECONDS = 15 * 60


def _fail_key(email):
    return f'login-fails:{email}'


def _landing(user):
    """Where each kind of user goes after logging in."""
    role = get_role(user)
    if role == 'admin':
        return 'dashboard:admin_dashboard'
    if role == 'handyman':
        profile = getattr(user, 'handyman_profile', None)
        if profile and profile.is_approved:
            return 'dashboard:handyman_dashboard'
        return 'accounts:provider_status'
    return 'dashboard:customer_dashboard'


def login_view(request):
    ctx = {'errors': {}, 'email': '', 'panel': 'login'}
    if request.method == 'POST':
        email = request.POST.get('email', '').strip().lower()
        password = request.POST.get('password', '')
        ctx['email'] = email

        if not email or not password:
            if not email:
                ctx['errors']['email'] = M.EMAIL_REQUIRED
            if not password:
                ctx['errors']['password'] = M.PASSWORD_REQUIRED
        elif cache.get(_fail_key(email), 0) >= MAX_ATTEMPTS:
            ctx['alert'] = M.LOCKED
        else:
            user = authenticate(request, email=email, password=password)
            if user is None:
                fails = cache.get(_fail_key(email), 0) + 1
                cache.set(_fail_key(email), fails, LOCK_SECONDS)
                ctx['alert'] = M.INVALID_CREDENTIALS
            else:
                cache.delete(_fail_key(email))
                profile = getattr(user, 'handyman_profile', None)
                if user.role == 'admin' or user.is_superuser or get_role(user) == 'admin':
                    # Visitor login is for customers and service providers only.
                    # Checked before anything else and never calls login(), so no session is created.
                    ctx['alert'] = M.ADMIN_NOT_ALLOWED
                    ctx['admin_link'] = True
                elif user.is_suspended:
                    ctx['alert'] = M.SUSPENDED
                elif not user.is_active:
                    ctx['alert'] = M.DISABLED
                elif profile and profile.status == HandymanProfile.STATUS_REJECTED:
                    ctx['alert'] = M.REJECTED.format(reason=profile.rejection_reason)
                else:
                    login(request, user, backend='accounts.backends.EmailBackend')
                    return redirect(_landing(user))
    return render(request, 'accounts/login.html', ctx)


@require_POST
def logout_view(request):
    logout(request)
    return redirect('accounts:login')

# ===================================================================== registration
FLOW_SECONDS = 30 * 60   # a registration session expires after 30 minutes
FLOW_KEYS = ('reg_role', 'reg_email', 'reg_verified', 'reg_pwhash', 'reg_provider', 'reg_ts')
EMAIL_RE = re.compile(r'[^@\s]+@[^@\s]+\.[^@\s]+')
EMAIL_FAILED = 'We could not send the email. Please try again.'
REGISTER_COPY = {
    'wrong': M.REG_CODE_WRONG, 'expired': M.REG_CODE_EXPIRED, 'locked': M.REG_CODE_LOCKED,
    'hourly': M.REG_CODE_HOURLY, 'sent': M.REG_CODE_SENT,
}
CUSTOMER_FIELDS = ('first_name', 'surname', 'additional_names', 'username', 'phone', 'region', 'address')


def _touch(request):
    request.session['reg_ts'] = time.time()


def _stale(request):
    ts = request.session.get('reg_ts')
    return ts is None or time.time() - ts > FLOW_SECONDS


def _reset_flow(request):
    for key in FLOW_KEYS:
        request.session.pop(key, None)


def _role(request):
    role = request.session.get('reg_role') or request.GET.get('role') or 'customer'
    return role, (M.ROLE_PROVIDER if role == 'provider' else M.ROLE_CUSTOMER)


def _flow(request, step, **extra):
    """Context every registration page needs: step number, chosen role and the email."""
    role, label = _role(request)
    return {'step': step, 'role': role, 'role_label': label,
            'email': request.session.get('reg_email', ''), **extra}


def _regions():
    return [(a.name, a.name) for a in ServiceArea.objects.filter(is_active=True)]


# S02: choose a role
def register_role(request):
    if request.session.get('reg_ts') and _stale(request):
        _reset_flow(request)
    ctx = {'step': 0}
    if request.method == 'POST':
        role = request.POST.get('role')
        if role not in ('customer', 'provider'):
            ctx['error'] = M.ROLE_REQUIRED
            return render(request, 'accounts/register_role.html', ctx)
        request.session['reg_role'] = role
        _touch(request)
        return redirect('accounts:register_email')
    if request.session.get('reg_role'):
        ctx['role'] = request.session['reg_role']
    return render(request, 'accounts/register_role.html', ctx)


# S03: email address
def register_email(request):
    if request.session.get('reg_ts') and _stale(request):
        _reset_flow(request)
    ctx = _flow(request, 1, errors={})
    if request.method == 'POST':
        email = verification.normalise(request.POST.get('email'))
        ctx['email'] = email
        if not email:
            ctx['errors'] = {'email': M.EMAIL_REQUIRED}
        elif not EMAIL_RE.fullmatch(email):
            ctx['errors'] = {'email': M.REG_EMAIL_INVALID}
        elif User.objects.filter(email__iexact=email).exists():
            ctx['errors'] = {'email': M.REG_EMAIL_TAKEN}
            ctx['already_registered'] = True
        else:
            if email != request.session.get('reg_email'):   # a new email must be verified again
                request.session.pop('reg_verified', None)
                request.session.pop('reg_pwhash', None)
            request.session['reg_email'] = email
            _touch(request)
            return redirect('accounts:register_confirm')
    return render(request, 'accounts/register_email.html', ctx)


# S04: confirm the email, then send the code
def register_confirm(request):
    email = request.session.get('reg_email')
    if not email or _stale(request):
        return redirect('accounts:register_expired')
    ctx = _flow(request, 1, hint=M.REG_CONFIRM_HINT)
    if request.method == 'POST':
        try:
            code = verification.issue(email, 'register')
        except verification.VerificationLimit:
            return redirect('accounts:register_verify')   # the verify page shows the wait or limit
        if verification.send_code(email, code):
            _touch(request)
            return redirect('accounts:register_verify')
        ctx['hint'] = EMAIL_FAILED
    return render(request, 'accounts/register_confirm.html', ctx)


# S05: enter the 6-digit code
def register_verify(request):
    email = request.session.get('reg_email')
    if not email or _stale(request):
        return redirect('accounts:register_expired')
    state = alert = notice = ''
    if request.method == 'POST':
        if request.POST.get('action') == 'resend':
            try:
                code = verification.issue(email, 'register')
                if verification.send_code(email, code):
                    notice = REGISTER_COPY['sent']
                else:
                    alert = EMAIL_FAILED
            except verification.VerificationLimit as limit:
                if limit.reason == 'hourly':
                    state, alert = 'hourly', REGISTER_COPY['hourly']
                # 'cooldown': the page already shows the countdown
        else:
            code = request.POST.get('code', '').strip()
            result = verification.verify(email, 'register', code)
            if result == 'ok':
                request.session['reg_verified'] = True
                _touch(request)
                return redirect('accounts:register_password')
            state = {'wrong': 'wrong', 'expired': 'expired', 'none': 'expired', 'locked': 'locked'}[result]
            alert = REGISTER_COPY[state]
    numbers = verification.status(email, 'register')
    if not state and not alert and not notice and numbers['hourly'] and numbers['expires_in'] == 0:
        state, alert = 'hourly', REGISTER_COPY['hourly']
    ctx = _flow(request, 2, state=state, alert=alert, notice=notice,
                attempts_left=numbers['attempts_left'], expires_in=numbers['expires_in'],
                cooldown=numbers['cooldown'])
    return render(request, 'accounts/register_verify.html', ctx)


# S06: choose a password
def register_password(request):
    if not request.session.get('reg_verified') or _stale(request):
        return redirect('accounts:register_expired')
    ctx = _flow(request, 3, errors={}, rules=[(k, label, False) for k, label in M.PW_RULES])
    if request.method == 'POST':
        password = request.POST.get('password', '')
        confirm = request.POST.get('confirm', '')
        rules = validators.password_rules(password)
        ctx['rules'] = rules
        if not all(met for _, _, met in rules):
            ctx['errors'] = {'password': M.REG_PW_UNMET}
        elif password != confirm:
            ctx['errors'] = {'confirm': M.REG_PW_MISMATCH}
        else:
            request.session['reg_pwhash'] = make_password(password)   # only the hash is kept
            _touch(request)
            if _role(request)[0] == 'customer':
                return redirect('accounts:register_customer')
            return redirect('accounts:register_provider')
    return render(request, 'accounts/register_password.html', ctx)


# S07: the session timed out or a step was skipped
def register_expired(request):
    _reset_flow(request)
    return render(request, 'accounts/register_expired.html',
                  {'step': 0, 'message': M.REG_SESSION_EXPIRED})


# S08: customer details, this creates the account
def register_customer(request):
    if (request.session.get('reg_role') != 'customer' or not request.session.get('reg_verified')
            or not request.session.get('reg_pwhash') or _stale(request)):
        return redirect('accounts:register_expired')
    ctx = _flow(request, 4, errors={}, values={}, regions=_regions())
    if request.method == 'POST':
        values = {k: request.POST.get(k, '').strip() for k in CUSTOMER_FIELDS}
        terms, privacy = request.POST.get('terms'), request.POST.get('privacy')
        errors = validators.validate_customer(values, terms, privacy)
        ctx.update(values=values, errors=errors,
                   terms_accepted=bool(terms), privacy_accepted=bool(privacy))
        if not errors:
            now = timezone.now()
            try:
                with transaction.atomic():
                    User.objects.create(
                        username=values['username'], email=request.session['reg_email'],
                        first_name=values['first_name'], last_name=values['surname'],
                        additional_names=values['additional_names'], phone=values['phone'],
                        address=values['address'],
                        region=ServiceArea.objects.get(name=values['region']),
                        role='customer', password=request.session['reg_pwhash'],
                        terms_accepted_at=now, privacy_accepted_at=now)
            except IntegrityError:
                if validators.username_taken(values['username']):
                    ctx['errors'] = {'username': M.USERNAME_TAKEN}
                else:   # the email was registered by someone else in the meantime
                    return redirect('accounts:register_email')
            else:
                request.session['reg_name'] = f"{values['first_name']} {values['surname']}"
                for key in ('reg_role', 'reg_verified', 'reg_pwhash', 'reg_provider'):
                    request.session.pop(key, None)
                return redirect('accounts:register_done')
    return render(request, 'accounts/register_customer.html', ctx)


# S09: done (the user goes to the login page, there is no automatic login)
def register_done(request):
    name = request.session.get('reg_name')
    if not name:
        return redirect('accounts:register')
    return render(request, 'accounts/register_done.html',
                  {'step': 5, 'name': name, 'email': request.session.get('reg_email', '')})


# live username check used by the page while the user types
def username_check(request):
    username = request.GET.get('username', '').strip()
    if not validators.username_valid(username):
        return JsonResponse({'code': 'USERNAME_INVALID', 'message': M.CUSTOMER_ERRORS['username'],
                             'field': 'username'}, status=400)
    if validators.username_taken(username):
        return JsonResponse({'code': 'USERNAME_TAKEN', 'message': M.USERNAME_TAKEN,
                             'field': 'username'}, status=409)
    return JsonResponse({'available': True})

# ===================================================================== provider registration
PROVIDER_FIELDS = ('first_name', 'surname', 'additional_names', 'username', 'phone', 'address')
FILE_RULES = {'types': ','.join(M.DOC_TYPES), 'max_mb': M.DOC_MAX_MB,
              'type_error': M.FILE_TYPE_ERROR, 'size_error': M.FILE_SIZE_ERROR}


def _provider_flow(request, step, **extra):
    return {**_flow(request, step, **extra), 'role': 'provider', 'role_label': M.ROLE_PROVIDER}


def _categories():
    return [(c.name, c.name) for c in ServiceCategory.objects.filter(is_active=True)]


def _provider_ready(request):
    session = request.session
    return bool(session.get('reg_role') == 'provider' and session.get('reg_verified')
                and session.get('reg_pwhash') and not _stale(request))


def _store_document(profile, kind, f, stored):
    """Save one document. It is added to `stored` before the file is written, so a file that fails halfway is
    cleaned up too."""
    original = f.name
    f.name = f'{uuid.uuid4().hex}{validators.check_image(f)[1]}'   # never trust the file name
    document = ProviderDocument(profile=profile, kind=kind, file=f, original_name=original[:255])
    stored.append(document)
    document.save()


def _tell_admins(profile, title, text):
    """Notify the administrators, with a link to this handyman's Registration Verification page."""
    name = profile.user.get_full_name() or profile.user.username
    notify_admins('other', title, f'{name} {text}',
                  url=reverse('accounts_admin:handyman_verify', args=[profile.user_id]))


def _discard(documents):
    # Delete files written before a failure, so no orphan IDs stay on disk.
    for document in documents:
        name = document.file.name
        if '/' not in name:                # the write itself failed: the part already written is in the upload folder
            name = document.file.field.generate_filename(document, name)
        try:
            document.file.storage.delete(name)
        except OSError:
            logger.exception('Could not delete the file of a failed upload: %s', name)


@contextmanager
def _all_or_nothing():
    """One transaction for records and their files: after any error, nothing stays in the database or on disk."""
    stored = []
    try:
        with transaction.atomic():
            yield stored
    except Exception:
        _discard(stored)
        raise


# S10: provider details. Nothing is created here; the answers wait in the session.
def register_provider(request):
    if not _provider_ready(request):
        return redirect('accounts:register_expired')
    saved = request.session.get('reg_provider', {})
    ctx = _provider_flow(
        request, 4, part='Part 1 of 2', errors={},
        values={k: saved.get(k, '') for k in PROVIDER_FIELDS},
        regions=_regions(), categories=_categories(),
        selected_regions=saved.get('regions', []), selected_categories=saved.get('categories', []))
    if request.method == 'POST':
        values = {k: request.POST.get(k, '').strip() for k in PROVIDER_FIELDS}
        regions = request.POST.getlist('regions')
        categories = request.POST.getlist('categories')
        errors = validators.validate_provider(values, regions, categories)
        ctx.update(values=values, errors=errors, selected_regions=regions, selected_categories=categories)
        if not errors:
            request.session['reg_provider'] = {**values, 'regions': regions, 'categories': categories}
            _touch(request)
            return redirect('accounts:register_provider_documents')
    return render(request, 'accounts/register_provider.html', ctx)

# S10b: documents. The account is created here, in ONE transaction.
def register_provider_documents(request):
    details = request.session.get('reg_provider')
    if not _provider_ready(request) or not details:
        return redirect('accounts:register_expired')
    name = details['first_name'] + ' ' + details['surname']
    ctx = _provider_flow(request, 4, part='Part 2 of 2', errors={}, name=name, file_rules=FILE_RULES)
    if request.method == 'POST':
        id_file, brn_file = request.FILES.get('id_photo'), request.FILES.get('brn')
        certificates = request.FILES.getlist('certificates')
        brn_number = validators.clean_brn(request.POST.get('brn_number'))
        terms, privacy = request.POST.get('terms'), request.POST.get('privacy')
        errors = validators.validate_documents(id_file, brn_file, brn_number, certificates, terms, privacy)
        ctx.update(errors=errors, brn_number=brn_number, terms_accepted=bool(terms), privacy_accepted=bool(privacy))
        if not errors:
            now = timezone.now()
            try:
                with _all_or_nothing() as stored:
                    user = User.objects.create(
                        username=details['username'], email=request.session['reg_email'],
                        first_name=details['first_name'], last_name=details['surname'],
                        additional_names=details['additional_names'], phone=details['phone'],
                        address=details['address'], role='handyman',
                        password=request.session['reg_pwhash'],
                        terms_accepted_at=now, privacy_accepted_at=now)
                    profile = HandymanProfile.objects.create(user=user, brn_number=brn_number)   # status: PENDING_APPROVAL
                    profile.service_areas.set(ServiceArea.objects.filter(name__in=details['regions']))
                    profile.categories.set(ServiceCategory.objects.filter(name__in=details['categories']))
                    uploads = [(ProviderDocument.KIND_ID, id_file), (ProviderDocument.KIND_BRN, brn_file)]
                    uploads += [(ProviderDocument.KIND_CERTIFICATE, c) for c in certificates]
                    for kind, f in uploads:
                        _store_document(profile, kind, f, stored)
                    _tell_admins(profile, 'New handyman registration',
                                 'registered as a service provider. The registration is waiting for your review.')
            except IntegrityError:
                if User.objects.filter(email__iexact=request.session['reg_email']).exists():
                    return redirect('accounts:register_email')
                details['username'] = ''        # the username was taken in the meantime
                request.session['reg_provider'] = details
                return redirect('accounts:register_provider')
            except (OSError, OperationalError):
                ctx['errors'] = {'id_photo': M.FILE_UPLOAD_FAILED}
            else:
                request.session['reg_name'] = name
                for key in ('reg_role', 'reg_verified', 'reg_pwhash', 'reg_provider'):
                    request.session.pop(key, None)
                return redirect('accounts:register_provider_done')
    return render(request, 'accounts/register_provider_documents.html', ctx)


# S11: submitted. No automatic login: the provider logs in later and sees the application status.
def register_provider_done(request):
    name = request.session.get('reg_name')
    if not name:
        return redirect('accounts:register')
    return render(request, 'accounts/register_provider_done.html', {
        'step': 5, 'role': 'provider', 'role_label': M.ROLE_PROVIDER,
        'name': name, 'email': request.session.get('reg_email', '')})
    
# ===================================================================== password reset
RESET_SECONDS = 30 * 60   # a reset session expires after 30 minutes
RESET_KEYS = ('reset_email', 'reset_verified', 'reset_ts')
RESET_COPY = {'wrong': M.CODE_WRONG, 'expired': M.CODE_EXPIRED,
              'locked': M.CODE_LOCKED, 'hourly': M.CODE_HOURLY}


def _reset_touch(request):
    request.session['reset_ts'] = time.time()


def _reset_stale(request):
    ts = request.session.get('reset_ts')
    return ts is None or time.time() - ts > RESET_SECONDS


def _reset_clear(request):
    for key in RESET_KEYS:
        request.session.pop(key, None)


def _eligible_user(email):
    """The account that may reset: it exists, is active and is not suspended."""
    return User.objects.filter(email__iexact=email, is_active=True, is_suspended=False).first()


def _issue_reset_code(email):
    """Always create a code, but email it only if an account exists, so the page
    behaves the same for every address. Returns '', the limit reason, or 'email' when emails cannot be sent."""
    try:
        code = verification.issue(email, 'reset')
    except verification.VerificationLimit as limit:
        return limit.reason
    send = verification.send_code if _eligible_user(email) else verification.pretend_to_send
    return '' if send(email, code) else 'email'


def _notify_password_changed(user):
    try:
        send_mail('Your HandyConnect password was changed',
                  'Your password was changed. If this was not you, contact an administrator.',
                  None, [user.email])
    except Exception:                       # the password is already changed: a mail problem must not undo that
        logger.exception('Could not email user %s that the password was changed', user.pk)


# Step 1: ask for the email. The answer is the same whether or not the account exists.
def forgot_password(request):
    ctx = {'errors': {}, 'email': '', 'panel': 'story'}
    if request.method == 'POST':
        email = verification.normalise(request.POST.get('email'))
        ctx['email'] = email
        if not email:
            ctx['errors'] = {'email': M.EMAIL_REQUIRED}
        elif not EMAIL_RE.fullmatch(email):
            ctx['errors'] = {'email': M.REG_EMAIL_INVALID}
        else:
            _reset_clear(request)
            if _issue_reset_code(email) == 'email':
                ctx['alert'] = EMAIL_FAILED
            else:
                request.session['reset_email'] = email
                _reset_touch(request)
                ctx.update(submitted=True, notice=M.FORGOT_GENERIC)
    return render(request, 'accounts/forgot.html', ctx)


# Step 2: enter the 6-digit code.
def reset_verify(request):
    email = request.session.get('reset_email')
    if not email or _reset_stale(request):
        return redirect('accounts:forgot_password')
    state = alert = notice = ''
    if request.method == 'POST':
        if request.POST.get('action') == 'resend':
            reason = _issue_reset_code(email)
            if reason == 'hourly':
                state, alert = 'hourly', RESET_COPY['hourly']
            elif reason == 'email':
                alert = EMAIL_FAILED
            elif not reason:
                notice = M.REG_CODE_SENT
            # cooldown: the page already shows the countdown
        else:
            result = verification.verify(email, 'reset', request.POST.get('code', '').strip())
            if result == 'ok':
                request.session['reset_verified'] = True
                _reset_touch(request)
                return redirect('accounts:reset_new')
            state = {'wrong': 'wrong', 'expired': 'expired', 'none': 'expired', 'locked': 'locked'}[result]
            alert = RESET_COPY[state]
    numbers = verification.status(email, 'reset')
    if not state and numbers['hourly'] and numbers['expires_in'] == 0:
        state, alert = 'hourly', RESET_COPY['hourly']
    return render(request, 'accounts/reset_verify.html', {
        'panel': 'story', 'email': email, 'state': state, 'alert': alert, 'notice': notice,
        'attempts_left': numbers['attempts_left'], 'expires_in': numbers['expires_in'],
        'cooldown': numbers['cooldown']})


# Step 3: choose the new password.
def reset_new(request):
    email = request.session.get('reset_email')
    if not request.session.get('reset_verified') or not email or _reset_stale(request):
        return redirect('accounts:forgot_password')
    ctx = {'errors': {}, 'panel': 'story', 'rules': [(k, label, False) for k, label in M.PW_RULES]}
    if request.method == 'POST':
        password = request.POST.get('password', '')
        confirm = request.POST.get('confirm', '')
        rules = validators.password_rules(password)
        ctx['rules'] = rules
        if not all(met for _, _, met in rules):
            ctx['errors'] = {'password': M.RESET_RULES_UNMET}
        elif password != confirm:
            ctx['errors'] = {'confirm': M.RESET_MISMATCH}
        else:
            user = _eligible_user(email)
            if user is None:                      # the account changed in the meantime
                _reset_clear(request)
                return redirect('accounts:forgot_password')
            user.set_password(password)           # other sessions stop working: Django ties them to the old hash
            user.must_change_password = False
            user.save(update_fields=['password', 'must_change_password'])
            cache.delete(_fail_key(email))        # clear the login lock for this email
            _notify_password_changed(user)
            _reset_clear(request)
            return redirect('accounts:reset_done')
    return render(request, 'accounts/reset_new.html', ctx)

# ===================================================================== admin portal sign-in
# /admin-portal/login accepts any account type. An administrator who still uses the default
# (temporary) password cannot enter yet: a one-time code is "emailed" (printed in the terminal in
# development), checked exactly like the password-reset code, and a new password must be chosen.
ADMIN_PURPOSE = 'admin_pw'
ADMIN_KEYS = ('adm_email', 'adm_verified', 'adm_ts')


def _account_block(user):
    """The message that stops a correct password from signing in, or ''."""
    profile = getattr(user, 'handyman_profile', None)
    if user.is_suspended:
        return M.SUSPENDED
    if not user.is_active:
        return M.DISABLED
    if profile and profile.status == HandymanProfile.STATUS_REJECTED:
        return M.REJECTED.format(reason=profile.rejection_reason)
    return ''


def _admin_needs_new_password(user):
    """True for an administrator on a temporary password."""
    if get_role(user) != 'admin':
        return False
    default = getattr(settings, 'ADMIN_DEFAULT_PASSWORD', '')
    return user.must_change_password or bool(default and user.check_password(default))


def _admin_clear(request):
    for key in ADMIN_KEYS:
        request.session.pop(key, None)


def _admin_stale(request):
    ts = request.session.get('adm_ts')
    return ts is None or time.time() - ts > RESET_SECONDS


def _admin_user(email):
    """The administrator the first-login flow is for, or None if anything changed meanwhile."""
    user = _eligible_user(email)
    return user if user is not None and get_role(user) == 'admin' else None


def admin_login(request):
    ctx = {'errors': {}, 'email': '', 'panel': 'admin'}
    if request.method == 'POST':
        email = request.POST.get('email', '').strip().lower()
        password = request.POST.get('password', '')
        ctx['email'] = email

        if not email or not password:
            if not email:
                ctx['errors']['email'] = M.EMAIL_REQUIRED
            if not password:
                ctx['errors']['password'] = M.PASSWORD_REQUIRED
        elif cache.get(_fail_key(email), 0) >= MAX_ATTEMPTS:
            ctx['alert'] = M.LOCKED
        else:
            user = authenticate(request, email=email, password=password)
            if user is None:
                fails = cache.get(_fail_key(email), 0) + 1
                cache.set(_fail_key(email), fails, LOCK_SECONDS)
                ctx['alert'] = M.INVALID_CREDENTIALS
            else:
                cache.delete(_fail_key(email))
                blocked = _account_block(user)
                if blocked:
                    ctx['alert'] = blocked
                elif user.role == 'admin' and get_role(user) is None:
                    ctx['alert'] = M.ADMIN_NOT_ACTIVATED
                elif _admin_needs_new_password(user):
                    # Not signed in yet: prove it is the owner with a one-time code first.
                    _admin_clear(request)
                    try:
                        if not verification.send_code(email, verification.issue(email, ADMIN_PURPOSE)):
                            ctx['alert'] = EMAIL_FAILED
                    except verification.VerificationLimit as limit:
                        if limit.reason == 'hourly':          # a recent code is still valid on "cooldown"
                            ctx['alert'] = M.CODE_HOURLY
                    if 'alert' not in ctx:
                        request.session['adm_email'] = email
                        request.session['adm_ts'] = time.time()
                        return redirect('accounts:admin_first_verify')
                else:
                    login(request, user, backend='accounts.backends.EmailBackend')
                    return redirect(_landing(user))
    return render(request, 'accounts/admin_login.html', ctx)


def admin_first_verify(request):
    email = request.session.get('adm_email')
    if not email or _admin_stale(request) or _admin_user(email) is None:
        return redirect('accounts:admin_login')
    state = alert = ''
    notice = M.ADMIN_CODE_SENT.format(email=email) if request.method == 'GET' else ''
    if request.method == 'POST':
        if request.POST.get('action') == 'resend':
            try:
                if verification.send_code(email, verification.issue(email, ADMIN_PURPOSE)):
                    notice = M.REG_CODE_SENT
                else:
                    alert = EMAIL_FAILED
            except verification.VerificationLimit as limit:
                if limit.reason == 'hourly':
                    state, alert = 'hourly', RESET_COPY['hourly']
        else:
            result = verification.verify(email, ADMIN_PURPOSE, request.POST.get('code', '').strip())
            if result == 'ok':
                request.session['adm_verified'] = True
                request.session['adm_ts'] = time.time()
                return redirect('accounts:admin_first_login')
            state = {'wrong': 'wrong', 'expired': 'expired', 'none': 'expired', 'locked': 'locked'}[result]
            alert = RESET_COPY[state]
    numbers = verification.status(email, ADMIN_PURPOSE)
    if not state and numbers['hourly'] and numbers['expires_in'] == 0:
        state, alert = 'hourly', RESET_COPY['hourly']
    return render(request, 'accounts/reset_verify.html', {
        'panel': 'admin', 'email': email, 'state': state, 'alert': alert, 'notice': notice,
        'attempts_left': numbers['attempts_left'], 'expires_in': numbers['expires_in'],
        'cooldown': numbers['cooldown'],
        'heading': 'Verify your administrator login', 'back_url': 'accounts:admin_login',
        'heading_sub': f'Enter the six-digit code sent to {email}.'})


def admin_first_new(request):
    email = request.session.get('adm_email')
    if not request.session.get('adm_verified') or not email or _admin_stale(request):
        return redirect('accounts:admin_login')
    ctx = {'errors': {}, 'panel': 'admin', 'rules': [(k, label, False) for k, label in M.PW_RULES],
           'heading': 'Set your new password', 'heading_sub': M.ADMIN_FIRST_SUBTITLE,
           'submit_label': 'Change password and continue'}
    if request.method == 'POST':
        password = request.POST.get('password', '')
        confirm = request.POST.get('confirm', '')
        rules = validators.password_rules(password)
        ctx['rules'] = rules
        user = _admin_user(email)
        if user is None:                          # the account changed in the meantime
            _admin_clear(request)
            return redirect('accounts:admin_login')
        if not all(met for _, _, met in rules):
            ctx['errors'] = {'password': M.RESET_RULES_UNMET}
        elif password != confirm:
            ctx['errors'] = {'confirm': M.RESET_MISMATCH}
        elif user.check_password(password) or password == getattr(settings, 'ADMIN_DEFAULT_PASSWORD', None):
            ctx['errors'] = {'password': M.ADMIN_PW_SAME}
        else:
            user.set_password(password)           # other sessions stop working
            user.must_change_password = False
            user.save(update_fields=['password', 'must_change_password'])
            cache.delete(_fail_key(email))
            _notify_password_changed(user)
            _admin_clear(request)
            login(request, user, backend='accounts.backends.EmailBackend')
            return redirect('dashboard:admin_dashboard')
    return render(request, 'accounts/reset_new.html', ctx)

# ===================================================================== provider status
def _save_missing(profile, files, brn_number):
    """Save the missing documents and BRN number, all or none, and tell the administrators.
    False when they could not be saved."""
    try:
        with _all_or_nothing() as stored:
            # Writing to the profile first makes a second upload sent at the same moment wait here. It then finds
            # nothing missing any more (or a decision already made), so it saves and sends nothing.
            waiting = HandymanProfile.objects.filter(pk=profile.pk, status=HandymanProfile.STATUS_PENDING)
            if not waiting.update(updated_at=timezone.now()):
                return True
            profile = waiting.get()
            missing = {name for name, _ in profile.missing_requirements()}
            files = {kind: f for kind, f in files.items() if kind in missing}
            brn_number = brn_number if 'brn_number' in missing else ''
            if not files and not brn_number:
                return True
            for kind, f in files.items():
                _store_document(profile, kind, f, stored)
            labels = [document.get_kind_display() for document in stored]
            if brn_number:
                profile.brn_number = brn_number
                profile.save(update_fields=['brn_number', 'updated_at'])
                labels.append('BRN number')
            _tell_admins(profile, 'Registration documents added',
                         f'added: {", ".join(labels)}. The registration is ready to review.')
    except (OSError, DatabaseError):
        logger.exception('Registration documents could not be saved')
        return False
    return True


@role_required('handyman')
def provider_status(request):
    """The logged-in handyman's own application status. Nobody else can see it.
    While pending, what is missing (a handyman who registered before the BRN was asked for) is added here, so an administrator can approve the application."""
    user = request.user
    profile = getattr(user, 'handyman_profile', None)
    pending = profile is not None and profile.status == HandymanProfile.STATUS_PENDING
    missing = profile.missing_requirements() if pending else []
    errors, brn_number = {}, ''
    if request.method == 'POST':
        if not missing:                           # already sent (sent twice) or already decided
            return redirect('accounts:provider_status')
        names = [name for name, _ in missing]
        files = {name: request.FILES.get(name) for name in names if name != 'brn_number'}
        errors = validators.validate_single_documents(files)
        if 'brn_number' in names:
            brn_number = validators.clean_brn(request.POST.get('brn_number'))
            errors.update(validators.validate_brn(brn_number))
        if not errors and _save_missing(profile, files, brn_number):
            request.session['documents_sent'] = True
            return redirect('accounts:provider_status')
        if not errors:
            errors = {names[0]: M.FILE_UPLOAD_FAILED}
    return render(request, 'accounts/provider_status.html', {
        'display_name': user.get_full_name() or user.username,
        'email': user.email,
        # a handyman created by an administrator has no application: treat as active
        'account_status': profile.status if profile else HandymanProfile.STATUS_ACTIVE,
        'rejection_reason': profile.rejection_reason if profile else '',
        'missing': [{'name': name, 'label': label, 'error': errors.get(name, '')} for name, label in missing],
        'brn_number': brn_number,
        'file_rules': FILE_RULES,
        'documents_sent': request.session.pop('documents_sent', False),
    })