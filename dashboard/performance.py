"""Read-only handyman performance measures (Feature Specification v4, section 6.8).

Use the original operational records, including archived records. Do not infer
fault, missing timestamps, or a combined ranking score from incomplete data.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.db.models import Avg, Count, F, Min, OuterRef, Prefetch, Q, Subquery
from django.utils import timezone

from bookings.models import Appointment, AppointmentEvent, ServiceRequestAssignment
from complaints.models import Complaint
from jobs.models import Job, TimeLog
from reviews.models import Review


@dataclass(frozen=True)
class Rate:
    numerator: int
    denominator: int

    @property
    def percent(self):
        return round(100 * self.numerator / self.denominator, 1) if self.denominator else None

    @property
    def label(self):
        return f'{self.percent:g}%' if self.percent is not None else '—'

    @property
    def ratio(self):
        return f'{self.numerator} of {self.denominator}'


def duration_label(seconds):
    if seconds is None:
        return '—'
    minutes = round(seconds / 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours} h {minutes} min' if minutes else f'{hours} h'
    return f'{minutes} min' if minutes else 'Under 1 min'


@dataclass(frozen=True)
class Performance:
    period: str
    start_date: date
    end_date: date
    completed_week: int
    completed_month: int
    completed: int
    timed_jobs: int
    average_work_seconds: float | None
    single_visit: Rate
    punctuality: Rate
    responses: Rate
    acceptance: Rate
    response_samples: int
    average_response_seconds: float | None
    cancellations: Rate
    average_rating: float | None
    review_count: int
    upheld_complaints: int

    @property
    def cards(self):
        return (
            ('Jobs completed', str(self.completed), 'Marked completed in this period'),
            ('Average time on site', duration_label(self.average_work_seconds),
             f'{self.timed_jobs} completed jobs with complete visit records'),
            ('Average rating',
             f'{self.average_rating:.1f} / 5' if self.average_rating is not None else '—',
             f'{self.review_count} approved reviews submitted in this period'),
            ('Response rate', self.responses.label,
             f'{self.responses.ratio} offers answered (withdrawn offers excluded)'),
            ('Average response time', duration_label(self.average_response_seconds),
             f'{self.response_samples} offers with recorded response times'),
            ('Acceptance rate', self.acceptance.label,
             f'{self.acceptance.ratio} answered offers accepted'),
            ('On-time arrival', self.punctuality.label,
             f'{self.punctuality.ratio} measured jobs arrived by the booked slot end'),
            ('Completed in one visit', self.single_visit.label,
             f'{self.single_visit.ratio} completed jobs with full visit records'),
            ('Job cancellation rate', self.cancellations.label,
             f'{self.cancellations.ratio} booked jobs cancelled (reschedules excluded)'),
            ('Upheld complaints', str(self.upheld_complaints),
             'Resolved refund or rework cases against you'),
        )


def _midnight(day):
    return timezone.make_aware(datetime.combine(day, time.min), timezone.get_current_timezone())


def _superseded_by_reschedule(booked, now):
    """Identify cancelled bookings replaced by a reschedule, using appointment history.

    The scheduling service cancels the old Job and writes a RESCHEDULED event
    on the service appointment. A subsequent confirmation creates another Job.
    The first lifecycle event after the old job was created distinguishes a
    reschedule from an actual cancellation, even across reporting periods or
    while the new slot is awaiting confirmation. Do not associate a later
    appointment's event with an earlier job.
    """
    later_jobs = Job.objects.filter(
        service_request_id=OuterRef('service_request_id'),
        handyman_id=OuterRef('handyman_id'),
        created_at__gt=OuterRef('created_at'), created_at__lte=now,
    ).order_by('created_at', 'pk')
    events = AppointmentEvent.objects.filter(
        appointment__service_request_id=OuterRef('service_request_id'),
        appointment__handyman_id=OuterRef('handyman_id'),
        appointment__appointment_type=Appointment.TYPE_SERVICE,
        created_at__gte=OuterRef('created_at'), created_at__lte=now,
        event_type__in=(AppointmentEvent.RESCHEDULED, AppointmentEvent.CANCELLED,
                        AppointmentEvent.COMPLETED, AppointmentEvent.CREATED),
    ).order_by('created_at', 'pk')
    return set(booked.filter(
        status=Job.CANCELLED, service_request__isnull=False,
    ).annotate(
        first_booking_event=Subquery(events.values('event_type')[:1]),
        first_booking_event_at=Subquery(events.values('created_at')[:1]),
        next_job_at=Subquery(later_jobs.values('created_at')[:1]),
    ).filter(
        Q(next_job_at__isnull=True) | Q(first_booking_event_at__lt=F('next_job_at')),
        first_booking_event=AppointmentEvent.RESCHEDULED,
    ).values_list('pk', flat=True))


def performance_for(handyman, period='week', *, as_of=None):
    """Week starts on Monday; month on day one, in the site's local timezone.

    Completion metrics use the completion date; arrival/cancellation use the
    scheduled date; offer metrics use the date sent; reviews use submission
    date and approved status; upheld complaints use the resolution date.
    Pending offers count as not answered, but withdrawn offers are excluded:
    they can be withdrawn by the customer or administrator, not the handyman.
    """
    period = period if period in ('week', 'month') else 'week'
    now = as_of if as_of is not None else timezone.now()
    today = timezone.localtime(now).date()
    week = today - timedelta(days=today.weekday())
    month = today.replace(day=1)
    start_date = week if period == 'week' else month
    start = _midnight(start_date)
    week_start, month_start = _midnight(week), _midnight(month)

    jobs = Job.objects.filter(handyman=handyman)
    completed_jobs = jobs.filter(status=Job.COMPLETED, completed_at__lte=now)
    totals = completed_jobs.aggregate(
        week=Count('pk', filter=Q(completed_at__gte=week_start)),
        month=Count('pk', filter=Q(completed_at__gte=month_start)),
    )
    visits = TimeLog.objects.only('job_id', 'arrived_at', 'clocked_out_at').order_by('arrived_at', 'pk')
    completed = completed_jobs.filter(completed_at__gte=start).prefetch_related(
        Prefetch('time_logs', queryset=visits, to_attr='performance_visits')
    )
    work_seconds = []
    single_visit = 0
    complete_count = 0
    for job in completed:
        complete_count += 1
        logs = job.performance_visits
        # Missing, unfinished, overlapping or inconsistent visit records are
        # excluded rather than guessing how long the job took.
        if not logs or any(
            log.clocked_out_at is None or log.clocked_out_at < log.arrived_at
            or log.clocked_out_at > job.completed_at for log in logs
        ) or any(left.clocked_out_at > right.arrived_at for left, right in zip(logs, logs[1:])):
            continue
        work_seconds.append(sum((log.clocked_out_at - log.arrived_at).total_seconds() for log in logs))
        single_visit += len(logs) == 1

    # Booking services store the start of the morning/afternoon slot on the
    # job. The customer-facing slot ends are noon and 17:00 respectively.
    # Arrival at or before the slot end is on time, including earlier dates.
    # No recorded arrival is unmeasured, not late. Cancelled jobs do not enter
    # the punctuality sample. Rescheduled jobs are not real cancellations.
    booked = jobs.filter(scheduled_start__gte=start, scheduled_start__lte=now)
    rescheduled_ids = _superseded_by_reschedule(booked, now)
    booked_count = cancelled_count = measured_arrivals = punctual = 0
    for job in booked.exclude(pk__in=rescheduled_ids).annotate(
        first_arrival=Min('time_logs__arrived_at', filter=Q(time_logs__arrived_at__lte=now))
    ):
        booked_count += 1
        if job.status == Job.CANCELLED:
            cancelled_count += 1
            continue
        if job.first_arrival is None:
            continue
        planned = timezone.localtime(job.scheduled_start)
        arrived = timezone.localtime(job.first_arrival)
        slot_end = time(12) if planned.time() < time(12) else time(17)
        measured_arrivals += 1
        punctual += (arrived.date(), arrived.time()) <= (planned.date(), slot_end)

    offers = ServiceRequestAssignment.objects.filter(
        handyman=handyman, sent_at__gte=start, sent_at__lte=now,
    ).exclude(status=ServiceRequestAssignment.STATUS_WITHDRAWN)
    accepted = answered = offered = 0
    response_seconds = []
    for offer in offers.values('status', 'sent_at', 'responded_at'):
        offered += 1
        if offer['status'] not in (ServiceRequestAssignment.STATUS_ACCEPTED, ServiceRequestAssignment.STATUS_REJECTED):
            continue
        # An explicit accept/decline is enough to measure the response rate;
        # a valid timestamp is additionally required for response time.
        answered += 1
        accepted += offer['status'] == ServiceRequestAssignment.STATUS_ACCEPTED
        if offer['responded_at'] and offer['sent_at'] <= offer['responded_at'] <= now:
            response_seconds.append((offer['responded_at'] - offer['sent_at']).total_seconds())

    reviews = Review.objects.filter(
        job__handyman=handyman, status=Review.APPROVED,
        created_at__gte=start, created_at__lte=now,
    ).aggregate(average=Avg('rating'), count=Count('pk'))

    # Older free-text outcomes do not establish that a complaint was upheld.
    # Count only explicit, resolved refund/rework outcomes against the handyman.
    upheld = Complaint.objects.filter(
        against=handyman, job__handyman=handyman, status=Complaint.RESOLVED,
        outcome_type__in=(Complaint.REFUND, Complaint.REWORK),
        resolved_at__gte=start, resolved_at__lte=now,
    ).count()

    return Performance(
        period=period, start_date=start_date, end_date=today,
        completed_week=totals['week'], completed_month=totals['month'], completed=complete_count,
        timed_jobs=len(work_seconds),
        average_work_seconds=sum(work_seconds) / len(work_seconds) if work_seconds else None,
        single_visit=Rate(single_visit, len(work_seconds)),
        punctuality=Rate(punctual, measured_arrivals),
        responses=Rate(answered, offered), acceptance=Rate(accepted, answered),
        response_samples=len(response_seconds),
        average_response_seconds=sum(response_seconds) / len(response_seconds) if response_seconds else None,
        cancellations=Rate(cancelled_count, booked_count),
        average_rating=reviews['average'], review_count=reviews['count'], upheld_complaints=upheld,
    )
