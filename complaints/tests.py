from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from tempfile import TemporaryDirectory
from jobs.models import Job
from .models import Complaint, ComplaintLog, ComplaintMessage, ComplaintEvidence
from .signals import complaint_submitted

from datetime import timedelta

from django.utils import timezone


User = get_user_model()


class ComplaintTests(TestCase):
    def setUp(self):
        mk = User.objects.create_user
        self.admin = mk('admin1', password='x', role='admin', is_staff=True)
        self.customer = mk('cust1', password='x', role='customer')
        self.other_customer = mk('cust2', password='x', role='customer')
        self.handyman = mk('hand1', password='x', role='handyman')
        self.job = Job.objects.create(
            customer=self.customer, handyman=self.handyman, service_name='Plumbing',
            description='Leaking tap', address='12 Royal Road')
        self.other_job = Job.objects.create(
            customer=self.other_customer, handyman=self.handyman, service_name='Painting',
            description='Walls', address='x')

    def login(self, user):
        self.client.force_login(user)

    def url(self, name, *args):
        return reverse(f'complaints:{name}', args=args)

    def make(self, by=None, job=None):
        by = by or self.customer
        job = job or self.job
        c = Complaint.objects.create(
            submitted_by=by, job=job, subject='Late', description='Arrived late',
            against=job.handyman if by == job.customer else job.customer)
        ComplaintLog.objects.create(complaint=c, actor=by, to_status=Complaint.PENDING)
        return c

    def test_customer_files_complaint_against_handyman(self):
        received = []
        complaint_submitted.connect(lambda sender, complaint, **kw: received.append(complaint),
                                    weak=False, dispatch_uid='t_sub')
        self.login(self.customer)
        res = self.client.post(self.url('create'), self.payload())
        complaint_submitted.disconnect(dispatch_uid='t_sub')
        c = Complaint.objects.get()
        self.assertRedirects(res, self.url('detail', c.pk))
        self.assertEqual(c.submitted_by, self.customer)
        self.assertEqual(c.against, self.handyman)
        self.assertEqual(c.status, Complaint.PENDING)
        self.assertTrue(c.reference.startswith('CMP-'))
        self.assertEqual(c.log.count(), 1)
        self.assertEqual(len(received), 1)

    def test_handyman_files_complaint_against_customer(self):
        self.login(self.handyman)

        res = self.client.post(
            self.url('create'),
            self.payload(
                subject='No access',
                description='Nobody home',
                category='other',
                preferred_outcome='other'
            )
        )

        self.assert_report_redirect(res, self.job)
        self.assertFalse(Complaint.objects.exists())
        self.assertFalse(ComplaintLog.objects.exists())

    def test_cannot_file_on_someone_elses_job(self):
        self.login(self.customer)
        self.client.post(self.url('create'), self.payload(job=self.other_job))
        self.assertFalse(Complaint.objects.exists())

    def test_admin_cannot_use_customer_form(self):
        self.login(self.admin)
        self.assertEqual(self.client.get(self.url('create')).status_code, 403)

    def test_visibility(self):
        c = self.make()
        self.login(self.customer)
        self.assertEqual(self.client.get(self.url('detail', c.pk)).status_code, 200)
        self.login(self.handyman)  # named in the complaint
        self.assertEqual(self.client.get(self.url('detail', c.pk)).status_code, 200)
        self.login(self.other_customer)
        self.assertEqual(self.client.get(self.url('detail', c.pk)).status_code, 404)
        self.login(self.admin)
        self.assertEqual(self.client.get(self.url('detail', c.pk)).status_code, 200)

    def test_party_lists_show_only_their_complaints(self):
        self.make()
        self.login(self.other_customer)
        self.assertEqual(len(self.client.get(self.url('list')).context['complaints']), 0)
        self.login(self.admin)
        self.assertEqual(len(self.client.get(self.url('list')).context['complaints']), 1)

    def test_admin_enquiry_moves_to_in_progress_and_is_private_to_recipient(self):
        c = self.make()
        self.login(self.admin)
        self.client.post(self.url('enquiry', c.pk), {
            'recipient': str(self.handyman.pk), 'body': 'Why were you late?'})
        c.refresh_from_db()
        self.assertEqual(c.status, Complaint.IN_PROGRESS)
        self.assertEqual(c.log.count(), 2)
        self.login(self.handyman)
        self.assertEqual(len(self.client.get(self.url('detail', c.pk)).context['thread']), 1)
        self.login(self.customer)
        self.assertEqual(len(self.client.get(self.url('detail', c.pk)).context['thread']), 0)

    def test_enquiry_recipient_must_be_a_party(self):
        c = self.make()
        self.login(self.admin)
        self.client.post(self.url('enquiry', c.pk), {
            'recipient': str(self.other_customer.pk), 'body': 'Hi'})
        self.assertFalse(ComplaintMessage.objects.exists())

    def test_party_reply_visible_to_admin_not_to_other_party(self):
        c = self.make()
        self.login(self.handyman)
        self.client.post(self.url('reply', c.pk), {'body': 'Traffic on the motorway'})
        self.assertEqual(c.messages.filter(kind='response').count(), 1)
        self.login(self.customer)
        self.assertEqual(len(self.client.get(self.url('detail', c.pk)).context['thread']), 0)
        self.login(self.admin)
        self.assertEqual(len(self.client.get(self.url('detail', c.pk)).context['thread']), 1)

    def test_resolving_needs_outcome(self):
        c = self.make()
        self.login(self.admin)
        self.client.post(self.url('resolution', c.pk), {'status': 'resolved', 'outcome': ''})
        c.refresh_from_db()
        self.assertEqual(c.status, Complaint.PENDING)
        self.client.post(self.url('resolution', c.pk), {'status': 'resolved', 'outcome': 'Warning issued'})
        c.refresh_from_db()
        self.assertEqual(c.status, Complaint.RESOLVED)
        self.assertEqual(c.resolved_by, self.admin)
        self.assertIsNotNone(c.resolved_at)
        self.assertEqual(c.outcome, 'Warning issued')

    def test_resolved_complaint_is_locked(self):
        c = self.make()
        self.login(self.admin)
        self.client.post(self.url('resolution', c.pk), {'status': 'resolved', 'outcome': 'Done'})
        self.client.post(self.url('resolution', c.pk), {'status': 'in_progress', 'outcome': 'Changed'})
        c.refresh_from_db()
        self.assertEqual(c.status, Complaint.RESOLVED)
        self.assertEqual(c.outcome, 'Done')
        self.client.post(self.url('enquiry', c.pk), {'recipient': str(self.customer.pk), 'body': 'x'})
        self.assertFalse(ComplaintMessage.objects.exists())
        self.login(self.customer)
        self.client.post(self.url('reply', c.pk), {'body': 'late reply'})
        self.assertFalse(ComplaintMessage.objects.exists())

    def test_non_admin_cannot_resolve(self):
        c = self.make()
        self.login(self.customer)
        res = self.client.post(self.url('resolution', c.pk), {'status': 'resolved', 'outcome': 'x'})
        self.assertEqual(res.status_code, 403)

    def test_admin_list_filters(self):
        self.make()
        self.make(by=self.handyman)
        self.login(self.admin)
        res = self.client.get(self.url('list') + '?by=handyman')
        self.assertEqual(len(res.context['complaints']), 1)
        res = self.client.get(self.url('list') + '?status=resolved')
        self.assertEqual(len(res.context['complaints']), 0)
    
    def payload(self, job=None, **extra):
        data = {'job': (job or self.job).pk, 'subject': 'Late', 'description': 'Two hours late',
                'category': 'late', 'incident_date': (timezone.localdate() - timedelta(days=1)).isoformat(),
                'preferred_outcome': 'refund', 'confirm': 'on'}
        data.update(extra)
        return data

    def test_new_details_are_saved(self):
        self.login(self.customer)
        self.client.post(self.url('create'), self.payload())
        c = Complaint.objects.get()
        self.assertEqual(c.category, 'late')
        self.assertEqual(c.preferred_outcome, 'refund')
        self.assertEqual(c.incident_date, timezone.localdate() - timedelta(days=1))

    def test_customer_must_give_category_date_and_confirm(self):
        self.login(self.customer)
        for missing in ('category', 'incident_date', 'confirm'):
            data = self.payload()
            data.pop(missing)
            self.client.post(self.url('create'), data)
        self.assertFalse(Complaint.objects.exists())

    def test_incident_date_cannot_be_in_the_future(self):
        self.login(self.customer)
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.client.post(self.url('create'), self.payload(incident_date=tomorrow))
        self.assertFalse(Complaint.objects.exists())

    def test_internal_notes_are_admin_only(self):
        c = self.make()
        self.login(self.admin)
        res = self.client.post(self.url('internal_note', c.pk), {'internal_notes': 'Repeat offender'})
        self.assertEqual(res.status_code, 302)
        c.refresh_from_db()
        self.assertEqual(c.internal_notes, 'Repeat offender')
        for user in (self.customer, self.handyman):
            self.login(user)
            res = self.client.post(self.url('internal_note', c.pk), {'internal_notes': 'x'})
            self.assertEqual(res.status_code, 403)
            self.assertNotContains(self.client.get(self.url('detail', c.pk)), 'Repeat offender')
        c.refresh_from_db()
        self.assertEqual(c.internal_notes, 'Repeat offender')

    def assert_report_redirect(self, response, job=None):
        url = (
            reverse('helpdesk:new')
            + '?category=report_customer'
        )

        if job is not None:
            url += f'&job={job.pk}'

        self.assertRedirects(response, url)

    def portal_url(self, complaint=None):
        url = reverse('dashboard:report_customer')
        if complaint:
            url += f'?complaint={complaint.pk}'
        return url

    def test_handyman_portal_loads(self):
        self.login(self.handyman)

        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 200)

        self.assertTemplateUsed(
            res,
            'dashboard/handyman_report_customer.html'
        )

        self.assertContains(res, 'Complaint History')
        self.assertContains(res, 'No complaints yet.')
        self.assertContains(res, 'Customer reporting has moved')

        self.assertContains(
            res,
            reverse('helpdesk:new')
            + '?category=report_customer'
        )

        self.assertNotContains(res, 'id="c-form"')

    def test_handyman_portal_submission(self):
        self.login(self.handyman)

        res = self.client.post(
            self.url('create'),
            self.payload(
                source='handyman_portal',
                subject='Customer unavailable',
                category='other'
            )
        )

        self.assert_report_redirect(res, self.job)

        self.assertFalse(Complaint.objects.exists())
        self.assertFalse(ComplaintLog.objects.exists())

        page = self.client.get(res.url)

        self.assertEqual(page.status_code, 200)

        self.assertEqual(
            page.context['form'].initial['category'],
            'report_customer'
        )

        self.assertEqual(
            page.context['form'].initial['job'],
            self.job.pk
        )

    def test_handyman_portal_requires_mandatory_fields(self):
        from helpdesk.models import Ticket

        self.login(self.handyman)

        for missing in ('category', 'subject', 'job', 'body'):
            with self.subTest(field=missing):

                data = {
                    'category': 'report_customer',
                    'subject': 'Customer unavailable',
                    'job': self.job.pk,
                    'body': 'Customer was not present.'
                }

                data.pop(missing)

                res = self.client.post(
                    reverse('helpdesk:new'),
                    data
                )

                self.assertEqual(res.status_code, 200)

                self.assertIn(
                    missing,
                    res.context['form'].errors
                )

                self.assertFalse(Ticket.objects.exists())
                self.assertFalse(Complaint.objects.exists())

    def test_legacy_handyman_submission_cannot_create_future_incident(self):
        self.login(self.handyman)

        tomorrow = (
            timezone.localdate() + timedelta(days=1)
        ).isoformat()

        res = self.client.post(
            self.url('create'),
            self.payload(
                source='handyman_portal',
                incident_date=tomorrow
            )
        )

        self.assert_report_redirect(res, self.job)
        self.assertFalse(Complaint.objects.exists())

    def test_handyman_portal_rejects_unrelated_job(self):
        from helpdesk.models import Ticket

        another_handyman = User.objects.create_user(
            'hand2',
            password='x',
            role='handyman'
        )

        unrelated_job = Job.objects.create(
            customer=self.customer,
            handyman=another_handyman,
            service_name='Electrical work',
            description='Wiring',
            address='Test address'
        )

        self.login(self.handyman)

        res = self.client.post(
            self.url('create'),
            self.payload(
                job=unrelated_job,
                source='handyman_portal'
            )
        )

        self.assert_report_redirect(res)

        page = self.client.get(res.url)

        self.assertNotIn(
            unrelated_job,
            page.context['form'].fields['job'].queryset
        )

        res = self.client.post(
            reverse('helpdesk:new'),
            {
                'category': 'report_customer',
                'subject': 'Customer issue',
                'job': unrelated_job.pk,
                'body': 'Test unauthorised job.'
            }
        )

        self.assertEqual(res.status_code, 200)
        self.assertIn('job', res.context['form'].errors)

        self.assertFalse(Complaint.objects.exists())
        self.assertFalse(Ticket.objects.exists())

    def test_handyman_portal_rejects_unrelated_complaint(self):
        another_handyman = User.objects.create_user(
            'hand2', password='x', role='handyman'
        )

        c = self.make()

        self.login(another_handyman)

        res = self.client.get(self.portal_url(c))

        self.assertEqual(res.status_code, 404)

    def test_customer_cannot_access_handyman_portal(self):
        self.login(self.customer)

        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 403)

    def test_handyman_portal_private_conversation(self):
        c = self.make()

        ComplaintMessage.objects.create(
            complaint=c,
            author=self.admin,
            recipient=self.handyman,
            kind=ComplaintMessage.ENQUIRY,
            body='Private question for handyman'
        )

        ComplaintMessage.objects.create(
            complaint=c,
            author=self.admin,
            recipient=self.customer,
            kind=ComplaintMessage.ENQUIRY,
            body='Confidential customer question'
        )

        c.internal_notes = 'Confidential administrator note'
        c.save()

        self.login(self.handyman)

        res = self.client.get(self.portal_url(c))

        self.assertContains(
            res, 'Private question for handyman'
        )
        self.assertNotContains(
            res, 'Confidential customer question'
        )
        self.assertNotContains(
            res, 'Confidential administrator note'
        )

    def test_handyman_portal_reply_updates_timestamp(self):
        c = self.make()

        Complaint.objects.filter(pk=c.pk).update(
            updated_at=timezone.now() - timedelta(days=1)
        )

        c.refresh_from_db()
        previous_update = c.updated_at

        self.login(self.handyman)

        res = self.client.post(
            self.url('reply', c.pk),
            {
                'body': 'Additional information',
                'source': 'handyman_portal'
            }
        )

        self.assertRedirects(
            res, self.portal_url(c) + '#case-wrap'
        )

        c.refresh_from_db()

        self.assertGreater(c.updated_at, previous_update)
        self.assertTrue(
            c.messages.filter(
                author=self.handyman,
                body='Additional information'
            ).exists()
        )

    def test_handyman_portal_resolved_complaint(self):
        c = self.make()

        self.login(self.admin)

        self.client.post(
            self.url('resolution', c.pk),
            {
                'status': 'resolved',
                'outcome': 'Investigation completed'
            }
        )

        self.login(self.handyman)

        res = self.client.get(self.portal_url(c))

        self.assertContains(res, 'Investigation completed')
        self.assertNotContains(res, 'id="reply-form"')

        res = self.client.post(
            self.url('reply', c.pk),
            {
                'body': 'Attempted reply',
                'source': 'handyman_portal'
            }
        )

        self.assertRedirects(
            res, self.portal_url(c) + '#case-wrap'
        )
        self.assertFalse(c.messages.exists())

    def test_legacy_handyman_submission_cannot_upload_evidence(self):
        self.login(self.handyman)

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):

                evidence = SimpleUploadedFile(
                    'incident.pdf',
                    b'%PDF-1.4 test evidence',
                    content_type='application/pdf'
                )

                res = self.client.post(
                    self.url('create'),
                    self.payload(
                        source='handyman_portal',
                        evidence=evidence
                    )
                )

                self.assert_report_redirect(res, self.job)

                self.assertFalse(
                    Complaint.objects.exists()
                )

                self.assertFalse(
                    ComplaintEvidence.objects.exists()
                )

    def test_handyman_portal_rejects_invalid_file_type(self):
        c = self.make()
        self.login(self.handyman)

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):

                evidence = SimpleUploadedFile(
                    'invalid.exe',
                    b'invalid content',
                    content_type='application/octet-stream'
                )

                self.client.post(
                    self.url('reply', c.pk),
                    {
                        'body': 'Additional evidence',
                        'source': 'handyman_portal',
                        'evidence': evidence
                    }
                )

                self.assertFalse(
                    ComplaintEvidence.objects.filter(
                        complaint=c
                    ).exists()
                )

    def test_handyman_portal_rejects_oversized_evidence(self):
        c = self.make()
        self.login(self.handyman)

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):

                evidence = SimpleUploadedFile(
                    'large.pdf',
                    b'x' * (5 * 1024 * 1024 + 1),
                    content_type='application/pdf'
                )

                self.client.post(
                    self.url('reply', c.pk),
                    {
                        'body': 'Additional evidence',
                        'source': 'handyman_portal',
                        'evidence': evidence
                    }
                )

                self.assertFalse(
                    ComplaintEvidence.objects.filter(
                        complaint=c
                    ).exists()
                )

    def test_handyman_portal_evidence_privacy(self):
        c = self.make()

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                handyman_evidence = ComplaintEvidence.objects.create(
                    complaint=c,
                    uploaded_by=self.handyman,
                    file=SimpleUploadedFile(
                        'handyman.pdf',
                        b'%PDF-1.4 handyman evidence',
                        content_type='application/pdf'
                    )
                )

                customer_evidence = ComplaintEvidence.objects.create(
                    complaint=c,
                    uploaded_by=self.customer,
                    file=SimpleUploadedFile(
                        'customer.pdf',
                        b'%PDF-1.4 customer evidence',
                        content_type='application/pdf'
                    )
                )

                handyman_url = self.url(
                    'evidence_file', handyman_evidence.pk
                )
                customer_url = self.url(
                    'evidence_file', customer_evidence.pk
                )

                self.login(self.handyman)

                page = self.client.get(self.portal_url(c))

                self.assertContains(page, handyman_url)
                self.assertNotContains(page, customer_url)

                res = self.client.get(handyman_url)
                self.assertEqual(res.status_code, 200)
                res.close()

                self.assertIn(
                    self.client.get(customer_url).status_code,
                    (403, 404)
                )

                self.login(self.customer)

                self.assertIn(
                    self.client.get(handyman_url).status_code,
                    (403, 404)
                )

                res = self.client.get(customer_url)
                self.assertEqual(res.status_code, 200)
                res.close()

                self.login(self.admin)

                for url in (handyman_url, customer_url):
                    res = self.client.get(url)
                    self.assertEqual(res.status_code, 200)
                    res.close()

    def test_handyman_portal_reply_with_evidence(self):
        c = self.make()

        self.login(self.handyman)

        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                evidence = SimpleUploadedFile(
                    'additional.pdf',
                    b'%PDF-1.4 additional evidence',
                    content_type='application/pdf'
                )

                res = self.client.post(
                    self.url('reply', c.pk),
                    {
                        'body': 'Additional supporting evidence',
                        'source': 'handyman_portal',
                        'evidence': evidence
                    }
                )

                self.assertRedirects(
                    res, self.portal_url(c) + '#case-wrap'
                )

                self.assertTrue(
                    c.messages.filter(
                        author=self.handyman,
                        body='Additional supporting evidence'
                    ).exists()
                )

                attachment = ComplaintEvidence.objects.get(
                    complaint=c
                )

                self.assertEqual(
                    attachment.uploaded_by, self.handyman
                )

                self.assertTrue(
                    attachment.file.storage.exists(
                        attachment.file.name
                    )
                )

    def test_handyman_portal_labels_complaint_direction(self):
        outgoing = self.make(by=self.handyman)
        incoming = self.make()

        self.login(self.handyman)
        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 200)
        self.assertCountEqual(
            res.context['complaints'],
            [outgoing, incoming]
        )
        self.assertContains(res, 'Filed by you', count=2)
        self.assertContains(res, 'Filed against you', count=1)

    def test_handyman_portal_defaults_to_latest_own_complaint(self):
        older = self.make(by=self.handyman)
        latest = self.make(by=self.handyman)
        incoming = self.make()

        now = timezone.now()

        Complaint.objects.filter(pk=older.pk).update(
            created_at=now - timedelta(days=3)
        )
        Complaint.objects.filter(pk=latest.pk).update(
            created_at=now - timedelta(days=2)
        )
        Complaint.objects.filter(pk=incoming.pk).update(
            created_at=now - timedelta(days=1)
        )

        self.login(self.handyman)
        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.context['selected_complaint'], latest
        )
        self.assertCountEqual(
            res.context['complaints'],
            [older, latest, incoming]
        )

    def test_handyman_portal_does_not_default_to_incoming_complaint(self):
        incoming = self.make()

        self.login(self.handyman)
        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 200)
        self.assertIsNone(
            res.context['selected_complaint']
        )
        self.assertContains(res, incoming.reference)
        self.assertContains(res, 'Filed against you', count=1)
        self.assertNotContains(res, 'id="case-wrap"')
        self.assertNotContains(res, 'id="reply-form"')

    def test_handyman_portal_can_explicitly_select_incoming_complaint(self):
        incoming = self.make()

        self.login(self.handyman)
        res = self.client.get(self.portal_url(incoming))

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.context['selected_complaint'], incoming
        )
        self.assertContains(res, 'Filed against you', count=2)
        self.assertContains(res, 'id="case-direction"')
        self.assertContains(res, 'id="reply-form"')
        self.assertContains(
            res, self.url('reply', incoming.pk)
        )

    def test_handyman_portal_invalid_submission_defaults_to_own_complaint(self):
        outgoing = self.make(by=self.handyman)
        incoming = self.make()

        now = timezone.now()

        Complaint.objects.filter(pk=outgoing.pk).update(
            created_at=now - timedelta(days=2)
        )
        Complaint.objects.filter(pk=incoming.pk).update(
            created_at=now - timedelta(days=1)
        )

        self.login(self.handyman)

        res = self.client.post(
            self.url('create'),
            self.payload(
                source='handyman_portal',
                subject=''
            )
        )

        self.assert_report_redirect(res, self.job)

        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.context['selected_complaint'], outgoing
        )
        self.assertCountEqual(
            res.context['complaints'],
            [outgoing, incoming]
        )
        self.assertContains(res, 'Filed by you', count=2)
        self.assertContains(res, 'Filed against you', count=1)
        self.assertEqual(Complaint.objects.count(), 2)

    def test_handyman_portal_invalid_submission_does_not_select_incoming(self):
        incoming = self.make()

        self.login(self.handyman)

        res = self.client.post(
            self.url('create'),
            self.payload(
                source='handyman_portal',
                subject=''
            )
        )

        self.assert_report_redirect(res, self.job)

        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 200)
        self.assertIsNone(
            res.context['selected_complaint']
        )
        self.assertContains(res, incoming.reference)
        self.assertContains(res, 'Filed against you', count=1)
        self.assertNotContains(res, 'id="case-wrap"')
        self.assertNotContains(res, 'id="reply-form"')
        self.assertEqual(Complaint.objects.count(), 1)


    def test_handyman_portal_pagination_first_page(self):
        complaints = [
            self.make(by=self.handyman)
            for _ in range(12)
        ]

        self.login(self.handyman)
        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            list(res.context['complaints']),
            list(reversed(complaints))[:5]
        )
        self.assertEqual(
            res.context['complaint_pagination']['total'], 12
        )
        self.assertContains(res, 'Complaint history (12)')

    def test_handyman_portal_pagination_second_page(self):
        complaints = [
            self.make(by=self.handyman)
            for _ in range(12)
        ]

        self.login(self.handyman)
        res = self.client.get(
            self.portal_url(), {'page': 2}
        )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            list(res.context['complaints']),
            list(reversed(complaints))[5:10]
        )
        self.assertEqual(
            res.context['complaint_pagination']['page'].number,
            2
        )

    def test_handyman_portal_pagination_last_page(self):
        for _ in range(12):
            self.make()

        self.login(self.handyman)
        res = self.client.get(
            self.portal_url(), {'page': 3}
        )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.context['complaints']), 2)
        self.assertEqual(
            res.context['complaint_pagination']['start'], 11
        )
        self.assertEqual(
            res.context['complaint_pagination']['end'], 12
        )
        self.assertIsNone(
            res.context['selected_complaint']
        )

    def test_handyman_portal_pagination_direct_case(self):
        target = self.make()

        for _ in range(11):
            self.make(by=self.handyman)

        self.login(self.handyman)
        res = self.client.get(self.portal_url(target))

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.context['selected_complaint'], target
        )
        self.assertEqual(
            res.context['complaint_pagination']['page'].number,
            3
        )
        self.assertIn(target, res.context['complaints'])
        self.assertContains(res, 'id="reply-form"')

    def test_handyman_portal_pagination_default_own_case(self):
        outgoing = self.make(by=self.handyman)

        for _ in range(12):
            self.make()

        self.login(self.handyman)
        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.context['selected_complaint'], outgoing
        )
        self.assertEqual(len(res.context['complaints']), 5)
        self.assertNotIn(
            outgoing, res.context['complaints']
        )

    def test_handyman_portal_pagination_invalid_page(self):
        for _ in range(12):
            self.make()

        self.login(self.handyman)

        for value, expected in [('invalid', 1), ('999', 3)]:
            with self.subTest(page=value):
                res = self.client.get(
                    self.portal_url(), {'page': value}
                )

                self.assertEqual(res.status_code, 200)
                self.assertEqual(
                    res.context[
                        'complaint_pagination'
                    ]['page'].number,
                    expected
                )

    def test_handyman_portal_pagination_excludes_unrelated(self):
        another_handyman = User.objects.create_user(
            'pagination_other_handyman',
            password='x',
            role='handyman'
        )

        unrelated_job = Job.objects.create(
            customer=self.customer,
            handyman=another_handyman,
            service_name='Electrical work',
            description='Wiring',
            address='Test address'
        )

        unrelated = self.make(job=unrelated_job)

        for _ in range(7):
            self.make()

        self.login(self.handyman)
        res = self.client.get(self.portal_url())

        self.assertEqual(
            res.context['complaint_pagination']['total'], 7
        )
        self.assertNotIn(
            unrelated, res.context['complaints']
        )

        res = self.client.get(self.portal_url(unrelated))
        self.assertEqual(res.status_code, 404)

    def test_handyman_portal_pagination_invalid_submission(self):
        outgoing = self.make(by=self.handyman)

        for _ in range(11):
            self.make()

        self.login(self.handyman)

        res = self.client.post(
            self.url('create'),
            self.payload(
                source='handyman_portal',
                subject=''
            )
        )

        self.assert_report_redirect(res, self.job)

        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.context['complaint_pagination']['total'], 12
        )
        self.assertEqual(len(res.context['complaints']), 5)
        self.assertEqual(
            res.context['selected_complaint'], outgoing
        )
        self.assertEqual(Complaint.objects.count(), 12)
        pagination = res.context['complaint_pagination']

        self.assertEqual(
            pagination['next_url'],
            f"{self.portal_url()}?page=2#history"
        )
        self.assertContains(res, 'id="history"')

        next_page = self.client.get(
            pagination['next_url']
        )

        self.assertEqual(next_page.status_code, 200)

        self.assertEqual(
            next_page.context['complaint_pagination']['page'].number,
            2
        )

        self.assertEqual(
            len(next_page.context['complaints']), 5
        )

    def test_handyman_portal_pagination_links_drop_selection(self):
        target = self.make()

        for _ in range(11):
            self.make()

        self.login(self.handyman)
        res = self.client.get(self.portal_url(target))

        pagination = res.context['complaint_pagination']

        for link in pagination['links']:
            if not link.get('ellipsis'):
                self.assertNotIn('complaint=', link['url'])
                self.assertIn('page=', link['url'])

    def test_handyman_portal_pagination_single_page(self):
        for _ in range(3):
            self.make()

        self.login(self.handyman)
        res = self.client.get(self.portal_url())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.context['complaint_pagination']['total'], 3
        )
        self.assertNotContains(
            res, 'aria-label="Complaint history pagination"'
        )
