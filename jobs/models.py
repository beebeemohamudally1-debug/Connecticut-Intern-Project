from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import (
    FileExtensionValidator,
    MaxValueValidator,
    MinValueValidator,
)
from django.db import models
from django.utils import timezone
from datetime import timedelta
from bookings.models import ServiceRequest

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB, as in the registration rules


def validate_file_size(f):
    if f.size > MAX_UPLOAD_BYTES:
        raise ValidationError('File must be 5 MB or smaller.')


class Job(models.Model):
    ASSIGNED = 'assigned'
    IN_PROGRESS = 'in_progress'
    ON_HOLD = 'on_hold'
    COMPLETED = 'completed'
    CANCELLED = 'cancelled'

    STATUS_CHOICES = [
        (ASSIGNED, 'Assigned'),
        (IN_PROGRESS, 'In progress'),
        (ON_HOLD, 'On hold'),
        (COMPLETED, 'Completed'),
        (CANCELLED, 'Cancelled'),
    ]

    OPEN_STATUSES = (ASSIGNED, IN_PROGRESS, ON_HOLD)

    PAYOUT_NONE = 'none'
    PAYOUT_WAITING = 'waiting_for_payout'
    PAYOUT_FINISHED = 'finished_work'
    PAYOUT_CHOICES = [
        (PAYOUT_NONE, '-'),
        (PAYOUT_WAITING, 'Waiting for payout'),
        (PAYOUT_FINISHED, 'Finished work'),
    ]

    reference = models.CharField(max_length=20, unique=True, editable=False, blank=True)
    service_request = models.ForeignKey(
        ServiceRequest,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='jobs',
    )
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='customer_jobs', limit_choices_to={'role': 'customer'})
    handyman = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='handyman_jobs', limit_choices_to={'role': 'handyman'})
    service_name = models.CharField(max_length=100)
    description = models.TextField()
    address = models.CharField(max_length=255)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=ASSIGNED)
    hold_reason = models.TextField(blank=True)
    waiting_on = models.CharField(max_length=30, blank=True)
    scheduled_start = models.DateTimeField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    completion_notes = models.TextField(blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    payout_stage = models.CharField(max_length=20, choices=PAYOUT_CHOICES, default=PAYOUT_NONE)

    is_flagged = models.BooleanField(default=False)
    flag_reason = models.TextField(blank=True)
    flagged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+')
    flagged_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.reference} {self.service_name}'

    def clean(self):
        if self.customer_id and self.customer.role != 'customer':
            raise ValidationError({'customer': 'This user is not a customer.'})
        if self.handyman_id and self.handyman.role != 'handyman':
            raise ValidationError({'handyman': 'This user is not a handyman.'})

    def save(self, *args, **kwargs):
        creating = self.pk is None
        super().save(*args, **kwargs)
        if creating and not self.reference:
            self.reference = f'JOB-{1000 + self.pk}'
            super().save(update_fields=['reference'])

    @property
    def is_open(self):
        return self.status in self.OPEN_STATUSES

    @property
    def is_delayed(self):
        """Open job past its due date (FR-A-6.5)."""
        return bool(self.due_date and self.is_open and self.due_date < timezone.localdate())

    @property
    def finished_visits(self):
        """Visits with both a clock-in and a clock-out. One that is still open does not count yet.
        List pages should prefetch time_logs."""
        return [log for log in self.time_logs.all() if log.clocked_out_at]

    @property
    def time_taken(self):
        """Total time on site over every finished visit, or None when no time was recorded (which is not 0)."""
        visits = self.finished_visits
        return sum((log.duration for log in visits), timedelta()) if visits else None

    @property
    def time_taken_label(self):
        """'3 h 15 min over 2 visits', or 'Time not recorded'."""
        visits = self.finished_visits
        if not visits:
            return 'Time not recorded'
        hours, minutes = divmod(round(self.time_taken.total_seconds() / 60), 60)
        parts = [f'{hours} h'] if hours else []
        if minutes:
            parts.append(f'{minutes} min')
        text = ' '.join(parts) or 'Under 1 min'
        return f'{text} over {len(visits)} visits' if len(visits) > 1 else text

    @property
    def badge(self):
        return {
            self.ASSIGNED: 'bl',
            self.IN_PROGRESS: 'ye',
            self.ON_HOLD: 'ye',
            self.COMPLETED: 'gr',
            self.CANCELLED: 're',
        }[self.status]


class JobAddressLocation(models.Model):
    """Administrator-confirmed reference pin for this exact booked job address."""
    job = models.OneToOneField(Job, on_delete=models.CASCADE, related_name='address_location')
    address_snapshot = models.CharField(max_length=255)
    latitude = models.DecimalField(max_digits=9, decimal_places=6,
                                   validators=[MinValueValidator(-90), MaxValueValidator(90)])
    longitude = models.DecimalField(max_digits=9, decimal_places=6,
                                    validators=[MinValueValidator(-180), MaxValueValidator(180)])
    confirmed_at = models.DateTimeField(default=timezone.now)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                     null=True, related_name='+')

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(latitude__gte=-90, latitude__lte=90),
                                   name='job_address_latitude_range'),
            models.CheckConstraint(condition=models.Q(longitude__gte=-180, longitude__lte=180),
                                   name='job_address_longitude_range'),
        ]


class TimeLog(models.Model):
    """Arrival and clock-out times recorded by the handyman (FR-H-5.3)."""
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name='time_logs')
    arrived_at = models.DateTimeField()
    clocked_out_at = models.DateTimeField(null=True, blank=True)

    clock_in_latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(-90),
            MaxValueValidator(90),
        ],
    )

    clock_in_longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(-180),
            MaxValueValidator(180),
        ],
    )

    clock_in_accuracy = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )

    clock_out_latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(-90),
            MaxValueValidator(90),
        ],
    )

    clock_out_longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(-180),
            MaxValueValidator(180),
        ],
    )

    clock_out_accuracy = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )

    class Meta:
        ordering = ['-arrived_at']

    def clean(self):
        if self.clocked_out_at and self.arrived_at and self.clocked_out_at < self.arrived_at:
            raise ValidationError('Clock-out time cannot be before arrival time.')

    @property
    def duration(self):
        return (self.clocked_out_at - self.arrived_at) if self.clocked_out_at else None

    @property
    def hours(self):
        d = self.duration
        return round(d.total_seconds() / 3600, 2) if d else None


class ProgressReport(models.Model):
    """One daily work report per job per day (FR-H-5.7, FR-A-6.3)."""
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name='reports')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    report_date = models.DateField(default=timezone.localdate)
    details = models.TextField()
    percent_complete = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(100)])
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-report_date']
        constraints = [models.UniqueConstraint(fields=['job', 'report_date'], name='one_report_per_job_day')]


class WorkEvidence(models.Model):
    """Photo of the work (FR-A-6.4)."""
    job = models.ForeignKey(
        Job,
        on_delete=models.CASCADE,
        related_name='evidence',
    )
    report = models.ForeignKey(
        ProgressReport,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='photos',
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='+',
    )
    image = models.ImageField(
        upload_to='job_evidence/%Y/%m/',
        validators=[
            FileExtensionValidator(['jpg', 'jpeg', 'png']),
            validate_file_size,
        ],
    )
    caption = models.CharField(max_length=200, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']

    def clean(self):
        super().clean()
        if self.report_id and self.job_id:
            if self.report.job_id != self.job_id:
                raise ValidationError({
                    'report': 'The report must belong to the same job.'
                })

class VisitAttempt(models.Model):
    """A journey or unsuccessful attempt, separate from working time (spec 5.1, 8)."""

    TRAVELLING, ARRIVED, ABSENT, WITHDRAWN, EXPIRED = (
        'travelling', 'arrived', 'absent', 'withdrawn', 'expired',
    )
    STATUS_CHOICES = [
        (TRAVELLING, 'On the way'), (ARRIVED, 'Arrived'),
        (ABSENT, 'Customer not at home'), (WITHDRAWN, 'Travel update cancelled'),
        (EXPIRED, 'Travel update expired'),
    ]

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name='visit_attempts')
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=TRAVELLING)
    departed_at = models.DateTimeField(null=True, blank=True)
    time_log = models.OneToOneField(TimeLog, null=True, blank=True, on_delete=models.CASCADE,
                                    related_name='journey')
    reported_at = models.DateTimeField(null=True, blank=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    note = models.TextField(blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True,
                                   validators=[MinValueValidator(-90), MaxValueValidator(90)])
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True,
                                    validators=[MinValueValidator(-180), MaxValueValidator(180)])
    accuracy = models.FloatField(null=True, blank=True, validators=[MinValueValidator(0)])
    photo = models.ImageField(upload_to='visit_attempt_evidence/%Y/%m/', blank=True,
                              validators=[FileExtensionValidator(['jpg', 'jpeg', 'png']),
                                          validate_file_size])
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name='+')
    review_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['job'], condition=models.Q(status='travelling'),
                                    name='one_travelling_attempt_per_job'),
            models.UniqueConstraint(fields=['job'], condition=models.Q(status='absent', reviewed_at__isnull=True),
                                    name='one_pending_absence_per_job'),
        ]

    @property
    def pending_review(self):
        return self.status == self.ABSENT and self.reviewed_at is None


class VisitLocationIssue(models.Model):
    """A reported capture failure; never a fabricated arrival or clock-out."""

    CLOCK_IN, CLOCK_OUT, COMPLETE, ABSENCE = 'clock_in', 'clock_out', 'complete', 'absence'
    ACTIONS = [(CLOCK_IN, 'Clock in'), (CLOCK_OUT, 'Clock out'),
               (COMPLETE, 'Final clock-out'), (ABSENCE, 'Customer not at home')]
    REASONS = [
        ('denied', 'Location permission denied'),
        ('unavailable', 'Location unavailable'),
        ('timeout', 'Location request timed out'),
        ('unsupported', 'Browser does not support location'),
        ('insecure', 'Secure connection required'),
        ('unknown', 'Location capture failed'),
        ('invalid', 'Missing or invalid location readings'),
    ]
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name='location_issues')
    action = models.CharField(max_length=12, choices=ACTIONS)
    reason = models.CharField(max_length=12, choices=REASONS)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-recorded_at', '-pk']
