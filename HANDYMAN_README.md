Requirements baseline: HandyConnect Specification v4: Handyman Portal and Feature Specification v4, 3 December 2026. This is living team documentation, not a declaration of full v4 compliance.

1. Purpose and status conventions
The portal enables a handyman to register, receive work, quote, manage materials, carry out jobs, submit evidence, receive payouts and communicate with administrators through supported workflows. Customer and administrator actions are integrated through shared Django applications.
- Implemented: supported by the inspected source; not necessarily independently browser-tested.
- Partial: existing functionality does not satisfy the entire requirement or has an integration gap.
- Pending: required functionality not identified in the reviewed implementation.
- Proposed/open: not a settled business rule; obtain team agreement before implementation.

2. Navigation and architecture
The application uses Django server-rendered templates, CSS and JavaScript, with a shared database and custom accounts.User roles. The v4 setup specifies SQLite for local development. Use the repository's actual dependency and configuration files as the authority for runtime versions.
Page	Named URL	Template
Dashboard	dashboard:handyman_dashboard	dashboard/handyman_dashboard.html
Job Requests	dashboard:job_requests	dashboard/handyman_job_requests.html
Assigned Jobs	dashboard:assigned_jobs	dashboard/handyman_assigned_jobs.html
Job In Progress	dashboard:job_in_progress	dashboard/handyman_job_in_progress.html
Job Completion	dashboard:job_completed	dashboard/handyman_job_completed.html
My Estimates / Quotations	payments:my_estimates	payments/my_estimates.html
My Materials	payments:my_materials	payments/my_materials.html
Earnings	payments:my_earnings	payments/handyman_earnings.html
Billing	payments:my_subscription	payments/my_subscription.html
Report Customer	dashboard:report_customer	dashboard/handyman_report_customer.html
Notifications	dashboard:notifications	dashboard/handyman_notifs.html
Profile	dashboard:handyman_profile	dashboard/handyman_profile.html


Templates are relative to templates/. Shared components include dashboard/handyman_base.html, _handyman_sidebar.html, _handyman_topbar_actions.html, handyman_theme.css and handyman_work.css. Some standalone pages include shared components rather than extending the base. Older generic bookings/jobs pages remain available; do not remove them without checking dependencies.

3. Registration, authentication and eligibility (P3–P6)
Partial. accounts/views.py, accounts/validators.py, accounts/verification.py and accounts/models.py implement registration, email verification, password setup/reset, login/logout, provider details, ID and certificate uploads and pending approval. Registration saves categories and service areas on HandymanProfile; admin verification controls activation. ProviderDocument stores uploaded documents. The registration document handler currently saves ID and certificates, not a BRN document.

bookings/handymen.py filters eligible profiles by approval, active account, suspension and subscription, and orders by approved-review rating, review count and name. Category and region filtering is supported by the picker workflow.

Required: BRN number/document and ID before approval, server-persisted availability, job quota and eligibility checks at acceptance as well as selection. Quota number/period remain open. The current respond_to_assignment() checks ownership, unanswered status and cancellation but does not recheck subscription or quota. Do not assume that picker filtering alone prevents acceptance after eligibility changes.

4. Dashboard and performance
Implemented. dashboard/views.py:handyman_dashboard() and dashboard/handyman_work.py:work_for() supply real request/job data, new/active/in-progress counts, completed-this-month count, actionable tasks, upcoming work, materials, earnings and recent notifications. The four dashboard lists paginate independently (five per page) rather than discarding rows. Jobs booked for today appear first, followed by overdue unstarted jobs (with their original booked date) and actionable missing daily reports, before other To do items. Jobs awaiting review of a customer-not-at-home report do not get start or overdue-start tasks until reviewed. New-request tasks use the request ID and resolve its current inbox page when opened, rather than retaining the page number from the dashboard. Next booked jobs contains assigned work booked for today or later only. The In progress count includes work in progress or on hold, whether or not a visit is currently clocked in. Missing-report tasks are grouped by job, link to the existing submission form, and are removed once all due dates are reported or the job is archived or finalised. The dashboard uses the same report-date rules and does not change report permissions, job state or financial workflows. Dashboard pagination preserves the selected reporting period, and changing the period preserves list positions.

Implemented performance cards in dashboard/performance.py: completed jobs, average approved rating, response rate/time, average time on site, on-time arrival, single-visit completion, acceptance/cancellation rate and upheld complaints, with current and previous week/month filters. The v4 combined ranking score must follow team agreement on weights, minimum data and new-provider treatment. Current star-rating ordering is not a combined performance score.

5. Job Requests and optional inspection (1.2–1.10, I.1–I.6)
Partial. The redesigned inbox reads ServiceRequestAssignment records belonging to the signed-in handyman, with request/customer details and attachments. New and answered lists are independent. bookings:handyman_respond calls bookings/services.py:respond_to_assignment(); acceptance sets the request to Assigned, rejection returns it to reviewing and notifies the customer to choose another. The response note and timestamp are saved. Direct customer choice is supported by the bookings service; legacy admin forwarding remains.

Required: disable Accept at quota and enforce it server-side; optional inspection request with reason after acceptance, separate inspection fee paid before visit, customer decision and subsequent estimate. Existing inspection appointment/invoice infrastructure is not proof of a complete handyman inspection-request flow. If inspection is declined, quote subject to change or decline the work. Request clarification thread and unanswered-request expiry are proposed, not settled.

6. Assigned Jobs and scheduling (4.1–4.8)
Partial. work_for() combines accepted assignments, related jobs, estimates, purchases, quotations and appointments, including direct jobs. Assigned Jobs shows accepted unbooked work and assigned jobs; actions link to estimates, materials and job start. Work.key is j<job pk> or r<request pk>.

Payment readiness and appointment conflict checking exist in bookings/services.py. The current confirm_appointment() requires an administrator and customer acceptance, checks confirmed-slot clashes and creates/updates the Job and Booked request. This differs from v4's handyman proposal and automatic confirmation without an admin confirmation step.

Required: handyman date/morning-afternoon proposal, customer acceptance or rejection, automatic clash check and confirmation, mutually accepted rescheduling. Reminders and some rescheduling rules remain proposed. Visit directions and location capture are described in section 9.

7. Estimates and Service Quotations (2.1–2.10)
Partial. payments/views.py, payments/forms.py, payments/models.py and payments/quotations.py implement submission, revision, detail, legacy estimates and structured Service Quotations. The current quotation list includes waiting requests, latest non-replaced service quotations and legacy estimates. Service quotations include labour, material lines and a platform fee on labour; revisions retain prior versions. The system sends passing quotations or holds them for administrator review; held quotations may be approved or returned with a reason.

Current check_quotation() checks missing work/parts details, minimum description length, service price range and keyword matching. It also checks that estimated hours were given, labour per hour against the hourly rate range, and the total against the hold amount (both on the admin Settings page). This is a heuristic, not semantic verification. Fee rates and price limits must follow agreed configuration, not new hard-coded assumptions.

Relevant actions: payments:estimate_submit, estimate_resubmit, handyman_quotation_detail, handyman_quotation_revise. Customers approve, decline or request revision through their portal. Quotation validity and withdrawal/replacement rules require agreement. The approved version remains the agreed commercial record; later increases require approval.

8. Materials, receipts and additional costs (2.3, 5.3, 5.5a–5.13)
Partial. payments:my_materials, material request submission/resubmission, receipt upload, receipts-done and higher-cost send/revise/withdraw actions are implemented. MaterialPurchaseRequest, MaterialReceipt and Quotation store the related records. The shared _handyman_materials.html component links work and materials. Structured quotation material lines carry descriptions, quantities and unit prices. payments/quotations.py supports higher-cost differences and final material quotation generation following receipt processing. Admin reviews receipts; customer approval/payment is part of the higher-cost workflow.

Required: document customer-supplied materials and photographic proof of unsuitable/insufficient items; record receipts and costs during work, review them at completion, and enforce that affected work cannot start/resume before required additional payment is confirmed. Verify the full end-to-end hold/resume and refund/credit accounting with the payments owner; existence of quotation actions is not evidence of a universal work lock. Unused/returned materials and extra labour treatment need agreed rules. No materials means zero material cost. Materials are charged at cost under v4.

9. On-site work, time and location (5.1–5.8)
The Assigned Jobs and Job In Progress pages use jobs/views.py, jobs/forms.py, jobs/models.py and static/jobs/js/geolocation.js for per-visit clock-in/out. TimeLog stores the arrival, clock-out, coordinates and accuracy. Existing daily progress, additional-material holds and completion/payment rules are unchanged.

Directions: the booked service address opens a Google Maps directions link. A handyman can mark "I'm on my way" before clock-in from the local booked date onwards (including return visits). Travel updates expire at the end of the local calendar day; an expired update remains in history, is not presented as current, and is not attached to a later arrival. Clock-in is also available from the local booked date onwards. Existing jobs without a scheduled start still support direct clock-in; the date restriction does not prevent clock-out on an otherwise eligible active visit. VisitAttempt records the departure and joins it to the actual TimeLog on arrival; direct clock-in remains supported and does not invent a departure time. Cancelling a travel update does not cancel the appointment. The customer and administrators receive visit updates.

Customer not at home (proposed path in v4 section 8): from the local booked date onwards and before clock-in, report lack of access with a note, valid GPS and one JPEG/PNG photo up to 5 MB. The unsuccessful attempt is not a TimeLog, does not complete/cancel the job, and creates no charge. New travel/clock-in and job completion wait for an administrator's review. Work Progress Details shows the reported attempt, its location/map, photo and review instructions. Reviewing an open job releases this visit-review block only; material holds and booking rules still apply. If rescheduling or cancellation is needed, use the existing appointment workflow separately and close the report on its original job. Cancelled jobs with pending visit reviews remain in Work Progress (even if archived; unarchive first to review), and leave the normal list once the review is closed. The customer and handyman receive the review instructions. Photo access is restricted to the assigned handyman and administrators; deploy media storage with visit_attempt_evidence protected from direct public serving.

Location capture failures (proposed path in v4 section 8): the browser displays a warning and attempts to record a separate VisitLocationIssue, shown to administrators on Work Progress. Missing/invalid coordinates sent directly to the backend are also recorded. Repeated identical failures within five minutes are deduplicated. A failure never fabricates coordinates, clock-in/out or an absence report; the valid location requirement remains. Existing logs without location data remain visible and are not retroactively labelled as switched off.

The browser requires permission and HTTPS in production (localhost is normally secure). Event capture is not continuous/background tracking. Device coordinates are not tamper-proof. Work Progress provides individual map links and a comparison link with the recorded point and booked address together, opened only on administrator request. For the automatic distance warning in v4 section 6.4, an administrator can confirm the actual booked-address pin in Work Progress using the customer or a trusted map reference. The comparison uses straight-line distance, with defaults of 200 m tolerance and maximum GPS uncertainty of 100 m (configurable via VISIT_DISTANCE_TOLERANCE_METRES and VISIT_MAX_GPS_ACCURACY_METRES in config/settings.py). Clock-in, clock-out and unsuccessful-visit readings warn only if distance minus reported accuracy exceeds the tolerance. Missing or unreliable readings and uncertainty at the boundary are labelled separately. A changed address requires a fresh confirmation; a replacement job needs its own pin. No automatic geocoder or background tracking is used. Warnings do not establish fault or change working time, booking, fees or payout. The external map may estimate a route, not the straight-line attendance distance. Automatic call-out fees, penalties, refunds, and the open location-at-material-request rule are not implemented here.

10. Daily reports and work evidence (5.4–5.5)
Implemented core; partial v4 coverage. ProgressReport stores daily progress and notes; WorkEvidence stores photos and captions. jobs:report, jobs:evidence and jobs:evidence_file support submission and controlled retrieval. WorkEvidence.report optionally links evidence to a specific daily report (migration 0003); preserve this relationship and same-job validation. Historical unlinked evidence remains general evidence rather than being assigned to reports by guesswork. The redesigned in-progress page displays report/visit/evidence data and forms.

Missing daily reports (v4 section 6.4): Work Progress shows a separate automatic warning and a report filter. Job details list the missing work dates. One report is required per local calendar day with positive recorded time on site; a day is due after midnight, or immediately if the job is completed. A clocked-in visit spanning midnight covers each elapsed work date (including time still clocked in during a hold); an exact midnight clock-out does not count as work on the next day. Days with no recorded work, travel-only updates, unsuccessful visits and cancelled jobs are excluded. The actionable warning clears when the relevant report is saved or when reporting closes for a completed job (reviewed, payout recorded, or a historical job with no completion record). This does not create missing reports or change manual flags, due dates, completion, penalties or payouts.

The assigned handyman can submit a missing report on Job In Progress, Job Completion or job details. Only outstanding work dates can be selected; previous reports cannot be overwritten with this action. Late entries retain their work date and their actual last-saved timestamp. Completed jobs with an existing, unreviewed completion record may receive missing reports until a review or payout is recorded; archived and finalised records are read-only. Finalised jobs no longer appear in the missing-report filter; existing work dates and reports are retained. Concurrent submissions keep one report per job/day and a busy or conflicting write returns a message to refresh the page. The warning is informational and does not block review or payment. No migration or background task is needed.

Required: verify before/after evidence, customer/admin visibility, receipt review and full mobile upload behaviour across the latest redesigned pages. Do not claim that a mandatory before/after photo sequence is enforced merely because photo upload exists.

11. Job Completion and customer confirmation (6.1–6.9)
Partial. jobs:complete validates completion notes, completes the job and related request/appointment, and closes an active visit using final location when required. dashboard:job_completed displays completed work, history and related details. Existing evidence and material records remain accessible subject to permissions.

Required: review receipt amounts and after photos, show time taken in completion/history/profile, add customer confirmation or agreed silence timeout, admin review of job and material expenses, and disputed-amount-only payout holds. Current Completed status is not equivalent to the v4 financial closure or customer-confirmed state.

12. Earnings and payouts (7.1–7.6)
Partial. payments/payouts.py, payout_views.py and payout_urls.py implement HandymanPayout, earnings, payout detail, admin recording and handyman confirmation. Current model is one payout per job (OneToOneField), with paid/confirmed states, labour/material amounts, payment proof and reference. Earnings aggregates include paid this month, confirmed total, awaiting confirmation and counts of jobs awaiting payout/customer payment. PDF payout statement endpoint exists.

Required: group eligible amounts per agreed payout cycle, show pending/held amounts and reimbursements, deduct advances, require customer confirmation and admin review, prevent duplicate payment and allow payout disputes through Help Centre. Weekly is preferred but frequency/day/cutoff are open. Current payout model still permits cash; v4 requires bank transfer only. Do not equate per-job payout with weekly grouped settlement. Only disputed amounts should be held.

13. Subscription / Billing (S1–S4)
Partial. payments/subscriptions.py, subscription_views.py, subscription_urls.py, middleware.py and context.py implement plan selection, subscription invoice, activation on cleared payment, cancellation, reminders and receipt history. payments:my_subscription is a separate page. Current subscription logic explicitly has no grace period.

Required: rename/extend to Billing, show plan, period, due date, amount, invoice and receipt history; agree customisable plans and grace period; after grace block new jobs while retaining Billing, Earnings and already-paid work. Verify access policy and acceptance-time checks across middleware, bookings and payment workflows. Do not invent plan prices or grace days.

14. Report Customer and Help Centre
Report Customer implemented and tested; full Help Centre pending. The redesigned complaint page uses the shared complaints application. Complaint, ComplaintMessage, ComplaintEvidence, ComplaintLog store cases, private correspondence, supporting files and history. dashboard:report_customer and complaints:create, reply, detail, evidence_file support filing against the customer for an eligible job, viewing incoming/outgoing cases, replying to enquiries and tracking admin resolution. The form validates required category, incident date, confirmation and optional evidence. History labels distinguish Filed by you / Filed against you. Incoming cases are never automatically selected; explicit selection remains available. Invalid submissions retain errors and usable pagination links. Admin-only internal notes and party-specific message/evidence visibility are retained.

Required: merge Report Customer into a general Help Centre ticket type; new/open/closed lists, auto ID, replies, user closure, resolved/denied outcomes, archive rather than deletion, payout/billing/general support categories. Add structured rework/refund/credit and disputed amount handling with payments/admin owners. Existing complaints are not a complete ticket system. Preserve historical records and privacy during migration.

15. Notifications
Implemented core and pagination tested. notifications/models.py, services.py, signals.py, views.py and shared dropdown assets provide persisted user notifications and read actions. The handyman page uses real recipient-scoped records, filters All/Unread/Appointment/Job/Complaint before pagination, preserves the selected filter and calculates the unread count across all records. Appointment classification also recognises appointment titles. Individual and bulk mark-as-read actions are retained; JavaScript reloads after a successful response. The shared dropdown remains available.

Required: review event coverage, automatic material-approval notifications and destination URLs across portals (C8). Some older routes remain; verify that each event opens the appropriate current page. Do not infer every event is delivered solely from the presence of a signal or notification model.

16. Profile and work history
Partial. dashboard/views.py:_handyman_profile_data() supplies real profile details, skills, requests, completed job history and approved review data. HandymanProfile, HandymanProfileRequest and bookings:handyman_service_change_requests provide shared data/approval infrastructure. The redesigned template still uses localStorage for some state and edits. A server-rendered initial payload does not prove edits persist on the server.

Required: server-backed personal details/photo/region/availability, approved skill/service change requests, work history duration and removal of browser-only mock state. Subscription belongs in Billing. Verify persistence, duplicate-request prevention and ownership with the profile owner. Private feedback should not be exposed as public ratings unless approved under the review workflow.

17. PDF documents and payment integration
Partial. payments/pdf_documents.py and pdf_views.py provide access-controlled quotation, invoice, receipt, payment and payout PDFs. Own quotations, subscription invoices/receipts and payout statements are supported by role/ownership checks. Current quotation PDF endpoint renders a summary total; it does not establish full itemised material quantity/unit-price compliance. Confirm download links on each relevant page and company details (logo/header/footer, BRN/VAT, unique number, issue date, recipient, description, amounts and related reference) with the Admin owner.

V4 requires bank transfer only, receipts for confirmed partial payments with remaining balance, and scheduling only when fully paid. Partial payment and bank-transfer infrastructure exists; legacy payment choices and all cross-portal transitions require joint verification. Do not introduce an online payment gateway or assume cash is permitted by the agreed requirements.

18. Pagination
V4 section 8 requires new lists to show 5–10 items per page. The implementation uses five records per page, server-side Django Paginator, reusable markup and responsive styling.
Page	List / parameter
Dashboard	To do (todo_page), materials (materials_page), booked jobs (upcoming_page), notifications (recent_page) independently
Job Requests	New (new_page) and answered (answered_page) independently
Assigned Jobs	Work list (page)
Job In Progress	Work list (page)
Job Completion	Completed work (page)
Report Customer	Complaint history (page)
Notifications	Filtered notifications (page, preserving filter)


Shared files: dashboard/pagination.py, templates/dashboard/_handyman_pagination.html, static/dashboard/css/handyman_pagination.css. paginate() returns page, total, start/end, elided numbered links and previous/next URLs. paginate_work() locates the page containing a valid job key and otherwise selects the first visible record. Normal navigation drops the selected job key. paginate_complaints() orders by creation date and primary key, supports explicit case selection on GET and uses the canonical Report Customer URL even after invalid POST. Normal links drop complaint/job selection. Job Requests preserves the existing list context type and independent query parameters. Notifications filter before slicing and keep the global unread count.

Controls show record ranges, current page, disabled boundaries and accessible navigation labels; navigation is hidden for a single page and empty lists retain their empty state. Invalid nonnumeric pages fall back to the first page; out-of-range numeric pages use Django's last-page fallback. No database migrations or third-party dependencies are introduced by this change. Work collections are assembled before slicing, so this is not database-level optimisation of the full work query. Payments lists, profile and other portals are outside this pagination change.

19. Technical architecture and shared ownership
App	Main data / responsibility
accounts	User, HandymanProfile, ProviderDocument, registration and approval
bookings	ServiceRequest, ServiceRequestAssignment, Appointment, HandymanProfileRequest
dashboard	Portal views, Work adapter, pagination and shared templates
jobs	Job, TimeLog, ProgressReport, WorkEvidence, completion
payments	LabourEstimate, Quotation, material requests/receipts, Invoice, InvoicePayment, Receipt, HandymanPayout, HandymanSubscription
complaints	Complaint, ComplaintMessage, ComplaintEvidence, ComplaintLog
notifications	Notification, delivery and read state
services / reviews	Service catalogue, skills, approved ratings and feedback


V4 section 10 proposes ownership: Handyman team owns jobs and handyman profile; Customer team owns bookings, service search and reviews; Admin team owns payments/PDFs, shared settings, future tickets/archive, common authentication, notifications, complaints and dashboard. Confirm actual ownership before changing shared models, migrations or workflows. Agree contracts C1 request stages, C2 quotations, C3 partial payments, C4 bank transfer, C5 completion/disputes/payout, C6 location, C7 eligibility, C8 notifications and C9 PDFs. Do not treat proposed ownership as a final assignment.

20. Security and non-functional requirements
- Enforce authentication, role and object ownership on the server; hiding a button is not authorisation. Protect POST actions with CSRF and validate state transitions and input.
- Restrict private identity documents, location, evidence, complaint correspondence and financial records to authorised parties; do not publish raw coordinates or private feedback.
- Validate uploaded file type/size and serve protected files through authorised endpoints. Avoid trusting browser storage or client-provided timestamps/coordinates as authoritative proof.
- Use transactions for related state changes; SQLite local testing does not establish production concurrency guarantees.
- Display MUR and Indian/Mauritius local time as required by v4; verify consistency across all templates and documents.
- Provide empty/error/success states, accessible controls and phone-first layouts. Comprehensive mobile, accessibility, load and cross-browser testing remain outstanding.
- Keep secrets, databases, media and review exports out of commits. Use HTTPS and appropriate deployment configuration; this source export does not include runtime settings or dependencies.

21. Setup and testing
From the full repository root (Windows CMD):
python -m venv .venv
.venv\Scripts\activate.bat
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
Use python manage.py seed_demo only on a disposable local database after checking its reset behaviour. Never seed production. Follow the root README for environment and email configuration.
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test dashboard complaints notifications
python manage.py test jobs bookings accounts payments services reviews
python manage.py test
git diff --check
Pagination test evidence (9 December 2026)
Test area	Additional tests
Job Requests	10
Assigned Jobs	8
In Progress and Completion	10
Complaint history	10
Notifications	15
Total	53


Tests cover page boundaries, empty/single lists, invalid page numbers, independent parameters, direct selection, filtering, global unread count, ownership, role restrictions and invalid complaint submission. Initial full run found one Job Requests context-type regression (QuerySet vs list); corrected and targeted tests passed. Developer reported final full suite passed; exact final terminal count was not supplied. Manual checks reported successful page loading across six pages, notification navigation, individual mark-as-read and Unread filtering. This does not certify every other module or mobile layout. Earlier work on complaints, evidence and location has separate test history; rerun integration checks after merging teammate changes.
Acceptance checks still needed
Test the complete lifecycle using demo users: eligible registration → customer choice → acceptance → quotation/revision → partial/full payment → scheduling → repeat visits/GPS → reports/evidence/receipts → completion → customer confirmation/dispute → payout → confirmation. Include rejected requests, expired subscriptions, unauthorised URLs, invalid uploads, denied geolocation, duplicate actions, additional-cost payment holds and notification destinations. Mark tests as passed only after execution. Some stages are pending requirements and cannot yet pass end-to-end.

22. Outstanding work and decisions
Requirement	Status / next action
HM1–HM2 real pages and navigation	Core connected; check remaining profile/legacy links
HM3 Help Centre	Standalone complaints connected; shared tickets/archive pending
HM4 Profile persistence	Partial; remove remaining localStorage edits
HM5 quotation revision	Core revision implemented; verify all revision paths
HM6 automatic material notifications	Verify event coverage with payments owner
HM7 subscription eligibility	Selection check exists; acceptance/grace gap
HM8 location	Event GPS, travel, directions, absence review and capture warnings implemented; continuous tracking/geofence not implemented
BRN, availability, quota	Pending full requirements
Inspection	Existing appointment/invoice pieces; handyman request flow pending
Scheduling	Admin confirmation remains; automatic proposal workflow pending
Quotation checks	Implemented: details, length, hours, hourly rate, price range, hold amount, keywords; the amounts need a team decision
Materials	Verify hold/resume, receipt review, refund/credit and customer materials proof
Completion	Customer confirmation, dispute and financial eligibility pending
Payout	Per-job implementation; grouped cycle and bank-only enforcement outstanding
Billing	Separate subscription page; grace/custom plans and access rules outstanding
Performance	Real dashboard and performance cards; combined ranking outstanding
PDF	Endpoints exist; itemisation, branding and download coverage need review
Pagination	Seven handyman pages complete, including the four dashboard lists; other lists subject to team coordination


Open decisions from v4 section 13: ranking weights/minimum data/new-provider treatment; platform fee; price ranges/thresholds; response and quotation validity windows; extra labour; dispute time limits; cancellation/refund/no-show/penalty rules; contingency; payout frequency/day/cutoff; subscription plans/cycles/due dates/grace; quota count/period; location at material requests and location-off handling. Proposed exceptions include unanswered requests, cancellation/withdrawal, no-show evidence, reminders, location-off flags and unused materials. Do not silently convert proposals into agreed requirements.

23. Git and maintenance
Work on a feature branch, sync with main, coordinate shared ownership, review diffs, run checks and open a reviewed pull request. Never force-push or push directly to main. Stage explicit relevant files only; exclude local database backups, pagination_review.txt, handyman_review_files.txt and handyman_source_review.zip. Keep JOBS_COMPLAINTS_README.md and other module documentation intact; link or update them only when necessary. Update this README when implementation or agreed requirements change, including verification date and outstanding gaps.

24. Source references
- HandyConnect Specification v4: Handyman Portal, 3 December 2026, sections 2–13 (especially requirements, workflow, frontend/backend, contracts and open decisions).
- HandyConnect Feature Specification v4, 3 December 2026 (shared decisions and cross-portal workflow).
- handyman_source_review.zip, 9 December 2026: inspected current working-tree source, 441 files; excludes project settings, dependency manifest, database and Git history.
- Developer-reported pagination test and browser results, 9 December 2026. Source inspection is not independent execution of the full application.