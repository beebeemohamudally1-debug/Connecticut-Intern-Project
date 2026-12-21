"""Section 6.8: real, period-scoped performance metrics without ranking changes."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from archive.models import ArchiveEntry
from bookings.models import Appointment, ServiceRequest, ServiceRequestAssignment as Offer
from bookings.services import (cancel_appointment, confirm_appointment, create_appointment_proposal,
                               propose_reschedule, respond_to_appointment)
from complaints.models import Complaint
from jobs.models import Job, TimeLog
from reviews.models import Review

from .performance import Rate, duration_label, performance_for


MU = ZoneInfo('Indian/Mauritius')


def dt(day, hour=12, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=MU)


class PerformanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.handyman = User.objects.create_user('worker', role='handyman')
        cls.other = User.objects.create_user('other_worker', role='handyman')
        cls.customer = User.objects.create_user('customer', role='customer')
        cls.admin = User.objects.create_user('admin', role='admin', is_staff=True)

    def job(self, *, handyman=None, status=Job.COMPLETED, completed=None, scheduled=None):
        return Job.objects.create(
            handyman=handyman or self.handyman, customer=self.customer, status=status,
            service_name='Plumbing', description='Fix tap', address='Test address',
            completed_at=completed, scheduled_start=scheduled,
        )

    def visit(self, job, start, finish):
        return TimeLog.objects.create(job=job, arrived_at=start, clocked_out_at=finish)

    def offer(self, status, sent, responded=None, handyman=None):
        request = ServiceRequest.objects.create(customer=self.customer)
        offer = Offer.objects.create(service_request=request, handyman=handyman or self.handyman,
                                     status=status, responded_at=responded)
        Offer.objects.filter(pk=offer.pk).update(sent_at=sent)
        return offer

    def review(self, job, rating, status, created):
        review = Review.objects.create(job=job, customer=self.customer, rating=rating,
                                       comment='Review', status=status)
        Review.objects.filter(pk=review.pk).update(created_at=created)
        return review

    def complaint(self, job, outcome, status=Complaint.RESOLVED, against=None, resolved=None):
        return Complaint.objects.create(
            submitted_by=self.customer, against=against or self.handyman, job=job,
            subject='Issue', description='Test', status=status, outcome_type=outcome,
            outcome='Decision', resolved_at=resolved or dt(21),
        )

    def measures(self, period='week', now=None):
        with timezone.override(MU):
            return performance_for(self.handyman, period, as_of=now or dt(23, 18))

    def test_empty_metrics_distinguish_unavailable_from_zero(self):
        result = self.measures()
        self.assertEqual(result.completed, 0)
        self.assertEqual(result.completed_week, 0)
        self.assertEqual(result.completed_month, 0)
        self.assertIsNone(result.average_work_seconds)
        self.assertIsNone(result.average_rating)
        self.assertIsNone(result.average_response_seconds)
        for metric in (result.single_visit, result.punctuality, result.responses,
                       result.acceptance, result.cancellations):
            self.assertEqual(metric, Rate(0, 0))
            self.assertEqual(metric.label, '—')
        self.assertEqual(result.upheld_complaints, 0)
        self.assertEqual(duration_label(None), '—')

    def test_week_and_month_counts_use_local_completion_dates(self):
        self.job(completed=dt(21, 0, 0))
        self.job(completed=dt(20, 23, 59))
        self.job(completed=dt(1, 0, 0))
        self.job(completed=dt(24))  # future, beyond as_of
        self.job(status=Job.CANCELLED, completed=dt(22))
        self.job(handyman=self.other, completed=dt(22))
        self.job(completed=None)
        week = self.measures()
        month = self.measures('month')
        self.assertEqual((week.completed, month.completed), (1, 3))
        self.assertEqual((week.completed_week, week.completed_month), (1, 3))
        self.assertEqual(week.start_date.isoformat(), '2026-12-21')
        self.assertEqual(month.start_date.isoformat(), '2026-12-01')

    def test_week_can_span_previous_month(self):
        now = datetime(2027, 1, 1, 18, tzinfo=MU)
        self.job(completed=dt(31))
        self.job(completed=now)
        result = self.measures(now=now)
        self.assertEqual((result.completed_week, result.completed_month), (2, 1))

    def test_average_work_time_and_visits_exclude_unmeasurable_jobs(self):
        single = self.job(completed=dt(21, 16))
        self.visit(single, dt(21, 8), dt(21, 10))
        multiple = self.job(completed=dt(22, 17))
        self.visit(multiple, dt(21, 13), dt(21, 14))
        self.visit(multiple, dt(22, 13), dt(22, 16))
        self.job(completed=dt(22))  # old job with no time logs
        unfinished = self.job(completed=dt(22, 15))
        self.visit(unfinished, dt(22, 13), None)
        overlap = self.job(completed=dt(22, 17))
        self.visit(overlap, dt(22, 9), dt(22, 11))
        self.visit(overlap, dt(22, 10), dt(22, 12))
        after_completion = self.job(completed=dt(22, 10))
        self.visit(after_completion, dt(22, 9), dt(22, 11))
        result = self.measures()
        self.assertEqual(result.completed, 6)
        self.assertEqual(result.timed_jobs, 2)
        self.assertEqual(result.average_work_seconds, 3 * 3600)
        self.assertEqual(result.single_visit, Rate(1, 2))
        self.assertEqual(result.single_visit.label, '50%')

    def test_arrival_uses_first_visit_and_local_booked_slot_end(self):
        day_early = self.job(status=Job.IN_PROGRESS, scheduled=dt(22, 8))
        self.visit(day_early, dt(21, 17), dt(21, 18))
        morning = self.job(status=Job.IN_PROGRESS, scheduled=dt(21, 8))
        self.visit(morning, dt(21, 12), dt(21, 13))
        self.visit(morning, dt(22, 14), None)
        afternoon = self.job(status=Job.IN_PROGRESS, scheduled=dt(21, 13))
        self.visit(afternoon, dt(21, 17, 1), None)
        next_day = self.job(status=Job.IN_PROGRESS, scheduled=dt(21, 8))
        self.visit(next_day, dt(22, 8), None)
        early = self.job(status=Job.IN_PROGRESS, scheduled=dt(22, 13))
        self.visit(early, dt(22, 12), None)
        self.job(status=Job.ASSIGNED, scheduled=dt(22, 8))  # not measured
        cancelled = self.job(status=Job.CANCELLED, scheduled=dt(22, 13))
        self.visit(cancelled, dt(22, 13), None)
        self.job(status=Job.ASSIGNED, scheduled=dt(24, 13))  # future
        foreign = self.job(handyman=self.other, scheduled=dt(22, 8))
        self.visit(foreign, dt(22, 9), dt(22, 10))
        result = self.measures()
        self.assertEqual(result.punctuality, Rate(3, 5))
        self.assertEqual(result.cancellations, Rate(1, 7))

    def _paid_request(self):
        from decimal import Decimal
        from payments.models import Payment, Quotation

        sr = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_ASSIGNED,
                                           service_address='Test address')
        Offer.objects.create(service_request=sr, handyman=self.handyman, status=Offer.STATUS_ACCEPTED)
        quote = Quotation.objects.create(request=sr, quotation_type=Quotation.LABOUR,
                                        work_description='Labour', total_amount=Decimal('100.00'),
                                        status=Quotation.ACCEPTED, created_by=self.admin)
        Payment.objects.create(quotation=quote, amount=quote.total_amount,
                               date_received=timezone.localdate(), method='bank_transfer',
                               recorded_by=self.admin)
        return sr

    def _book(self, sr, day):
        appointment = create_appointment_proposal(
            service_request=sr, handyman=self.handyman, appointment_type=Appointment.TYPE_SERVICE,
            day=day, slot=ServiceRequest.SLOT_MORNING, notes='', actor=self.admin,
        )
        respond_to_appointment(appointment, self.customer, True)
        return confirm_appointment(appointment, self.admin)

    def _reschedule(self, appointment, day, *, confirm=True):
        appointment = propose_reschedule(appointment, day=day, slot=ServiceRequest.SLOT_AFTERNOON,
                                         notes='New slot', actor=self.admin)
        if confirm:
            respond_to_appointment(appointment, self.customer, True)
            appointment = confirm_appointment(appointment, self.admin)
        return appointment

    def _next_month(self):
        # Exercise the real scheduling service (which refuses dates in the past)
        # while keeping all the test appointments within one calendar month.
        return (timezone.localdate().replace(day=1) + timedelta(days=32)).replace(day=1)

    def test_rescheduled_jobs_do_not_count_as_cancelled_even_after_multiple_moves(self):
        with timezone.override(MU):
            sr = self._paid_request()
            day = self._next_month()
            appointment = self._book(sr, day)
            first = Job.objects.get(service_request=sr)
            appointment = self._reschedule(appointment, day + timedelta(days=1))
            appointment = self._reschedule(appointment, day + timedelta(days=2))
            first.refresh_from_db()
            self.assertEqual(first.status, Job.CANCELLED)
            last = Job.objects.get(service_request=sr, status=Job.ASSIGNED)
            end = datetime.combine(day + timedelta(days=2), time(18), tzinfo=MU)
            Job.objects.filter(pk=last.pk).update(status=Job.COMPLETED, completed_at=end)
            self.assertEqual(Job.objects.filter(service_request=sr, status=Job.CANCELLED).count(), 2)
            result = self.measures('month', now=end)
            self.assertEqual(result.completed, 1)
            self.assertEqual(result.cancellations, Rate(0, 1))

    def test_pending_reschedule_does_not_count_old_booking(self):
        with timezone.override(MU):
            sr = self._paid_request()
            day = self._next_month()
            appointment = self._book(sr, day)
            self._reschedule(appointment, day + timedelta(days=1), confirm=False)
            result = self.measures('month', now=datetime.combine(day, time(18), tzinfo=MU))
            self.assertEqual(result.cancellations, Rate(0, 0))

    def test_genuine_cancellation_then_rebooking_and_reschedule_still_counts_cancellation(self):
        with timezone.override(MU):
            sr = self._paid_request()
            day = self._next_month()
            appointment = self._book(sr, day)
            cancel_appointment(appointment, self.admin, 'Customer cancelled')
            # Booking again is not proof that the earlier cancellation was a reschedule.
            new_appointment = self._book(sr, day + timedelta(days=1))
            self._reschedule(new_appointment, day + timedelta(days=2))
            result = self.measures('month', now=datetime.combine(day + timedelta(days=2), time(18), tzinfo=MU))
            self.assertEqual(result.cancellations, Rate(1, 2))

    def test_offer_metrics_and_timestamp_validation(self):
        self.offer(Offer.STATUS_ACCEPTED, dt(21, 9), dt(21, 10))
        self.offer(Offer.STATUS_REJECTED, dt(21, 9), dt(21, 12))
        self.offer(Offer.STATUS_SENT, dt(22, 9))
        self.offer(Offer.STATUS_WITHDRAWN, dt(22, 9))
        self.offer(Offer.STATUS_ACCEPTED, dt(22, 10), None)
        self.offer(Offer.STATUS_REJECTED, dt(22, 10), dt(22, 9))  # invalid duration
        self.offer(Offer.STATUS_ACCEPTED, dt(20, 9), dt(21, 9))  # outside sent cohort
        self.offer(Offer.STATUS_ACCEPTED, dt(22, 9), dt(22, 10), self.other)
        result = self.measures()
        self.assertEqual(result.responses, Rate(4, 5))
        self.assertEqual(result.acceptance, Rate(2, 4))
        self.assertEqual(result.response_samples, 2)
        self.assertEqual(result.average_response_seconds, 2 * 3600)

    def test_zero_percent_is_not_an_unmeasured_rate(self):
        self.offer(Offer.STATUS_SENT, dt(22))
        result = self.measures()
        self.assertEqual(result.responses.label, '0%')
        self.assertEqual(result.acceptance.label, '—')

    def test_approved_reviews_only_and_resolved_upheld_complaints_only(self):
        approved = self.job(completed=dt(20))
        self.review(approved, 5, Review.APPROVED, dt(21))
        self.review(self.job(completed=dt(20)), 3, Review.APPROVED, dt(22))
        self.review(self.job(completed=dt(20)), 1, Review.REJECTED, dt(21))
        self.review(self.job(completed=dt(20)), 1, Review.PENDING, dt(21))
        self.review(self.job(completed=dt(18)), 2, Review.APPROVED, dt(20))
        foreign = self.job(handyman=self.other, completed=dt(20))
        self.review(foreign, 1, Review.APPROVED, dt(21))
        self.complaint(approved, Complaint.REFUND)
        self.complaint(approved, Complaint.REWORK)
        self.complaint(approved, Complaint.REJECTED)
        self.complaint(approved, '', status=Complaint.RESOLVED)
        self.complaint(approved, Complaint.REWORK, status=Complaint.IN_PROGRESS)
        self.complaint(approved, Complaint.REFUND, resolved=dt(20))
        self.complaint(foreign, Complaint.REFUND, against=self.other)
        self.complaint(approved, Complaint.REFUND, against=self.customer)
        result = self.measures()
        self.assertEqual((result.review_count, result.average_rating), (2, 4))
        self.assertEqual(result.upheld_complaints, 2)

    def test_archived_jobs_and_complaints_still_count(self):
        job = self.job(completed=dt(21, 16))
        self.visit(job, dt(21, 8), dt(21, 10))
        complaint = self.complaint(job, Complaint.REFUND)
        for kind, obj in ((ArchiveEntry.JOBS, job), (ArchiveEntry.COMPLAINTS, complaint)):
            ArchiveEntry.objects.create(user=self.handyman, kind=kind, object_id=obj.pk,
                                        archived_at=dt(22))
        result = self.measures()
        self.assertEqual((result.completed, result.timed_jobs, result.upheld_complaints), (1, 1, 1))

    def test_invalid_period_falls_back_to_week(self):
        self.assertEqual(self.measures('arbitrary').period, 'week')

    def test_dashboard_filters_and_role_protection(self):
        self.client.force_login(self.handyman)
        now = timezone.now()
        self.job(completed=now - timedelta(minutes=1))
        self.job(handyman=self.other, completed=now - timedelta(minutes=1))
        url = reverse('dashboard:handyman_dashboard')
        self.client.get(url)  # allow subscription onboarding redirect
        response = self.client.get(url, {'period': 'month'})
        self.assertContains(response, 'My performance')
        self.assertContains(response, 'Job cancellation rate')
        self.assertContains(response, 'How these figures are calculated')
        self.assertEqual(response.context['performance'].period, 'month')
        self.assertEqual(response.context['performance'].completed_month, 1)
        self.assertEqual(response.context['stats']['done_month'], 1)
        self.assertEqual(self.client.get(url, {'period': 'invalid'}).context['performance'].period, 'week')
        for user in (self.customer, self.admin):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).status_code, 403)


class DashboardPaginationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from notifications.models import Notification
        from payments.models import MaterialPurchaseRequest

        User = get_user_model()
        cls.handyman = User.objects.create_user('paged_worker', role='handyman')
        cls.other = User.objects.create_user('other_paged_worker', role='handyman')
        cls.customer = User.objects.create_user('paged_customer', role='customer')
        now = timezone.now()
        for i in range(12):
            sr = ServiceRequest.objects.create(customer=cls.customer)
            Offer.objects.create(service_request=sr, handyman=cls.handyman,
                                 status=Offer.STATUS_SENT)
            booked = ServiceRequest.objects.create(customer=cls.customer)
            Offer.objects.create(service_request=booked, handyman=cls.handyman,
                                 status=Offer.STATUS_ACCEPTED, responded_at=now)
            Job.objects.create(service_request=booked, handyman=cls.handyman,
                               customer=cls.customer, status=Job.ASSIGNED,
                               service_name=f'Booked task {i}', scheduled_start=now + timedelta(days=i+1))
            MaterialPurchaseRequest.objects.create(request=booked, handyman=cls.handyman,
                                                   items=f'Material item {i}', estimated_cost=100)
            Notification.objects.create(recipient=cls.handyman, title=f'Update {i}', message='Test')
        Notification.objects.create(recipient=cls.other, title='Other worker private notification', message='Private')
        Job.objects.create(handyman=cls.other, customer=cls.customer, status=Job.ASSIGNED,
                           service_name='Private booked task', scheduled_start=now + timedelta(days=1))

    def setUp(self):
        self.client.force_login(self.handyman)
        self.url = reverse('dashboard:handyman_dashboard')
        self.client.get(self.url)  # subscription onboarding

    def test_all_four_lists_are_paginated_without_truncating(self):
        from notifications.models import Notification

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        names = ('todo', 'upcoming', 'materials', 'recent')
        totals = (12, 12, 12, Notification.objects.filter(recipient=self.handyman).count())
        for name, total in zip(names, totals):
            with self.subTest(name=name):
                self.assertEqual(len(response.context[name]), 5)
                pagination = response.context[f'{name}_pagination']
                self.assertEqual(pagination['total'], total)
                self.assertEqual((pagination['start'], pagination['end']), (1, 5))
                entries = []
                for number in range(1, pagination['page'].paginator.num_pages + 1):
                    page = self.client.get(self.url, {f'{name}_page': number})
                    rows = page.context[name]
                    if name == 'todo':
                        entries.extend(row[1] for row in rows)
                    elif name == 'upcoming':
                        entries.extend(row.job.pk for row in rows)
                    elif name == 'materials':
                        entries.extend(row[1].obj.pk for row in rows)
                    else:
                        entries.extend(row.pk for row in rows)
                    self.assertEqual(page.context[f'{name}_pagination']['page'].number, number)
                self.assertEqual(len(entries), total)
                self.assertEqual(len(set(entries)), total)
        self.assertEqual(response.context['stats']['new'], 12)
        self.assertEqual(response.context['stats']['active'], 12)
        self.assertNotContains(response, 'Other worker private notification')
        self.assertNotContains(response, 'Private booked task')
        for label in ('To do', 'Booked jobs', 'Materials', 'Notifications'):
            self.assertContains(response, f'aria-label="{label} pagination"')

    def test_page_links_keep_other_pages_and_performance_period(self):
        from urllib.parse import parse_qs, urlsplit

        params = {'period': 'month', 'todo_page': 2, 'upcoming_page': 2,
                  'materials_page': 2, 'recent_page': 2}
        response = self.client.get(self.url, params)
        anchors = {'todo': 'todo-h', 'upcoming': 'next-h', 'materials': 'mat-h', 'recent': 'note-h'}
        self.assertEqual(response.context['performance'].period, 'month')
        for name, anchor in anchors.items():
            with self.subTest(name=name):
                pager = response.context[f'{name}_pagination']
                self.assertEqual(pager['page'].number, 2)
                link = urlsplit(pager['previous_url'])
                expected = {key: [str(value)] for key, value in params.items()}
                expected[f'{name}_page'] = ['1']
                self.assertEqual(parse_qs(link.query), expected)
                self.assertEqual(link.fragment, anchor)
        week = urlsplit(response.context['period_links']['week'])
        self.assertEqual(parse_qs(week.query), {key: [str(value)] for key, value in {**params, 'period': 'week'}.items()})
        self.assertEqual(week.fragment, 'performance')
        self.assertContains(response, 'Showing 6–10')

    def test_invalid_page_values_and_last_page(self):
        response = self.client.get(self.url, {'todo_page': 'bad', 'upcoming_page': 999,
                                             'materials_page': 3, 'recent_page': 'bad'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['todo_pagination']['page'].number, 1)
        self.assertEqual(response.context['recent_pagination']['page'].number, 1)
        self.assertEqual(response.context['upcoming_pagination']['page'].number, 3)
        self.assertEqual(len(response.context['upcoming']), 2)
        self.assertEqual(len(response.context['materials']), 2)

    def test_todays_jobs_are_first_before_pagination(self):
        with timezone.override(MU):
            today = timezone.localdate()
            jobs = list(Job.objects.filter(handyman=self.handyman).order_by('pk')[:2])
            Job.objects.filter(pk=jobs[0].pk).update(
                scheduled_start=datetime.combine(today, time(13), tzinfo=MU))
            Job.objects.filter(pk=jobs[1].pk).update(
                scheduled_start=datetime.combine(today - timedelta(days=1), time(8), tzinfo=MU))
            for _ in range(6):
                sr = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_ASSIGNED)
                Offer.objects.create(service_request=sr, handyman=self.handyman, status=Offer.STATUS_ACCEPTED)
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, 200)
            todo = response.context['todo']
            self.assertEqual(len(todo), 5)
            self.assertEqual([row[0] for row in todo[:2]], ['Start the job today', 'Start the job today'])
            self.assertIn(jobs[0].reference, todo[0][1])
            self.assertIn(jobs[1].reference, todo[1][1])
            self.assertEqual(todo[2][0], 'New request to answer')
            page = self.client.get(self.url, {'todo_page': 2})
            self.assertNotIn('Start the job today', [row[0] for row in page.context['todo']])
            all_rows = response.context['todo_pagination']['page'].paginator.object_list
            self.assertEqual(sum(row[0] == 'Send your quotation' for row in all_rows), 6)

    def test_empty_dashboard_has_no_page_navigation(self):
        self.client.force_login(self.other)
        self.client.get(self.url)
        response = self.client.get(self.url, {'todo_page': 99, 'materials_page': 99})
        self.assertEqual(response.status_code, 200)
        for name in ('todo', 'materials'):
            self.assertEqual(response.context[name], [])
            self.assertEqual(response.context[f'{name}_pagination']['total'], 0)
        self.assertNotContains(response, 'aria-label="To do pagination"')
        self.assertNotContains(response, 'aria-label="Materials pagination"')
