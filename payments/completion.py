"""Completion and review of a job, before the handyman is paid (spec 6.3, swimlane 14.8).

    handyman completes the job  -> the customer has a few days to answer
    customer confirms           -> the job is confirmed
    customer reports a problem  -> the payout waits for the complaint (see disputes.py)
    customer is silent          -> after the deadline the job is confirmed by itself (confirm_overdue)
    administrator reviews       -> the job and its expenses are checked; only then can the handyman be paid

The number of days is an open decision in the spec (section 13), so it is a setting, COMPLETION_CONFIRM_DAYS.
This record lives in the payments app, so the jobs app keeps its own tables.
A completed job that has no record at all was completed before this existed: it counts as confirmed, and still
needs the administrator's review."""
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone

User = settings.AUTH_USER_MODEL


def confirm_days():
    return int(getattr(settings, 'COMPLETION_CONFIRM_DAYS', 3))


def _tell(user, title, message, url=''):
    """Best effort: a notification problem must never stop the job."""
    try:
        from notifications.services import notify_user
        notify_user(user, 'job', title, message, url=url)
    except Exception:
        pass


def _tell_admins(title, message, url=''):
    try:
        from notifications.services import notify_admins
        notify_admins('job', title, message, url=url)
    except Exception:
        pass


class JobCompletion(models.Model):
    WAITING, CONFIRMED, PROBLEM = 'waiting', 'confirmed', 'problem_reported'
    STATUS_CHOICES = [(WAITING, 'Waiting for the customer'), (CONFIRMED, 'Confirmed'), (PROBLEM, 'Problem reported')]

    job = models.OneToOneField('jobs.Job', on_delete=models.CASCADE, related_name='completion')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=WAITING)
    deadline = models.DateTimeField()
    responded_at = models.DateTimeField(null=True, blank=True)
    auto_confirmed = models.BooleanField(default=False)          # confirmed because the customer did not answer
    problem_note = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.job.reference}: {self.get_status_display()}'

    @property
    def is_waiting(self):
        return self.status == self.WAITING

    @property
    def is_confirmed(self):
        return self.status == self.CONFIRMED

    @property
    def is_reviewed(self):
        return self.reviewed_at is not None

    # ---- start ----
    @classmethod
    def start(cls, job):
        """Called when the handyman completes the job: the customer has COMPLETION_CONFIRM_DAYS days to answer."""
        completion, created = cls.objects.get_or_create(
            job=job, defaults={'deadline': timezone.now() + timedelta(days=confirm_days())})
        if created:
            _tell(job.customer, 'Please confirm the job is complete',
                  f'{job.reference} was marked completed by your handyman. Confirm it, or report a problem, by '
                  f'{timezone.localtime(completion.deadline):%d/%m/%Y}. If you do not answer, it is confirmed for you.',
                  reverse('jobs:detail', args=[job.pk]))
        return completion

    # ---- the customer ----
    def _check_customer(self, user):
        if user != self.job.customer:
            raise ValidationError("Only the customer of this job can answer.")
        if self.status != self.WAITING:
            raise ValidationError("This job has already been answered.")

    def confirm(self, user):
        self._check_customer(user)
        self.status, self.responded_at = self.CONFIRMED, timezone.now()
        self.save(update_fields=['status', 'responded_at'])
        self._after_confirmed(f'The customer confirmed {self.job.reference}.')

    def report_problem(self, user, note):
        self._check_customer(user)
        note = (note or '').strip()
        if not note:
            raise ValidationError("Say what the problem is.")
        self.status, self.responded_at, self.problem_note = self.PROBLEM, timezone.now(), note
        self.save(update_fields=['status', 'responded_at', 'problem_note'])
        ref = self.job.reference
        _tell_admins(f'Problem reported on {ref}', f'The customer reported a problem on {ref}: {note}',
                     reverse('jobs:detail', args=[self.job_id]))
        _tell(self.job.handyman, f'Problem reported on {ref}',
              f'The customer reported a problem on {ref}. Your payout waits until it is settled.',
              reverse('jobs:detail', args=[self.job_id]))

    def _after_confirmed(self, text):
        ref = self.job.reference
        _tell_admins(f'{ref} is confirmed: ready for your review', text + ' Review the job and its expenses.',
                     reverse('jobs:detail', args=[self.job_id]))
        _tell(self.job.handyman, f'{ref} confirmed',
              text + ' The administrator reviews it next, then your payout is planned.',
              reverse('jobs:detail', args=[self.job_id]))

    # ---- the administrator ----
    def settle_problem(self):
        """The complaint on this job is resolved (or the administrator closes the problem): the job goes on."""
        if self.status == self.PROBLEM:
            self.status = self.CONFIRMED
            self.save(update_fields=['status'])
            self._after_confirmed(f'The problem on {self.job.reference} is settled.')

    def review(self, admin, note=''):
        from .models import MaterialPurchaseRequest, Quotation
        from .quotations import (
            final_waiting_for,
            send_final_if_ready,
        )

        if getattr(admin, 'role', None) != 'admin':
            raise ValidationError(
                "Only an administrator can review a job."
            )

        with transaction.atomic():
            self.refresh_from_db()

            if self.status != self.CONFIRMED:
                raise ValidationError(
                    "The customer has not confirmed this job "
                    "yet, or a problem is still open."
                )

            if self.is_reviewed:
                raise ValidationError(
                    "This job has already been reviewed."
                )

            purchases = MaterialPurchaseRequest.objects.none()

            if self.job.service_request_id:
                purchases = MaterialPurchaseRequest.objects.filter(
                    request_id=self.job.service_request_id,
                    handyman_id=self.job.handyman_id,
                    quotation__quotation_type=Quotation.SERVICE,
                    quotation__status=Quotation.ACCEPTED,
                    estimated_cost__gt=0,
                ).select_related('quotation')

            for purchase in purchases:
                if getattr(
                    purchase.quotation, 'final_material', None
                ) is not None:
                    continue

                blocker = final_waiting_for(purchase)

                if blocker:
                    raise ValidationError(blocker)

                final = send_final_if_ready(purchase)

                if final is None:
                    raise ValidationError(
                        "The final material quotation "
                        "could not be issued."
                    )

            self.reviewed_by = admin
            self.reviewed_at = timezone.now()
            self.review_note = (note or '').strip()

            self.save(update_fields=[
                'reviewed_by',
                'reviewed_at',
                'review_note',
            ])

        _tell(
            self.job.handyman,
            f'{self.job.reference} reviewed',
            'The administrator reviewed the job and its '
            'expenses. It is now eligible for payout, '
            'subject to the remaining payment checks.',
            reverse('payments:my_earnings'),
        )

    @classmethod
    def review_job(cls, admin, job, note=''):
        """Review a job, creating the record first for a job completed before records existed."""
        if getattr(admin, 'role', None) != 'admin':
            raise ValidationError("Only an administrator can review a job.")
        with transaction.atomic():
            completion = cls.objects.filter(job=job).first()
            if completion is None:
                completion = cls.objects.create(job=job, status=cls.CONFIRMED, auto_confirmed=True,
                                                responded_at=timezone.now(), deadline=timezone.now())
            completion.review(admin, note)
        return completion


def confirm_overdue(now=None):
    """The customer did not answer before the deadline: the job is confirmed for them. Returns those confirmed."""
    now = now or timezone.now()
    confirmed = []
    for completion in JobCompletion.objects.filter(status=JobCompletion.WAITING, deadline__lte=now).select_related('job'):
        with transaction.atomic():
            fresh = JobCompletion.objects.select_for_update().get(pk=completion.pk)
            if fresh.status != JobCompletion.WAITING:
                continue
            fresh.status, fresh.responded_at, fresh.auto_confirmed = JobCompletion.CONFIRMED, now, True
            fresh.save(update_fields=['status', 'responded_at', 'auto_confirmed'])
        _tell(fresh.job.customer, f'{fresh.job.reference} confirmed',
              f'You did not answer in time, so {fresh.job.reference} was confirmed as complete.',
              reverse('jobs:detail', args=[fresh.job_id]))
        fresh._after_confirmed(f'{fresh.job.reference} was confirmed because the customer did not answer in time.')
        confirmed.append(fresh)
    return confirmed


def completion_of(job):
    """The job's completion record, or None for a job completed before records existed."""
    return JobCompletion.objects.filter(job=job).first()


def confirmation_blocker(job):
    """Why the job cannot be paid out yet because of the customer's answer, or ''."""
    completion = completion_of(job)
    if completion is None or completion.is_confirmed:
        return ""
    if completion.status == JobCompletion.PROBLEM:
        return "The customer reported a problem. It must be settled first."
    return (f"The customer has until {timezone.localtime(completion.deadline):%d/%m/%Y} to confirm the job "
            "(it is confirmed for them if they do not answer).")


def review_blocker(job):
    """Why the job has not been reviewed by the administrator yet, or ''."""
    completion = completion_of(job)
    if completion is not None and completion.is_reviewed:
        return ""
    return "The administrator has not reviewed the job and its expenses yet."
