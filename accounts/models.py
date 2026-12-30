from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.urls import reverse
from django.utils import timezone

class User(AbstractUser):
    ROLE_CUSTOMER = 'customer'
    ROLE_HANDYMAN = 'handyman'
    ROLE_ADMIN = 'admin'
    ROLE_CHOICES = [
        (ROLE_CUSTOMER, 'Customer'),
        (ROLE_HANDYMAN, 'Handyman'),
        (ROLE_ADMIN, 'Admin'),
    ]
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default=ROLE_CUSTOMER)
    phone = models.CharField(max_length=20, blank=True)   # 8-digit rule is enforced in the forms, not here
    additional_names = models.CharField(max_length=100, blank=True)
    address = models.CharField(max_length=255, blank=True)
    region = models.ForeignKey(
        'services.ServiceArea', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='residents',
    )
    is_suspended = models.BooleanField(default=False)
    must_change_password = models.BooleanField(default=False)   # admin first login
    terms_accepted_at = models.DateTimeField(null=True, blank=True)
    privacy_accepted_at = models.DateTimeField(null=True, blank=True)

    class Meta(AbstractUser.Meta):
        constraints = [
            models.UniqueConstraint(
                Lower('email'), condition=~Q(email=''), name='unique_user_email_ci',
            ),
        ]

    @property
    def is_customer(self):
        return self.role == self.ROLE_CUSTOMER

    @property
    def is_handyman(self):
        return self.role == self.ROLE_HANDYMAN


class HandymanProfile(models.Model):
    STATUS_PENDING = 'PENDING_APPROVAL'
    STATUS_ACTIVE = 'ACTIVE'
    STATUS_REJECTED = 'REJECTED'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending approval'),
        (STATUS_ACTIVE, 'Active'),
        (STATUS_REJECTED, 'Rejected'),
    ]

    # When the handyman usually works. Codes are stable: other pages may filter on them.
    WEEKDAYS, WEEKENDS, ALL_WEEK, ON_REQUEST = 'weekdays', 'weekends', 'all_week', 'on_request'
    AVAILABILITY_CHOICES = [
        (WEEKDAYS, 'Weekdays'),
        (WEEKENDS, 'Weekends'),
        (ALL_WEEK, 'Weekdays and weekends'),
        (ON_REQUEST, 'On request'),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='handyman_profile', limit_choices_to={'role': 'handyman'},
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    rejection_reason = models.TextField(blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    decision_notes = models.TextField(blank=True)
    bio = models.TextField(blank=True)
    availability = models.CharField(max_length=12, choices=AVAILABILITY_CHOICES, default=WEEKDAYS)
    # "Not taking new jobs": the handyman switches it on himself. Use is_paused, a pause with a date ends by itself.
    paused = models.BooleanField('Not taking new jobs', default=False)
    paused_until = models.DateField('Back on', null=True, blank=True)       # the first day he takes jobs again
    years_experience = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MaxValueValidator(60)])
    # Private folder: opened only through dashboard.views.handyman_photo. Prepared by accounts/photos.py.
    photo = models.ImageField(upload_to='handyman_photos/%Y/%m/', blank=True)
    categories = models.ManyToManyField('services.ServiceCategory', blank=True, related_name='handymen')
    services = models.ManyToManyField('services.Service', blank=True, related_name='handymen')
    skills = models.ManyToManyField('services.Skill', blank=True, related_name='handymen')
    service_areas = models.ManyToManyField('services.ServiceArea', blank=True, related_name='handymen')
    brn_number = models.CharField('BRN number', max_length=20, blank=True)   # business registration number
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.user} ({self.get_status_display()})'

    @property
    def is_approved(self):
        return self.status == self.STATUS_ACTIVE

    @property
    def is_paused(self):
        """True while the handyman takes no new jobs. Same rule as bookings.handymen.not_paused()."""
        return self.paused and (self.paused_until is None or timezone.localdate() < self.paused_until)

    @property
    def photo_url(self):
        """Address of the photo, or ''. It changes with every new photo, so browsers never show an old one."""
        if not self.photo:
            return ''
        version = self.photo.name.rsplit('/', 1)[-1][:8]
        return reverse('dashboard:handyman_photo', args=[self.user_id]) + f'?v={version}'

    def clean(self):
        if self.user_id and self.user.role != User.ROLE_HANDYMAN:
            raise ValidationError({'user': 'The selected user is not a handyman.'})
        # Editing one profile in Django admin follows the same rule as Registration Verification. A handyman who is
        # already active (approved before the BRN was asked for) can still be edited.
        if self.status == self.STATUS_ACTIVE:
            was_active = self.pk and HandymanProfile.objects.filter(pk=self.pk, status=self.STATUS_ACTIVE).exists()
            missing = [] if was_active else self.missing_requirements()
            if missing:
                labels = ', '.join(label for _, label in missing)
                raise ValidationError({'status': f'Cannot approve yet. Missing: {labels}.'})

    def requirements(self):
        """What is needed before approval: [(name, label, is it there?), ...]: the ID card photo, the BRN document
        and the BRN number. The names are also the field names of the forms."""
        uploaded = set(self.documents.values_list('kind', flat=True)) if self.pk else set()
        labels = dict(ProviderDocument.KIND_CHOICES)
        rows = [(kind, labels[kind], kind in uploaded) for kind in ProviderDocument.REQUIRED_KINDS]
        return rows + [('brn_number', 'BRN number', bool(self.brn_number))]

    def missing_requirements(self):
        return [(name, label) for name, label, there in self.requirements() if not there]
        
class EmailVerification(models.Model):
    """One-time email codes for registration and password reset. Only a hash is stored."""
    PURPOSE_REGISTER = 'register'
    PURPOSE_RESET = 'reset'

    email = models.EmailField()
    purpose = models.CharField(max_length=10)
    code_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(default=timezone.now)
    attempts = models.PositiveSmallIntegerField(default=0)
    used = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=['email', 'purpose', 'created_at'])]
        
class ProviderDocument(models.Model):
    """An ID photo, BRN document or certificate uploaded by a handyman. Private: only administrators may view."""
    KIND_ID = 'id_photo'
    KIND_BRN = 'brn'
    KIND_CERTIFICATE = 'certificate'
    KIND_CHOICES = [(KIND_ID, 'ID card photo'), (KIND_BRN, 'BRN document'), (KIND_CERTIFICATE, 'Certificate')]
    REQUIRED_KINDS = (KIND_ID, KIND_BRN)   # an administrator cannot approve a handyman without these

    profile = models.ForeignKey(HandymanProfile, on_delete=models.CASCADE, related_name='documents')
    kind = models.CharField(max_length=12, choices=KIND_CHOICES)
    file = models.FileField(upload_to='handyman_documents/%Y/%m/')
    original_name = models.CharField(max_length=255)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # One ID card photo and one BRN document each, also when two are sent at the same moment
            models.UniqueConstraint(fields=['profile', 'kind'], condition=models.Q(kind__in=['id_photo', 'brn']),
                                    name='one_required_document_per_kind'),
        ]

    def __str__(self):
        return f'{self.profile} - {self.get_kind_display()}'