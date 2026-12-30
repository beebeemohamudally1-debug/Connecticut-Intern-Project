# Admin pages (frontend)

This file lists the admin pages built so far. Manage Skills is connected to the skill catalogue and the existing handyman skill-request approval flow.

No pages use sample data any more. **Service Quotations**, **Material Quotations**, **Private Feedback**, **Reports**, **Complaints**, **Work Progress**, **Manage Users** (with Registration Verification), **Appointments**, **Request History** and **Admin Profile** (see their sections below) are connected to their respective apps; appointment/request actions are persisted by the bookings backend.

## Try it
```
python manage.py runserver
```
Open any URL below, for example http://127.0.0.1:8000/admin-portal/users/

## Demo data (for the pages connected to the backend)
Service Quotations, Material Quotations, Private Feedback, Reports, Complaints, Work Progress, Manage Users and Appointments show real data from the database, so they are empty until there is some. To fill your **local** database with demo data:
```
python manage.py seed_demo
```
It creates:
- demo users: one admin (`demo_admin`), customers and handymen, all with the password `demo12345`
- requests the handymen accepted that are still waiting for their quotation
- Service Quotations (labour, material lines and the processing fee) in every status: sent, changes asked, revised to version 2, approved, paid, declined and cancelled, with receipt images waiting for review and approved
- customer reviews (to assess, approved, rejected)
- complaints in every status (pending, in progress with private messages and a file, resolved with an outcome)
- jobs in every status, created on different days in the last two months and linked to the demo requests (so the report shows quotation amounts and payment states)
- arrival times, daily reports and photos for the open and completed jobs, with one delayed job and one flagged job
- inspection and service appointments in every status (pending, confirmed, completed, cancelled), with one pending appointment that clashes with a confirmed one
- service requests in every stage: awaiting review with a chosen handyman, forwarded (no answer), accepted/rejected by the handyman, and cancelled
- phone numbers, two suspended accounts, and approved / pending / rejected skill and service changes for the handymen
- once the services app is there: 15 skills (3 inactive), handyman profiles with skills and areas, and skill requests to add, change and remove (`--reset` also deletes the demo skills, including the names used by the older version)

At the end it prints the links to open. To delete the demo data and create it again:
```
python manage.py seed_demo --reset
```
Notes:
- Log in on the login page (`/login`) as `demo_admin@example.com` with the password `demo12345` (or give your own account `role = 'admin'` and staff status) to open the pages.
- The ids change after `--reset`, so use the printed links or open the pages from the lists.
- Only for local testing. Every demo user starts with `demo_`, and nothing else in the database is changed. The command is in `payments/management/commands/seed_demo.py`.

## Archive

Finished records leave the normal lists and move to the **Archive** page of each portal (`/archive/`). Nothing is deleted, and Reports still count them. Each portal has its own archive: archiving in one never changes the other two. The administrators share one.

- **Automatic:** every 30 days the website archives the records that finished more than 30 days ago. Nothing has to be scheduled: the first signed-in visit after the 30 days starts it. The very first visit after installing it does the first run. At most 500 records are archived in one visit, the next visits do the rest.
- **By hand:** the Archive button on every finished record, in the lists and on its own page: requests, jobs, appointments, quotations, paid invoices, complaints and tickets. Unarchive puts it back, and the automatic archive then leaves it alone.
- A completed job or request can only be archived after the customer confirmed the job (or the website confirmed it when the time was over), and after a reported problem is settled.
- A record that becomes open again goes back to the lists. Most changes do this at once. The others are found by a check that runs once an hour, when somebody opens a page.
- When a request is archived, its jobs, appointments, quotations and paid invoices go with it. They can also be archived on their own. Unarchiving the request brings back what went with it, not what was archived by hand before.
- A quotation can be archived when it is declined or cancelled, or when its request is finished. An accepted one stays while the job is going on. Its materials leave the materials lists with it, unless a receipt still has to be checked or replaced.
- A record with something still open is refused, with the reason. If something opens again later (a complaint, a refund, an invoice), the record goes back to the lists of the people it concerns.
- Settings in `config/settings.py`: `ARCHIVE_AFTER_DAYS` (how old), `ARCHIVE_EVERY_DAYS` (how often), `ARCHIVE_AUTOMATIC` (on or off), `ARCHIVE_BATCH` (how many in one visit).

To run it now, for testing:

```
python manage.py archive_records --dry-run    # only shows what would happen
python manage.py archive_records
```

## Pages
All URLs are in `accounts/admin_urls.py` (namespace `accounts_admin`, under `/admin-portal/`).

| URL | Name | Template | Data |
|---|---|---|---|
| `users/add-admin/` | `add_admin` | `accounts/admin_add_admin.html` | form for a new administrator account |
| `users/handyman/<id>/verify/` | `handyman_verify` | `accounts/admin_handyman_verify.html` | the handyman's real application and uploaded documents |
| `users/handyman/<id>/documents/` | `handyman_documents` | `accounts/admin_handyman_verify.html` | the same page, opened from an approved handyman |
| `notifications/` | `notifications` | `notifications/admin_notifications.html` | real notifications for the logged-in admin |
| `search/?q=` | `search` | `accounts/admin_search.html` | real users, jobs and service requests (navbar search) |

The **Admin Dashboard** (`dashboard/admin_dashboard.html`) is already connected to real data in `dashboard/services.py`.

## What each page needs
The full list of names is in the comment at the top of each template. The connected pages have more detail in their own sections below. Summary:

**Pages connected to the backend**

- **Registration Verification** – `applicant`: id, name, email, submitted, status (`Pending`, `Approved` or `Rejected`), decided, notes, documents (title, file, action), required (label, ok), blocked. Approve and Reject show only for `Pending` and post to `handyman_decide`.

- **Notifications** – `notifications` (list of `Notification`: id, title, message, notification_type, is_read, created_at, newest first) and `unread_count`. Mark as read already posts to `notifications:mark_as_read` and `notifications:mark_all_as_read`. A notification with a `url` has its title as a link, so the admin can open the page it is about (it is marked as read on the way).
- **Logout** (profile menu in `base_admin.html`) posts to `accounts:logout`, which logs the admin out and opens the login page.
- **Manage Users** – `page.stats` (total, customers, handymen, pending) and `page.users` (name, initials, role, email, status, url). `url` is the user's Customer Details or Handyman Profile page.
- **Customer Details** – `customer`: name, initials, id, registered, email, phone, address, status (`Active` or `Suspended`), counts (submitted, completed, pending, cancelled), requests (id, title, status, state, url).
- **Handyman Profile** – `handyman`: name, initials, id, email, phone, areas, availability, status, verified, registered, completed, assigned, skills, services, reports_url.
- **Admin Profile** – `admin`: name, initials, email, role, status, from the logged-in user. **Save changes** saves the full name and email.
- **Quotations tab** – `quotations` (`Quotation` list: the handymen's Service Quotations, latest version of each, and the older labour quotations).
- **Earlier estimates tab** – `estimates` (`LabourEstimate` list, only estimates from the earlier process). The Review pop-up posts to the payments approve and revision views.
- **Create Service Quotation** – `form`, `service_request`, `estimate`.
- **Revise Service Quotation** – `form`, `quotation`.
- **Service Quotation Details (Service Quotation, view only)** – `quotation`, `lines`, `versions`, `latest`, `purchase`, `receipts` (`quotation_admin_service.html`).
- **Service Quotation Details (older labour or material quotation)** – `quotation`, `other` (the material quotation of the same request) and `request_payment` (payment state of the whole request).
- **Material Quotations overview** – `purchase_requests` (each with `request`, `handyman`, `quotation`, and from the view `receipt_list`, `receipts_waiting`, `approved_total`, `difference`, `ready_to_schedule`).
- **Private Feedback list** – `reviews`, `selected_status`, and `pending_count`, `approved_count`, `rejected_count`.
- **Feedback Details** – `review`. Approve and Reject post to `reviews:approve_review` and `reviews:reject_review`.
- **Job Summary Report** – `jobs` (each with `quotation_amount` and `payment_state`), the counts `total_jobs`, `assigned_jobs`, `in_progress_jobs`, `completed_jobs`, `cancelled_jobs`, and the filters `start_date`, `end_date`, `selected_status`, `status_choices`, `errors`.
- **Complaint Queue** – `page.stats` (total, pending, in_progress, resolved) and `page.complaints` (reference, subject, filed_by, role, job, created_at, status, url).
- **Case Overview / Resolve Case** – `page`: the complaint (reference, subject, description, job, filed_by, against, status), evidence, message counts, activity, the outcome once resolved, and the page links. Resolve also gets `page.checks` (customer_replied, handyman_replied, has_evidence).
- **Private chat** – the same `page`, plus who, person (name, initials, email), recipient_id, messages (author, from_admin, at, body) and next_url.
- **Work Progress Overview** – `page.services` and `page.jobs` (reference, service, customer, handyman, percent, due, status, status_label, url).
- **Job Progress Details** – `job`: reference, title, handyman, customer, started, due, service, request_ref, scheduled, status, percent, overdue, latest_note, last_report, is_flagged, flag_reason, timeline, reports_url, evidence_url.
- **Daily Work Reports** – `page`: reference, service, customer, job_url, handymen, reports (report_date, updated_at, handyman, details, percent, photos, url).
- **Work Evidence** – `page`: reference, title, back_url, back_label, report_date, updated_at, handyman, status, photos (caption, filename, url), notes, notes_title, is_flagged, flag_reason, flag_url, next_url.

- **Request History list** – `page.rows` (ref, customer, service, handyman, stage, stage_label, stage_short, tone, waiting, created, url), `page.stats` (all, admin, hold, closed), `page.services`, `page.handymen` and `page.stages`.
- **Service Request Details** – `page`: the request fields, the chosen `handyman`, `response` (label, tone, details, answered on), `quotation_step` (accepted only) and the appointment / job links.
- **Appointments list** – `page.appointments` (ref, type, customer, handyman, date, slot, status, url) and the type counts.
- **Appointment Calendar** – `page.view` (`month`, `week` or `day`), the days with their `events`, and the previous / next links.
- **Appointment Details** – `page`: the appointment, customer, handyman, `checks` (payment rows and `ready`), `conflict` and `history`.
- **Schedule / Reschedule** – `page`: the request picker, `checks`, `handymen`, `busy` (confirmed slots per handyman, for the live availability check).

Job `status` is `assigned`, `in_progress`, `completed` or `delayed` (`delayed` comes from `job.is_delayed`).

## Service Quotations (connected to the backend)
Built on the existing `payments` pages, so they use the real views, forms and models. Needs an account with `role = 'admin'`.

**How it works now (automated quotations):** the handyman prices the job in **one Service Quotation** (labour, material lines at cost, and the processing fee added to labour only) and it goes **straight to the customer**. The customer approves, declines or asks for changes; changes go to the handyman, who sends a **new version** (the old one is kept as "Replaced"). Notifications are sent automatically. The administrator's pages are **view only** for these quotations: there is nothing to prepare, send or notify, and the admin can still cancel one. The exception is the **quotation checks**: a quotation outside its service's usual price range (set on **Services → Edit**), with a description under 5 words, or one that does not match the service is **held** before the customer sees it. It shows as **Held** on Service Quotations and on the dashboard; on its details page the admin clicks **Approve and Send** or **Return to Handyman** (with a reason). If the materials cost more than quoted, the handyman sends the new prices **before buying** and the customer approves or declines (declining cancels the request); the admin only sees it, on the quotation details and Payment Status. The rules are in `payments/quotations.py`; the full write-up is in `QUOTATION_REWORK_REPORT.md`.

| Page | URL | Template |
|---|---|---|
| Quotations tab (default) | `/payments/quotations/` | `payments/quotation_list.html` |
| Earlier estimates tab (Review pop-up, earlier process only) | `/payments/estimates/` | `payments/estimate_list.html` |
| Service Quotation Details (lines, fee, versions; view only) | `/payments/quotations/<id>/` | `payments/quotation_admin_service.html` (new) |
| Older quotation details (earlier process) | `/payments/quotations/<id>/` | `payments/quotation_admin_detail.html` |
| Create / Revise (earlier process only) | `/payments/quotations/new/<request_id>/?estimate=<id>`, `/payments/quotations/<id>/edit/` | `payments/quotation_form.html`, `payments/quotation_edit.html` |

CSS and JS are in `static/payments/`. The sidebar link **Service Quotations** points to `payments:quotation_list`.

**Earlier process:** requests that started with an estimate reviewed by the administrator (and the demo data made that way) still finish that way: Review, Prepare Quotation, Revise, Send and Notify Handyman work only for those. They are refused for a request that has a Service Quotation.

**Changes in `payments/views.py`:**
- `quotation_edit` renders `quotation_edit.html` instead of the shared `form_page.html` (still used by the handyman forms), and **Send to Customer** on Revise saves and sends in one step.
- `quotation_detail_admin` also sends `other` (the material quotation of the same request, or the labour one for a material quotation) and `request_payment` (`request_payment_state`), because payment comes after **both** quotations are accepted. Record payment shows only then, and **Schedule Appointment** only when the whole request is paid.

**Demo data:** see "Demo data" at the top (`python manage.py seed_demo`).

**Still needed from the backend** (items 1, 3 and 7 are done for Service Quotations: the handyman revises, lines, fee, note and sent date are stored, and sending and answers notify automatically; they remain for the earlier process only)
1. **Back to the handyman after a customer revision (FR-A-9 part A):** when the customer asks for changes, the admin should send them to the handyman, who updates the estimate; then the admin revises and re-issues the quotation. Now `LabourEstimate.request_revision` only works on a **submitted** estimate, so an approved one cannot be reopened. Details and the customer-response pop-up show a greyed-out **Ask Handyman to Update** button for this (marked `BACKEND`). Until then, **Revise is locked** for a quotation with a revision request, so the handyman step cannot be skipped: the Revise buttons, Save Draft and Send to Customer are greyed out, and `quotation_edit` refuses the POST (test `test_customer_revision_waits_for_the_handyman`). Unlock them once the handyman's updated estimate exists. This applies to material quotations too.
2. **A single-estimate page** (`estimates/<id>/`) for a full Review Labour Estimate page; for now the review is a pop-up on the list.
3. **Not stored yet:** line items (quantity, unit cost), the admin margin, estimate documents, a "response required by" date for revision requests, a note to customer, a decline reason and a "closed" status.
4. **Activity log** (including when a quotation was sent). The activity steps are built from the dates that exist, so "sent" has no date.
5. **Response prompts:** whether the admin has seen a customer's answer is kept in the browser (`localStorage`). Storing it would make it work per admin on any computer.
6. **Type filter** in `quotation_list`, so material quotations get their own list.
7. **Notifications:** sending a quotation does not notify the customer, and the admin is not notified when a handyman submits or resubmits an estimate, or when a customer accepts, declines or asks for changes (admins are only notified of new requests and complaints). Also, `notify_admins` should include `role = 'admin'` users who are not staff.

## Material Quotations (connected to the backend)
Built on the existing `payments` pages (same layout and pieces as Service Quotations). Needs an account with `role = 'admin'`.

**Flow (FR-A-9 part B)**
1. The handyman sends a material purchase request (materials and estimated cost).
2. The administrator approves it and sends the **material quotation** to the customer (no margin), or rejects it.
3. The customer approves it, rejects it or asks for changes.
4. The handyman buys the materials and uploads the receipts.
5. The administrator reviews the receipts.
6. The service quotation and the material quotation are paid (Record payment on each quotation's page, part C).
7. Once both are paid, **Schedule Appointment** opens the service schedule page.

There are only two quotations per request: the service (labour) quotation and the material quotation. All steps work now.

**Service Quotations:** materials are now lines on the handyman's single Service Quotation, so there is no separate material request to review. A purchase record is kept in step with those lines so receipts still work; the overview and the Quotations tab show only the **materials part** of the Service Quotation (`material_total`), and Payment Status checks the receipts against it. Once the handyman clicks **All receipts uploaded** and every receipt is reviewed, the system sends the **Final Material Quotation** (the actual cost, one line per approved receipt) to the customer by itself, even when the cost is the same. There is no button for it; Issue Invoice opens only after it is sent, and the invoice bills labour + fee + the actual material cost.

| Page | URL | Template |
|---|---|---|
| Purchase requests tab (Review and Receipts pop-ups) | `/payments/materials/` | `payments/admin_materials.html` |
| Quotations tab (the material quotations sent to customers) | `/payments/materials/quotations/` | `payments/material_quotation_list.html` (new) |
| Material Quotation Details | `/payments/quotations/<id>/` | `payments/quotation_admin_detail.html` (shared) |
| Revise Material Quotation | `/payments/quotations/<id>/edit/` | `payments/quotation_edit.html` (shared) |

- What the overview uses: `purchase_requests` (each with `request`, `handyman`, `quotation`, and from the view `receipt_list`, `receipts_waiting`, `approved_total`, `difference`).
- Stages: **Admin review** (submitted), **Sent back to handyman** (revision requested), **With customer** or **Changes requested** (quotation sent), **Receipts uploaded** (approved, receipts waiting), **Approved** or **Paid**, **Declined**, **Rejected**.
- **Review** pop-up: the materials and the estimated cost. **Approve and send to customer** posts `forward` with the handyman's estimated cost to `payments:material_request_action`; **Reject** and **Ask to Revise** (`revision`) need a reason. A request sent back comes back to **Admin review** once the handyman revises it.
- **Receipts** pop-up (view only): each `MaterialReceipt` with its image, amount and status, then the approved receipts, the material quotation and the difference. Receipts are approved or rejected in the payments section, not here. Then **Schedule Appointment** once both quotations are paid (payments themselves are the payments team's section).
- Details and revise pages: for a material quotation they say "Material Quotation", go back to Material Quotations and light up that sidebar item. Record payment works like the service quotation (once both quotations are accepted). When the customer approves, the prompt says the handyman can buy the materials, with **Review Receipts** (opens that request's receipts pop-up).
- The customer can ask for changes on the material quotation (`request_revision`). Like service quotations, the changes should go to the handyman first (greyed-out **Ask Handyman to Update**), then the administrator revises the quotation and sends it again.

**Changes outside the templates**
- `payments/views.py` and `payments/urls.py`: new read-only view `material_quotation_list` (`payments:material_quotation_list`) for the Quotations tab, like the Service Quotations tabs.
- `payments/views.py`: `admin_materials` also loads the receipts and works out `receipt_list`, `receipts_waiting`, `approved_total`, `difference` and `ready_to_schedule` (both quotations accepted and paid) for each purchase request. Nothing else changed.
- `config/urls.py`: public uploads (`/media/`: the logo and the service pictures) are served while `DEBUG` is on. Private uploads (`PRIVATE_MEDIA_FOLDERS`: receipts, proofs of payment, evidence, documents) never are: link to their view, never to `file.url`. On a live server the web server must keep these folders closed too.
- `templates/base_admin.html`: the sidebar **Material Quotations** link opens the overview.

**Still needed from the backend (payments)**
1. **Line items:** a purchase request has one text list and one estimated cost, so there is no quantity or unit cost per item.
2. **Attached documents** on a purchase request, and a **message to the customer** when the quotation is sent.
3. **Send a material quotation back to the handyman** when the customer asks for changes. The admin can already send a request back before it goes to the customer (**Ask to Revise**), but not after the customer asks for changes, so **Ask Handyman to Update** on the quotation page stays disabled.
4. **Handyman notices:** the handyman is only told that the customer approved the material quotation (and can buy the materials) when the administrator clicks **Notify Handyman** on the quotation page (`payments/alerts.py`); nothing is sent automatically.
5. Receipts are now reviewed on **Payment Status** (the Receipts pop-up has a **View Payment Status** button).

## Private Feedback (connected to the backend)
Built on the existing `reviews` app: real views, URLs and the `Review` model. Needs an account with `role = 'admin'` **and staff status** (the reviews views check both).

| Page | URL | Template |
|---|---|---|
| Private Feedback list | `/reviews/admin/` | `reviews/admin_reviews.html` |
| Feedback Details (Approve / Reject) | `/reviews/admin/<id>/` | `reviews/review_detail.html` |

- The 4 review templates were moved from `reviews/templates/reviews/` to the main `templates/reviews/` (same names, so the views did not change). Only the two admin templates were restyled; `submit_review.html` and `my_reviews.html` (customer) are unchanged.
- CSS and JS: `static/reviews/css/admin_reviews.css`, `static/reviews/js/admin_reviews.js`.
- The sidebar link **Reviews** points to `reviews:admin_reviews`.
- List: number cards and status tabs use the view's `?status=` filter; search, the date filter and pages (5 rows) work in the browser on the rows sent.
- Details: Approve and Reject (pending only) ask for confirmation and post to `reviews:approve_review` / `reviews:reject_review`. After that the outcome, who assessed it and when are shown.

**Still needed from the backend**
1. No success message after Approve or Reject (the views do not add a Django message).
2. No admin note or reason with the assessment.

## Reports (connected to the backend)
Built on the existing `reports` app. Needs an account with `role = 'admin'` **and staff status**.

| Page | URL | Template |
|---|---|---|
| Job Summary Report | `/reports/job-summary/` | `reports/job_summary.html` |

- The template was moved from `reports/templates/reports/` to the main `templates/reports/` (same name, so the view did not change).
- CSS and JS: `static/reports/css/job_summary.css`, `static/reports/js/job_summary.js`.
- The sidebar link **Reports** points to `reports:job_summary`.
- Filters (a GET form): **Created from**, **Created to** and **Job status**. **Generate Report** reloads the page with the filters; **Clear** removes them. Wrong dates show the view's errors and no report.
- The 5 cards are the view's counts (total, assigned, in progress, completed, cancelled). The table shows job, customer, handyman, service, quotation amount, payment status, job status, created and completed dates, 5 rows per page.
- **Preview** shows the report as it will print (every row, no navigation); **Print** (or Ctrl+P) prints it on A4 landscape.

**Change in `reports/views.py`:** for FR-A-12.3, `job_summary_report` also adds to each job `quotation_amount` (total of the accepted labour and material quotations of its service request) and `payment_state` (`paid`, `partial`, `unpaid` or `none`). Nothing else in the view changed.

- The date filter uses the date the job was **created** (`created_at`), as agreed for FR-A-12.4.
- A job without a linked service request shows "No quotation".

## Complaints (connected to the backend)
The admin pages stay in the admin portal (the complaints app's own `complaint_list.html` and `complaint_detail.html` are shared with customers and handymen, so they were not changed). Their views in `accounts/admin_views.py` now read the real `Complaint`, `ComplaintMessage`, `ComplaintEvidence` and `ComplaintLog` data, and only admins can open them.

| Page | URL | Template |
|---|---|---|
| Complaint Queue | `/admin-portal/complaints/` | `complaints/admin_complaint_queue.html` |
| Case Overview (also a resolved case) | `/admin-portal/complaints/<id>/` | `complaints/admin_complaint_case.html` |
| Private chat with the customer / handyman | `/admin-portal/complaints/<id>/customer/` and `.../handyman/` | `complaints/admin_complaint_conversation.html` |
| Resolve Case | `/admin-portal/complaints/<id>/resolve/` | `complaints/admin_complaint_resolve.html` |

- **Start investigation** posts `status=in_progress`, and **Resolve** posts `status=resolved` and `outcome`, to `complaints:resolution`. **Send** in a chat posts `recipient` and `body` to `complaints:enquiry` (the first enquiry also moves a pending complaint to in progress).
- Each chat shows only the messages between the administrator and that person: enquiries sent to them and their own replies.
- The activity line comes from `ComplaintLog`; files open through `complaints:evidence_file`.

**Change in `complaints/views.py`:** `complaint_enquiry` and `complaint_resolution` go back to the page in the form's `next` field (only addresses on this site). Without `next` they go to `complaints:detail` as before, so the customer and handyman pages and the tests are unchanged.

**Still needed from the backend**
1. Admin notifications for new complaints link to `complaints:detail` (the shared page). They could link to `accounts_admin:complaint_case` instead (the notifications test checks the current link, so it needs updating too).
2. No assigned admin, category, priority or internal notes: the complaints app has no fields for them.

## Work Progress (connected to the backend)
The admin pages stay in the admin portal (the jobs app's own `job_list.html` and `job_detail.html` are shared with customers and handymen, so they were not changed). Their views in `accounts/admin_views.py` now read the real `Job`, `TimeLog`, `ProgressReport` and `WorkEvidence` data, and only admins can open them.

| Page | URL | Template |
|---|---|---|
| Work Progress Overview | `/admin-portal/work-progress/` | `jobs/admin_work_progress.html` |
| Job Progress Details | `/admin-portal/work-progress/<id>/` | `jobs/admin_job_progress.html` |
| Daily Work Reports | `/admin-portal/work-progress/<id>/reports/` | `jobs/admin_daily_reports.html` |
| Work Evidence (all job photographs) | `/admin-portal/work-progress/<id>/evidence/` | `jobs/admin_work_evidence.html` |
| Work Evidence (one report) | `/admin-portal/work-progress/<id>/evidence/<report id>/` | `jobs/admin_work_evidence.html` |

- The overview lists every job except cancelled ones. `status` is `assigned`, `in_progress`, `completed` or `delayed` (`delayed` comes from `job.is_delayed`, not a stored status).
- Progress is the latest report's `percent_complete` (0 with no report, 100 once the job is completed).
- A separate automatic Missing report badge counts recorded work dates without a daily report; choose Missing daily reports in the report filter to see those jobs. Job Progress Details lists the dates, and Daily Work Reports shows both the work date and the actual last-saved timestamp. The warning is due after the local work day ends (or at job completion), recalculated from time logs and reports, and clears when a missing report is submitted or the completed job becomes read-only for reporting (reviewed, payout recorded, or legacy completed job without a completion record). Existing reports remain unchanged. Last report shows the most recent save timestamp, even for a late entry for an older work date; progress still follows the latest work date (100% for completed jobs). It does not change job status, the manual flag, or payout eligibility. The existing cancelled/archived visit-review visibility policy is unchanged.
- The timeline is built from `created_at`, the first `TimeLog`, each `ProgressReport`, a missed due date, `completed_at` and the flag. Only the assignment and the latest 3 events are shown, so it fits one screen; every report is on Daily Work Reports.
- `WorkEvidence` belongs to a job and can be explicitly linked to a `ProgressReport` through the optional `report` foreign key. Report-specific photo counts and galleries use this direct relationship rather than the upload date. General job evidence displays all photographs, including those without a linked report. Photos open through `jobs:evidence_file`.
- The notes card shows `completion_notes` once the job is completed, and the report's details before that.
- **Flag Submission** / **Remove Flag** posts `reason` to `jobs:flag`.
- **Visit distance warnings (v4 section 6.4):** confirm the booked job address pin in Job Progress Details, then compare recorded clock-in, clock-out and unsuccessful-visit coordinates against it. Work Progress shows a count of reliable out-of-tolerance readings, not a fault finding. The administrator-confirmed pin, confirmer and timestamp are saved per job. Corrections recalculate the display without editing visit records. An address change or a new job requires confirmation, and archived jobs cannot be edited. Policy defaults: 200 m tolerance and 100 m maximum GPS uncertainty (config/settings.py). The warning uses straight-line distance minus reported accuracy; inaccurate, missing or borderline data is not counted. The external comparison map is opened on demand. No external geocoder, automatic penalty or payment change is introduced.

**Change in `jobs/views.py`:** `flag_job` goes back to the page in the form's `next` field (only addresses on this site). Without `next` it goes to `jobs:detail` as before, so the shared pages and the tests are unchanged.

**Still needed from the backend**
1. Historical work evidence created before the report relationship was introduced remains unassigned. These photographs are accessible through the general job evidence page but are not included in report-specific photo counts.
## Admin Profile (connected to the backend)
| Page | URL | Template |
|---|---|---|
| Admin Profile | `/admin-portal/profile/` | `accounts/admin_profile.html` |

- The `profile` view in `accounts/admin_views.py` (admin only) shows the **logged-in** administrator: name (`get_full_name()`, or the username), initials, email, and status from `is_active`.

- **Save changes** posts to the same view, which saves the full name and email and shows a confirmation.
- **Change Password** opens the forgot-password pages (`accounts:forgot_password`): a code is emailed, then the new password is set. There is no separate change-password page for logged-in users.

## Manage Users (connected to the backend)
| Page | URL | Template |
|---|---|---|
| Manage Users | `/admin-portal/users/` | `accounts/admin_users.html` |
| Customer Details | `/admin-portal/users/customer/<id>/` | `accounts/admin_customer_detail.html` |
| Handyman Profile | `/admin-portal/users/handyman/<id>/` | `accounts/admin_handyman_profile.html` |

- The views in `accounts/admin_views.py` read `accounts.User` (every customer and handyman, newest first). Only admins can open them.
- Status: `Suspended` (`is_suspended` or not `is_active`), else for a handyman `Pending` or `Rejected` from `HandymanProfile.status`, else `Active`. **Pending Approval** counts the handymen waiting for approval.
- Customer Details: the address is `user.address` (or the latest service request's address when it is empty). The counts and recent requests come from `bookings.ServiceRequest` (each request id opens Service Request Details); completed jobs from `jobs.Job`.
- Handyman Profile: skills, services and service areas come from `accounts.HandymanProfile` (areas fall back to `user.region`); **Verified** when the profile is approved. A handyman without a profile falls back to the approved `bookings.HandymanProfileRequest` changes. Completed and assigned jobs come from `jobs.Job`; **View Daily Work Report** opens the reports of the latest job.

**Subscriptions (payments team, connected)**
- Only handymen with a paid subscription (`payments/subscriptions.py`) can be forwarded new requests; the admin Forward Request checks it (see Request History). The **Subscriptions** page in the sidebar is the payments team's (`payments:subscription_list`).
- **Sidebar order** follows the areas: Dashboard; Services, Users, Skills; Work Progress, Request History, Service Quotations, Material Quotations, Appointments; Payments, Subscriptions, Payouts; Complaints, Reviews; Reports, Notifications.
- **View Website** in the profile menu opens the visitor homepage in a new tab.
- **Payouts** (payments team, `payments:payout_list`): paying the handyman after a completed job whose job invoice is paid. It is in the sidebar under Subscriptions; its pages highlight it (`data-page="payouts"`), and the invoice pages highlight **Payments**.
- **Work Progress, job details:** a completed job shows its payout step under the progress bar (`_payout_step` in `accounts/admin_views.py`): **Record Payout** once the customer's job invoice is paid, **View Payout** once recorded (waiting for the handyman's confirmation, or confirmed), otherwise why it cannot be paid yet.
- **Handyman Profile:** a **Subscription** row in Job Summary (plan and paid-until date, "Lapsed since …", "Awaiting payment" or "Not subscribed"), opening the Subscriptions page.
- **Manage Users:** an approved handyman without a paid subscription shows "Not subscribed", "Awaiting payment" or "Lapsed" under the status.
- **Registration Verification:** the decision card says the handyman pays a subscription before being listed; once approved, a **Next step** note links to Subscriptions.
- **Admin Dashboard:** a **Handyman Subscriptions** task counts the approved handymen without a paid subscription (`dashboard/services.py`).

**Account actions and registration verification (connected)**
1. **Suspend, Reactivate and Delete** (`accounts/_user_modals.html`) post to `accounts/admin_actions.py`. Suspend and Delete log the person out; Delete is a soft delete (`is_active = False`), so their jobs, complaints and payments stay.
2. **Registration Verification** (`accounts/admin_verification.py`): **Review registration** (pending) and **View documents** open `users/handyman/<id>/verify/` with the real application and its uploaded documents (opened through `handyman_document_file`, admins only). **Approve** / **Reject** post to `handyman_decide`; a note is required to reject. **Approve is blocked until the ID card photo, the BRN document and the BRN number are there** (`HandymanProfile.missing_requirements()`, checked on the server too); a handyman who registered without them adds them on `provider/status`, and the administrators get a notification, as they do for every new registration.
3. **Availability:** no field, so the profile shows "Not recorded".
4. **Job history:** a pop-up on the Handyman Profile lists the 6 newest jobs, each opening its Job Progress page.
5. **Service and skill requests:** approving a service request updates `HandymanProfile.services`. Approving or rejecting a skill request is saved; approval updates the handyman's skills. Manage Skills supports adding, editing, deactivating and reactivating catalogue skills. Deactivation prevents new selections and approvals of inactive skills, without removing existing profile memberships. Names cannot be duplicated (ignoring case), and renaming must wait until pending requests naming the skill have been resolved. Category is optional. The Updated column shows the last recorded catalogue save or availability change (in the site's time zone). Skills already present when the timestamp migration is applied show a dash until their next save; this does not invent historical dates. Handyman profile membership changes do not change the catalogue timestamp.

## Row action buttons (section 6.12)
Twelve lists have action buttons in their rows, next to View. Section 6.12: Manage Users, Manage Skills, Skill Requests, Request History, Service Quotations (held ones), Appointments, Private Feedback and Notifications. Added after it: Manage Services (Deactivate, Reactivate), Handyman Service Requests (Approve, Reject), Work Progress (Flag, Unflag) and Archive (Unarchive, admin portal only).

- **Shared parts:** `accounts/_ra_button.html` (one button), `accounts/_row_actions.html` with `static/js/admin_row_actions.js` (the one warning pop-up) and `accounts/_row_flash.html` (the saved or refused message). The view gives each row its `actions`; the options are listed at the top of `_row_actions.html`.
- **Manage Users** shows a deleted account as **Deleted** (its own status and filter), not Suspended.
- **Archive** is greyed out on Request History, Service Quotations, Material Quotations, Appointments, Work Progress, Complaints, Help Centre and Payments while the record cannot be archived (`archive_button ... explain=True`); the pop-up says when it can be. A row with two other actions leaves it out, so a list row never gets crowded.
- **Notifications** use two round icon buttons (Mark as read, Delete) with a tooltip, not the outlined ones.
- **Size:** every button inside `.ra-row` has the same height, font and corners, set once in `static/css/admin_row_actions.css`.
- **Return to the list:** the pop-up sends `next`, and the action ends with `back()` (`accounts/row_actions.py`), which only follows addresses on this site.
- **Blocked actions** stay visible but greyed out; the pop-up says why. The server checks every rule again.
- **Delete a user** is refused while `open_work()` finds anything: open jobs, offers, accepted requests, appointments, finished jobs not paid out or not confirmed, payouts not confirmed, unpaid invoices, refunds being processed, subscription transfers to check, open complaints and unpaid penalties. Suspend only lists them. An unpaid subscription invoice is mentioned but does not stop a delete.
- **Invoices in the pop-ups:** `invoice_notes()` says what really happens to each invoice when a request or a visit is cancelled.
- **Add Admin** (`users/add-admin/`, `accounts/admin_add_admin.html`, `accounts/admin_user_actions.py`): creates an administrator with no password and emails them; they set it with **Forgot password?** on the admin sign-in page.

## Appointments (connected to the backend)
Built from the low-fi and high-fi, with the same pieces as Service Quotations. Only admins can open the admin pages.

| Page | URL | Template |
|---|---|---|
| Appointments list | `/admin-portal/appointments/` | `bookings/admin_appointments.html` |
| Appointment Calendar (month, week, day) | `/admin-portal/appointments/calendar/` | `bookings/admin_appointment_calendar.html` |
| Appointment Details | `/admin-portal/appointments/<id>/` | `bookings/admin_appointment_detail.html` |
| Schedule Inspection / Service | `/admin-portal/appointments/schedule/inspection/` and `.../service/` (`?request=<id>`) | `bookings/admin_appointment_schedule.html` |
| Reschedule | `/admin-portal/appointments/<id>/reschedule/` | `bookings/admin_appointment_reschedule.html` |

- The admin pages read and update `bookings.Appointment`, `ServiceRequest` and quotations.
- Schedule creates a pending proposal and notifies the customer and handyman. Service proposals require the handyman's accepted assignment and accepted/paid labour plus any issued material quotation.
- Customers accept or decline proposals at `/bookings/my/appointments/`. Admin confirmation requires customer acceptance, records the confirming user/time, checks appointment conflicts, marks the service request booked, and creates or updates its job.
- Reschedule persists the new date and slot, resets customer response to pending, and notifies both parties. Cancel records its required reason and notifies both parties.
- Appointment event records provide status history. Confirmed handyman slots and duplicate active request/type appointments are protected by database constraints.
- Appointment ids are shown as `APT-1000 + id`. Slots are Morning (09:00 - 12:00) and Afternoon (13:00 - 17:00), from `bookings/slots.py`.
- A confirmed service job completing also marks its appointment and service request completed.
- **Inspection fee (payments team, connected):** an inspection can be scheduled only once the handyman has asked for it and the customer has accepted it and its fee. Scheduling issues the fee invoice by itself (`payments/inspection_fee.py`): the fee the customer agreed to, the handyman's reason, and a deadline never after the visit. Rescheduling keeps the invoice and moves its deadline; cancelling the visit cancels it if nothing was paid or reported, otherwise the admin is told. Appointment Details shows the invoice with **Record Payment**; **Issue Inspection Invoice** appears only when a visit has no invoice (older visits, or the invoice was cancelled). Once its time slot starts (08:00 or 13:00), a confirmed visit is marked as done by the handyman (**Visit done** on Job Requests) or by the admin (**Mark Visit Done** on Appointment Details); the handyman cannot send a quotation while a visit is still scheduled. `confirm_appointment()` itself refuses an inspection whose fee is not fully covered (a partly refunded fee does not count). If a paid visit is cancelled and the handyman then quotes, the admin is told to refund the fee and the customer is told it is coming. An inspection can be proposed before the fee is paid, but it is confirmed only once the fee is paid (the payments team's rule: "Your appointment is set once the administrator records your payment as cleared"): Confirm shows "Inspection fee not paid", and the confirm view refuses it too.
- **View Job Progress** on a confirmed or completed service appointment opens its job on Work Progress.

**Still open**
1. **Back to the appointment (payments):** `inspection_invoice_issue` and `invoice_record_payment` in `payments/views.py` go to the invoice list after saving. Changing their `return redirect('payments:invoice_list')` to `return redirect(request.GET.get('next') or 'payments:invoice_list')` returns to the page they came from (the sidebar Invoices links have no `next`, so they still go to the list).
2. Handyman working hours and days off are not modeled; conflict checks cover confirmed appointments only.
3. Exact-time scheduling is not modeled; only Morning and Afternoon slots exist.
4. Inspections are optional: a service can be scheduled once its quotations are paid, with or without an inspection.
5. Customer side: after accepting an inspection, the customer is not told that it is confirmed only once the inspection fee is paid (customer portal).
6. Payment wording differs between the admin pages ("not paid", "No invoice yet") and the payments pages ("cleared"); to align once the payments team settles the terms.
## Request History (connected to the backend)
Built from the low-fi (FR-A-4) and high-fi (screens 15 to 20), in the `bookings` app.

| Page | URL | Template |
|---|---|---|
| Request History | `/bookings/admin/requests/` (`bookings:admin_requests`) | `bookings/admin_service_requests.html` |
| Service Request Details | `/bookings/admin/requests/<id>/` (`bookings:admin_request_detail`) | `bookings/admin_service_request_detail.html` |

- Admin views read `ServiceRequest` and `ServiceRequestAssignment`; separate customer and handyman routes handle submission and responses.
- Customers submit requests on the customer New Request page (`customer_portal:new_request`). The bookings app also has its own customer request pages under `/bookings/my/requests/`.
- Requests made on the customer New Request page (`customer_portal:new_request`) have no handyman choice; only the older booking form (`/bookings/my/requests/new/`, not linked from the customer pages) lets customers choose an active handyman. Admin Forward Request creates a sent assignment, updates the request state, and notifies the handyman. Handymen review and respond at `/bookings/handyman/requests/`.
- **Forward Request is locked** (with a note) when the chosen handyman is not approved, is suspended, or has no paid subscription (with a **View Subscriptions** link); the forward view refuses it too (`_forward_block` in `bookings/views.py`).
- **Decline Request** (soft red, next to the main button) shows while the request needs review or after the handyman rejects it. The pop-up takes an optional reason; the request becomes **Cancelled** and the customer is notified with the reason (`decline_request` in `bookings/services.py`). The reason is only kept in the notification. Declining withdraws any assignment still waiting for a handyman's answer, and a handyman cannot answer a cancelled request.
- Still open (being checked by the team): requests from the customer New Request page arrive with no handyman, so Forward Request stays disabled ("The customer must choose a handyman first") and the customer cannot choose one later. Either that page offers a handyman choice, or the admin chooses the handyman when forwarding.
- Still open: only the admin forward checks that a handyman is approved and has an active subscription (`_forward_block`). `forward_request` in `bookings/services.py`, handyman responses and the handyman choice lists do not, so the check should move into the backend.
- **Next Action** after the handyman accepts follows where the request stands (`_quotation_step`):
  - No estimate yet: **Schedule Inspection** once the customer accepts the inspection, then **View Inspection**. No button while waiting for the customer or the quotation.
  - Estimate: **Review Estimate** / **View Estimate** (opens that estimate's pop-up, `#est-<id>`). Rejected: wait for a new estimate or forward the request to another handyman.
  - Estimate approved: **Prepare Quotation**. Then **View Quotation** with what to do next (draft: send it; sent: waiting for the customer; changes asked; declined).
  - Quotation accepted: **Check Payment Status** until it is paid, then **Schedule Service**, then **View Appointment**.
- **Request stages** (spec "Request stages") come from `bookings/stages.py`: `stage_of(request)` works out the stage (Submitted, Handyman declined / choosing another, Assigned, Inspection, Quoting, Quotation held, Quotation sent, Awaiting payment, Ready to schedule, Booked, In progress, On hold, Completed, Awaiting payout, Closed, Archived, Cancelled) and who it waits on, from the records the request already has. Nothing is saved, so it always matches what happened. The list shows the stage with "Waiting on …" and filters by stage, service, handyman and date; the details page shows the stage with its reason and a **View Timeline** pop-up (`timeline_of`). The customer (`customer_stage`: a held quotation shows as Quoting) and handyman pages use the same stages. On hold = the job's own On hold status (Site Duty, with its reason), an open complaint, a problem reported at completion, or extra materials waiting. An open Help Centre ticket does not put a job on hold by itself (the administrator decides); tickets show in the timeline. A transfer waiting for a check makes Awaiting payment wait on the admin, and so does a job invoice that has not been issued yet; a cancelled request with checked money not refunded waits on the admin with the amount to refund. The list loads every stage record in one go (`with_records`), and the Handyman filter uses ids. Archived shows on the details page once the request is in the admin archive (each portal has its own archive; archived requests are not in this list). During a Site Duty hold the stage waits on whoever acts next (`Job.waiting_on`).
- A handyman acceptance advances to estimates/quotations. A rejection notifies the admin; the admin can notify the customer, who may then choose another active handyman.
- The admin page's status is derived from the persisted request and latest handyman assignment. Booked, completed, and cancelled states come from the request.
- Service category remains free text. Preferred time uses Morning/Afternoon. Request attachments are stored (`ServiceRequestAttachment`) and shown under attachments on service request details.
- Notifications are stored and available to the signed-in user's own `/notifications/mine/` endpoints.
## Navbar search (connected to the backend)
- The search box at the top of every admin page (`templates/base_admin.html`) opens `/admin-portal/search/?q=` (`accounts_admin:search`, view `search` in `accounts/admin_views.py`, template `accounts/admin_search.html`). Read only, admins only.
- It looks for every word of the search text in:
  - **Users** (customers and handymen): name, username, email, phone. Opens Customer Details or Handyman Profile.
  - **Jobs:** reference, service, address, customer or handyman name. Opens the job in Work Progress.
  - **Service requests:** reference, category, address, customer or contact name. Opens Service Request Details.
- Up to 6 results per group are shown; the rest is counted ("try a longer search").

## Integration notes
1. **Lists:** every admin list is cut into pages by the server (spec: 5 to 10 per page), and its search and filters work on the server too: the view filters and counts the rows and sends one page (`accounts/paging.py`, `PAGE_SIZE` = 5, spec: 5 to 10), the template shows `{% include "accounts/_pager.html" %}` (page links that keep the filters), and the filters are a get form sent by `static/js/admin_filters.js`. Use the same for any new list. A small list inside a page has its own page name (e.g. `?history_page=`) and uses `compact=True`. The Job Summary Report sends every row (Preview and Print show them all) and hides the rows of the other pages on screen. Quotation Details opened from Material Quotations (`?from=materials`) shows Material Quotations in the breadcrumb and sidebar.
2. **Payment Status** (`/admin-portal/payments/<request id>/`, `accounts_admin:payment_status`) shows what a request has paid and still owes. The Receipts pop-up on Material Quotations and the "Full Offline Payment Required" pop-up on Schedule Service link to it. For a Service Quotation with materials it also shows the Final Material Quotation the system sent (`final_note`).
