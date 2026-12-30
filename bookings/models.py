#YOU MAY REMOVE THE CODE BELOW-IT WAS ONLY USED FOR TESTING PURPOSES

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.urls import reverse

from .thread_models import RequestMessage, WorkReminder  # noqa: F401  (they live in thread_models.py)
from .reschedule_models import RescheduleRequest  # noqa: F401  (it lives in reschedule_models.py)

class ServiceRequest(models.Model):
    SLOT_MORNING = 'morning'
    SLOT_AFTERNOON = 'afternoon'
    SLOT_CHOICES = [
        (SLOT_MORNING, 'Morning'),
        (SLOT_AFTERNOON, 'Afternoon'),
    ]

    STATUS_SUBMITTED = 'submitted'
    STATUS_REVIEWING = 'reviewing'
    STATUS_ASSIGNED = 'assigned'
    STATUS_BOOKED = 'booked'
    STATUS_CANCELLED = 'cancelled'
    STATUS_COMPLETED = 'completed'
    STATUS_CHOICES = [
        (STATUS_SUBMITTED, 'Submitted'),
        (STATUS_REVIEWING, 'Under review'),
        (STATUS_ASSIGNED, 'Sent to handymen'),
        (STATUS_BOOKED, 'Booked'),
        (STATUS_CANCELLED, 'Cancelled'),
        (STATUS_COMPLETED, 'Completed'),
    ]

    # Who provides the materials, chosen by the customer on the request form.
    # Empty only on requests made before this field existed.
    MATERIALS_CUSTOMER = 'customer'
    MATERIALS_HANDYMAN = 'handyman'
    MATERIALS_CHOICES = [
        (MATERIALS_CUSTOMER, 'Customer provides the materials'),
        (MATERIALS_HANDYMAN, 'Handyman buys the materials, customer repays'),
    ]

    reference = models.CharField(max_length=20, unique=True, editable=False, blank=True)
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='service_requests', limit_choices_to={'role': 'customer'})
    chosen_handyman = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='chosen_for_requests', limit_choices_to={'role': 'handyman'},
    )
    service_category = models.CharField(max_length=100, blank=True)
    problem_description = models.TextField(blank=True)
    service_address = models.CharField(max_length=255, blank=True)
    contact_name = models.CharField(max_length=100, blank=True)
    contact_phone = models.CharField(max_length=20, blank=True)
    contact_email = models.EmailField(blank=True)
    preferred_date = models.DateField(null=True, blank=True)
    preferred_slot = models.CharField(max_length=10, choices=SLOT_CHOICES, blank=True)
    status = models.CharField(max_length=20, choices=[('requested', 'Requested')] + STATUS_CHOICES, default='requested')
    materials_provider = models.CharField(max_length=10, choices=MATERIALS_CHOICES, blank=True)

    # Filled when the request is cancelled. cancelled_at fills itself (see save); the other two are empty when
    # the system or an older page cancelled it.
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='service_requests_cancelled',
    )
    cancel_reason = models.CharField(max_length=300, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.reference} {self.service_category}'

    def clean(self):
        errors = {}
        if self.customer_id and self.customer.role != 'customer':
            errors['customer'] = 'The selected user is not a customer.'
        if self.chosen_handyman_id and self.chosen_handyman.role != 'handyman':
            errors['chosen_handyman'] = 'Choose an active handyman.'
        elif self.chosen_handyman_id and not self.chosen_handyman.is_active:
            errors['chosen_handyman'] = 'This handyman is not active.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        creating = self.pk is None
        if self.status == self.STATUS_CANCELLED and self.cancelled_at is None:
            self.cancelled_at = timezone.now()          # whichever page cancelled it
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = {*kwargs['update_fields'], 'cancelled_at'}
        super().save(*args, **kwargs)
        if creating and not self.reference:
            self.reference = f'SR-{1000 + self.pk}'
            super().save(update_fields=['reference'])


class ServiceRequestAssignment(models.Model):
    STATUS_SENT = 'sent'
    STATUS_ACCEPTED = 'accepted'
    STATUS_REJECTED = 'rejected'
    STATUS_WITHDRAWN = 'withdrawn'      # taken back before the handyman answered
    STATUS_ENDED = 'ended'              # the handyman accepted, then left or was replaced, or the request was cancelled
    STATUS_CHOICES = [
        (STATUS_SENT, 'Sent'),
        (STATUS_ACCEPTED, 'Accepted'),
        (STATUS_REJECTED, 'Rejected'),
        (STATUS_WITHDRAWN, 'Withdrawn'),
        (STATUS_ENDED, 'Ended after acceptance'),
    ]

    # A handyman with one of these is not asked again for the same request. A withdrawn offer was never answered.
    ASKED = (STATUS_SENT, STATUS_ACCEPTED, STATUS_REJECTED, STATUS_ENDED)

    # Why an accepted offer ended, and who ended it. The performance pages count these.
    END_NO_SHOW, END_UNAVAILABLE, END_CUSTOMER_CANCELLED, END_PRICE, END_NO_QUOTATION, END_OTHER = (
        'no_show', 'unavailable', 'customer_cancelled', 'price_declined', 'no_quotation', 'other')
    END_REASON_CHOICES = [
        (END_NO_SHOW, 'Did not show up'),
        (END_UNAVAILABLE, 'Not available any more'),
        (END_CUSTOMER_CANCELLED, 'Request cancelled'),
        (END_PRICE, 'Price declined'),
        (END_NO_QUOTATION, 'No quotation in time'),
        (END_OTHER, 'Other'),
    ]
    ENDED_BY_CHOICES = [('customer', 'Customer'), ('handyman', 'Handyman'), ('admin', 'Administrator'),
                        ('system', 'Automatic')]          # a time limit (bookings/deadlines.py)

    service_request = models.ForeignKey(
        ServiceRequest,
        on_delete=models.PROTECT,
        related_name='handyman_responses',
    )
    handyman = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='service_request_assignments',
        limit_choices_to={'role': 'handyman'},
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_SENT)
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='service_requests_sent',
    )
    sent_at = models.DateTimeField(auto_now_add=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    response_note = models.TextField(blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)        # ended, or taken back before an answer
    ended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    ended_by_role = models.CharField(max_length=10, choices=ENDED_BY_CHOICES, blank=True)
    end_reason = models.CharField(max_length=20, choices=END_REASON_CHOICES, blank=True)
    end_note = models.TextField(blank=True)

    class Meta:
        ordering = ['-sent_at']
        constraints = [
            models.UniqueConstraint(
                fields=['service_request', 'handyman'],
                condition=models.Q(status__in=('sent', 'accepted', 'rejected', 'ended')),
                name='one_handyman_offer_per_request',
            ),
        ]

    def __str__(self):
        return f'{self.service_request.reference} → {self.handyman}'

    def clean(self):
        if self.handyman_id and self.handyman.role != 'handyman':
            raise ValidationError({'handyman': 'The selected user is not a handyman.'})


class HandymanWatch(models.Model):
    """The customer asked to be told when a handyman can take the request, because nobody is left to choose
    (bookings/waiting.py). It is deleted when the request is cancelled or sent to somebody."""
    service_request = models.OneToOneField(ServiceRequest, on_delete=models.CASCADE, related_name='handyman_watch')
    created_at = models.DateTimeField(auto_now_add=True)
    notified_at = models.DateTimeField(null=True, blank=True)       # set once, when the customer was told

    class Meta:
        ordering = ['created_at', 'pk']

    def __str__(self):
        return f'{self.service_request.reference} waits for a handyman'


class DeadlineNotice(models.Model):
    """A step of bookings/deadlines.py that was done for a request, so it happens once however often the task runs."""
    service_request = models.ForeignKey(ServiceRequest, on_delete=models.CASCADE, related_name='deadline_notices')
    kind = models.CharField(max_length=20)                      # for example 'quote_reminder'
    key = models.CharField(max_length=60)                       # whose turn, and since when: a new wait is a new key
    sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['service_request', 'kind', 'key'], name='one_deadline_step')]

    def __str__(self):
        return f'{self.service_request.reference} {self.kind}'


class Appointment(models.Model):
    SLOT_CHOICES = ServiceRequest.SLOT_CHOICES

    TYPE_INSPECTION = 'inspection'
    TYPE_SERVICE = 'service'
    TYPE_CHOICES = [
        (TYPE_INSPECTION, 'Inspection visit'),
        (TYPE_SERVICE, 'Service appointment'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_CONFIRMED = 'confirmed'
    STATUS_CANCELLED = 'cancelled'
    STATUS_COMPLETED = 'completed'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_CONFIRMED, 'Confirmed'),
        (STATUS_CANCELLED, 'Cancelled'),
        (STATUS_COMPLETED, 'Completed'),
    ]

    CUSTOMER_PENDING = 'pending'
    CUSTOMER_ACCEPTED = 'accepted'
    CUSTOMER_REJECTED = 'rejected'
    CUSTOMER_RESPONSE_CHOICES = [
        (CUSTOMER_PENDING, 'Waiting for customer'),
        (CUSTOMER_ACCEPTED, 'Accepted'),
        (CUSTOMER_REJECTED, 'Declined'),
    ]

    service_request = models.ForeignKey(
        ServiceRequest,
        on_delete=models.PROTECT,
        related_name='appointments',
    )
    handyman = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='appointments',
        limit_choices_to={'role': 'handyman'},
    )
    appointment_type = models.CharField(max_length=12, choices=TYPE_CHOICES, default=TYPE_SERVICE)
    appointment_date = models.DateField()
    time_slot = models.CharField(max_length=10, choices=SLOT_CHOICES)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    customer_response = models.CharField(
        max_length=10, choices=CUSTOMER_RESPONSE_CHOICES, default=CUSTOMER_PENDING,
    )
    notes = models.TextField(blank=True)
    cancellation_reason = models.CharField(max_length=300, blank=True)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='appointments_confirmed',
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['appointment_date', 'time_slot']
        constraints = [
            models.UniqueConstraint(
                fields=['handyman', 'appointment_date', 'time_slot'],
                condition=Q(status='confirmed'),
                name='no_overlapping_confirmed_handyman_slots',
            ),
            models.UniqueConstraint(
                fields=['service_request', 'appointment_type'],
                condition=Q(status__in=['pending', 'confirmed']),
                name='one_active_appointment_per_request_type',
            ),
        ]

    def __str__(self):
        return f'{self.service_request.reference} · {self.appointment_date} · {self.handyman}'
    
    @property
    def reference(self):
        """One reference for every portal."""
        return f'APT-{1000 + self.pk}'

    def clean(self):
        errors = {}
        if self.handyman_id and self.handyman.role != 'handyman':
            errors['handyman'] = 'The selected user is not a handyman.'

        if self.service_request_id and self.handyman_id:
            accepted = ServiceRequestAssignment.objects.filter(
                service_request_id=self.service_request_id,
                handyman_id=self.handyman_id,
                status=ServiceRequestAssignment.STATUS_ACCEPTED,
            ).exists()
            if not accepted:
                errors['handyman'] = 'The handyman must accept this service request first.'

        if self.status == self.STATUS_CONFIRMED and self.service_request_id:
            if self.customer_response != self.CUSTOMER_ACCEPTED:
                errors['status'] = 'The customer must accept the appointment proposal before confirmation.'
            if self.appointment_type == self.TYPE_SERVICE:
                from .services import service_payment_readiness
                if not service_payment_readiness(self.service_request)['ready']:
                    errors['status'] = 'The service and any material quotation must be accepted and paid before confirmation.'

        if self.status == self.STATUS_CONFIRMED and self.handyman_id and self.appointment_date:
            overlapping = Appointment.objects.filter(
                handyman_id=self.handyman_id,
                appointment_date=self.appointment_date,
                time_slot=self.time_slot,
                status=self.STATUS_CONFIRMED,
            )
            if self.pk:
                overlapping = overlapping.exclude(pk=self.pk)
            if overlapping.exists():
                errors['time_slot'] = 'This handyman already has a confirmed appointment in this slot.'

        if errors:
            raise ValidationError(errors)


class AppointmentEvent(models.Model):
    """Append-only history for appointment proposals and status changes."""

    CREATED = 'created'
    RESCHEDULED = 'rescheduled'
    RESCHEDULE_ACCEPTED = 'reschedule_accepted'
    RESCHEDULE_DECLINED = 'reschedule_declined'
    CUSTOMER_ACCEPTED = 'customer_accepted'
    CUSTOMER_REJECTED = 'customer_rejected'
    CONFIRMED = 'confirmed'
    COMPLETED = 'completed'
    CANCELLED = 'cancelled'
    EVENT_CHOICES = [
        (CREATED, 'Proposal sent'),
        (RESCHEDULED, 'Alternative proposed'),
        (RESCHEDULE_ACCEPTED, 'Visit moved by agreement'),
        (RESCHEDULE_DECLINED, 'Move request declined'),
        (CUSTOMER_ACCEPTED, 'Customer accepted'),
        (CUSTOMER_REJECTED, 'Customer declined'),
        (CONFIRMED, 'Appointment confirmed'),
        (COMPLETED, 'Appointment completed'),
        (CANCELLED, 'Appointment cancelled'),
    ]

    appointment = models.ForeignKey(Appointment, on_delete=models.CASCADE, related_name='events')
    event_type = models.CharField(max_length=24, choices=EVENT_CHOICES)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='appointment_events',
    )
    detail = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['created_at', 'pk']


class HandymanProfileRequest(models.Model):
    TYPE_SERVICE = 'service'
    TYPE_SKILL = 'skill'
    TYPE_CHOICES = [
        (TYPE_SERVICE, 'Service'),
        (TYPE_SKILL, 'Skill'),
    ]

    ACTION_ADD = 'add'
    ACTION_MODIFY = 'modify'
    ACTION_REMOVE = 'remove'
    ACTION_CHOICES = [
        (ACTION_ADD, 'Add'),
        (ACTION_MODIFY, 'Modify'),
        (ACTION_REMOVE, 'Remove'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUS_WITHDRAWN = 'withdrawn'      # taken back by the handyman before an answer
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_APPROVED, 'Approved'),
        (STATUS_REJECTED, 'Rejected'),
        (STATUS_WITHDRAWN, 'Withdrawn'),
    ]

    handyman = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='profile_change_requests',
        limit_choices_to={'role': 'handyman'},
    )
    request_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    action = models.CharField(max_length=10, choices=ACTION_CHOICES)
    current_value = models.CharField(max_length=120, blank=True)
    requested_value = models.CharField(max_length=120, blank=True)
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    admin_note = models.TextField(blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='handyman_profile_requests_reviewed',
    )

    class Meta:
        ordering = ['status', '-submitted_at']

    def __str__(self):
        value = self.requested_value or self.current_value
        return f'{self.handyman} · {self.get_action_display()} {self.get_request_type_display()}: {value}'

    def clean(self):
        if self.handyman_id and self.handyman.role != 'handyman':
            raise ValidationError({'handyman': 'The selected user is not a handyman.'})
        if self.action in (self.ACTION_ADD, self.ACTION_MODIFY) and not self.requested_value.strip():
            raise ValidationError({'requested_value': 'Enter the requested service or skill.'})
        if self.action in (self.ACTION_MODIFY, self.ACTION_REMOVE) and not self.current_value.strip():
            raise ValidationError({'current_value': 'Enter the current service or skill.'})


class ServiceRequestAttachment(models.Model):
    """A photo the customer attached to a service request. Private: opened only through
    bookings.views.attachment_file, never from a public address."""
    service_request = models.ForeignKey(ServiceRequest, on_delete=models.CASCADE, related_name='attachments')
    image = models.ImageField(upload_to='service_request_photos/%Y/%m/')
    original_name = models.CharField(max_length=255, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['uploaded_at', 'pk']

    def __str__(self):
        return f'{self.service_request.reference} photo {self.pk}'

    def get_absolute_url(self):
        return reverse('bookings:attachment_file', args=[self.pk])


class InspectionRequest(models.Model):
    """A handyman asks for a site visit because the job cannot be priced from the photos.
    The customer accepts or declines the visit and its fee; the admin schedules it only once accepted."""
    REQUESTED, ACCEPTED, DECLINED, CLOSED = 'requested', 'accepted', 'declined', 'closed'
    STATUS_CHOICES = [
        (REQUESTED, 'Waiting for customer'), (ACCEPTED, 'Accepted by customer'),
        (DECLINED, 'Declined by customer'), (CLOSED, 'Not needed'),      # closed: the handyman quoted without a visit
    ]

    service_request = models.ForeignKey(
        ServiceRequest, on_delete=models.CASCADE, related_name='inspection_requests')
    handyman = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='inspection_requests')
    reason = models.TextField(max_length=500)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=REQUESTED)
    # The fee shown to the customer. Kept here so a later change in Settings does not change what they agreed to
    fee = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['service_request', 'handyman'], name='one_inspection_per_handyman_request'),
        ]

    def __str__(self):
        return f'{self.service_request.reference} inspection ({self.status})'