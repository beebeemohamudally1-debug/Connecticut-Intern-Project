# Jobs and Complaints (back-end module 4)

## Set up
1. Unzip over the repo root (new folders `jobs/`, `complaints/`, `templates/jobs/`, `templates/complaints/`, `static/css/jobs.css`).
2. Three shared files were edited, check them in your diff: `config/settings.py` (apps added), `config/urls.py` (two routes), `templates/base_admin.html` (Jobs link, Complaints link now points to the real page).
3. Create the tables, then run the tests:
   ```
   python manage.py makemigrations jobs complaints
   python manage.py migrate
   python manage.py test jobs complaints
   ```
4. Create users with `role` set to `admin`, `customer` or `handyman`. An admin must have `is_staff` on and be either a superuser or have `role='admin'` (same rule as the notifications app). A superuser made with `createsuperuser` counts as admin, because staff is switched on automatically. A user with `role='admin'` but `is_staff` off is refused.

## URLs
| Path | Who | What |
|---|---|---|
| `/jobs/` | all | Job list (admin: filters by handyman, status, delayed, flagged) |
| `/jobs/<id>/` | all | Job detail: reports, photos, time on site |
| `/jobs/<id>/clock-in/`, `clock-out/`, `report/`, `evidence/`, `complete/`, `payout/waiting|finished/` | handyman | Work actions (POST) |
| `/jobs/<id>/flag/` | admin | Flag or unflag a submission (POST) |
| `/complaints/` | all | Complaint list (admin: filter by status, submitter) |
| `/complaints/new/` | customer, handyman | File a complaint about one of your jobs |
| `/complaints/<id>/` | parties, admin | Detail, history, messages |
| `/complaints/<id>/reply/` | parties | Respond to the administrator, attach evidence |
| `/complaints/<id>/enquiry/`, `resolution/` | admin | Ask a party for information; set status and outcome |

## Rules built in
- A user only sees their own jobs and complaints (other people's get a 404). Admins see everything.
- A complaint is tied to a job the filer is part of. The other party is filled in automatically.
- Each party sees only their own replies and the enquiries sent to them, never the other side's explanation. Admins see everything.
- Resolving needs an outcome. A resolved complaint is locked. Complaint records cannot be edited or deleted in Django admin.
- Photos: JPG or PNG up to 5 MB (complaint evidence also allows PDF). Files are served through a permission check, not a public URL.

## Hooks for teammates
- **Notifications**: connect receivers to the signals in `jobs/signals.py` (`job_completed`) and `complaints/signals.py` (`complaint_submitted`, `complaint_enquiry_sent`, `complaint_response_received`, `complaint_status_changed`).
- **Bookings / quotations**: `Job.request_ref` is a plain text field for now. Once `bookings.ServiceRequest` exists, replace it with a ForeignKey. Jobs should be created after payment is cleared and the appointment is set. Until then, create them in Django admin.
- **Payments**: the handyman's "waiting for payout" and "finished work" steps are here. Uploading proof of payment (FR-H-6.3) belongs to the payments app.
- `LOGIN_URL` is not set yet. Set it once the accounts login page exists.

## Time and Location Capture

### Functionality
- Records server-generated timestamps at every clock-in and clock-out.
- Captures latitude, longitude and location accuracy for each visit.
- Supports multiple visits within the same job.
- Prevents duplicate clock-ins and invalid clock-outs.
- Requires valid location data before recording a visit.
- Captures final clock-out location when completing an active visit.
- Preserves historical visit records.
- Calculates total working duration across completed visits.

### Database
The existing TimeLog model has been extended with six fields:
- clock_in_latitude
- clock_in_longitude
- clock_in_accuracy
- clock_out_latitude
- clock_out_longitude
- clock_out_accuracy

Existing timestamps and historical records are preserved.
Location fields are nullable for backward compatibility.

### Handyman Portal Integration

| URL name | Purpose |
|---|---|
| jobs:clock_in | Record arrival time and location |
| jobs:clock_out | Record departure time and location |
| jobs:complete | Complete the job and close an active visit |

All actions require POST requests, CSRF protection and
appropriate handyman permissions.

Required location payload:
- latitude
- longitude
- accuracy (metres)

Location is required for job completion only when an active
visit needs to be closed.

Reusable JavaScript:
`static/jobs/js/geolocation.js`

Forms requiring location capture must include the
`data-capture-location` attribute and submit to the
appropriate Jobs endpoint.

The redesigned Handyman Portal must use real Job records
and connect its action buttons to these existing endpoints.
No separate time-tracking backend is required.

### Admin Monitoring
The Admin Job Progress Details page displays:
- Total visits and completed visits.
- Total working duration.
- Active visit status.
- Clock-in and clock-out timestamps.
- Coordinates and location accuracy for each visit.
- Google Maps links for recorded locations.

### Timezone
Timestamps are stored in UTC and displayed in Mauritius
local time using Indian/Mauritius.

### Limitations
- Browser location permission is required.
- Geolocation requires HTTPS or localhost.
- Continuous background location tracking is not implemented.
- Historical records without location data remain unchanged.
- Browser coordinates do not independently verify physical presence.
- Integration with the redesigned Handyman Portal remains pending.

### Testing
- Clock-in and clock-out verified through browser testing.
- Admin visit history visually verified.
- Location validation and access permissions tested.
- Multiple visits and working duration calculations tested.
- All 421 project tests passed.


## Handyman Portal — Report Customer Integration

### Overview

The redesigned Report Customer page is connected to the existing
Complaints backend and database. Simulated complaint records,
localStorage-based submissions and simulated conversations have
been replaced with real server-side functionality.

The original Handyman Portal design, sidebar, topbar and
notification integration are preserved.

No additional database models or migrations are required.

### Functionality

- Displays actual jobs associated with the logged-in handyman.
- Automatically displays related job, customer, service and
  scheduled date when a job is selected.
- Allows handymen to submit complaints against customers.
- Generates complaint references through the existing backend.
- Displays actual complaint history and status.
- Supports individual complaint selection.
- Displays private conversations with administrators.
- Supports replies and additional evidence uploads.
- Displays complaint timelines and resolution outcomes.
- Prevents further replies once a complaint is resolved.
- Updates the last activity timestamp following replies
  and administrator enquiries.
- Displays server-generated success and error messages.

### Complaint Submission

Required fields:
- Related job.
- Concern category.
- Incident date.
- Subject (maximum 120 characters).
- Description.
- Confirmation of information accuracy.

Optional fields:
- Preferred outcome.
- Supporting evidence.

Incident dates cannot be in the future.

The complaint is automatically linked to the selected job,
the logged-in handyman and the corresponding customer.

Invalid submissions retain entered form values and display
server-side validation errors. File attachments must be
selected again after an unsuccessful submission.

### Evidence Handling

Supported file extensions:
- JPG
- JPEG
- PNG
- PDF

Maximum file size: 5 MB per attachment.

The initial complaint form supports file browsing and
drag-and-drop uploads.

One attachment can be submitted with each complaint or reply.
Additional evidence can be provided through subsequent replies
while the complaint remains open.

Evidence is stored using the existing ComplaintEvidence model
and accessed through a permission-protected endpoint.

### Complaint Lifecycle

1. Pending
   - The handyman submits a complaint.
   - A complaint reference and initial timeline record are created.
   - Existing complaint submission signals are triggered.

2. In progress
   - An administrator starts the investigation or sends an enquiry.
   - The handyman can receive private enquiries and submit replies.
   - Status and activity timestamps are updated.

3. Resolved
   - The administrator records the investigation outcome.
   - The resolution outcome and date are displayed.
   - Previous messages and evidence remain accessible.
   - Further replies are rejected by the backend.

### Backend Integration

| URL name | Purpose |
|---|---|
| dashboard:report_customer | Handyman complaint form, history and case details |
| complaints:create | Submit a complaint |
| complaints:detail | Existing complaint detail page |
| complaints:reply | Submit a private response and optional evidence |
| complaints:enquiry | Administrator enquiry |
| complaints:resolution | Administrator status and resolution updates |
| complaints:evidence_file | Permission-protected evidence access |

Handyman portal URL:

`/dashboard/handyman/report-customer/`

Optional query parameters:
- `job`: Preselect an authorised job.
- `complaint`: Display a specific authorised complaint.

The complaint creation and reply forms include
`source=handyman_portal` to redirect users back to the
redesigned portal after submission.

This parameter controls presentation and redirection only.
Authentication and ownership checks remain server-side.

Existing generic complaint endpoints and redirects are preserved.

### Database Integration

The existing models are reused:

- Complaint: Complaint details, parties, status and outcome.
- ComplaintMessage: Private enquiries and responses.
- ComplaintEvidence: Supporting attachments.
- ComplaintLog: Complaint status history.

The existing Job model provides the related service records.

Complaint creation, initial timeline records and associated
evidence database records are saved within a transaction.

### Security and Privacy

- The redesigned portal is restricted to authenticated handymen.
- Handymen can submit complaints only against customers
  associated with their own jobs.
- Users cannot access unrelated complaints.
- Both involved parties may view complaint details and status.
- Private messages are restricted to the relevant party
  and authorised administrators.
- Evidence is accessible to its uploader and authorised
  administrators.
- Internal administrator notes are not exposed to either party.
- Complaint submission and replies require POST and CSRF protection.
- Resolved complaints reject further replies.
- File extension and size restrictions are enforced server-side.

### Modified Files

- `dashboard/views.py`
- `complaints/forms.py`
- `complaints/views.py`
- `complaints/tests.py`
- `templates/dashboard/handyman_report_customer.html`
- `JOBS_COMPLAINTS_README.md`

### Testing

Run the complaint module tests:

    python manage.py test complaints

Run the complete project test suite:

    python manage.py test

Additional verification:

    python manage.py check
    python manage.py makemigrations --check --dry-run
    git diff --check

Automated test coverage includes:

- Complaint creation and database persistence.
- Mandatory field validation.
- Future incident date rejection.
- Unauthorised job and complaint rejection.
- Role-based access restrictions.
- Private message visibility.
- Administrator internal note confidentiality.
- Reply persistence and activity timestamps.
- Evidence upload and storage.
- Invalid file extension rejection.
- Oversized attachment rejection.
- Evidence access restrictions.
- Resolution display and reply restrictions.
- Compatibility with existing complaint endpoints.

### Test Results

Integration testing completed on 8 December 2026:

- Existing complaint tests: 17 passed.
- Additional complaint tests: 15 passed.
- Total complaint tests: 32 passed.
- Complete project test suite: 533 passed.
- Automated test failures: 0.
- Automated test errors: 0.
- Django system check: Passed.
- Migration consistency check: Passed.

### Manual Verification

The following end-to-end workflow was verified:

1. Open the redesigned Handyman Report Customer page.
2. Select an existing job.
3. Submit a complaint with supporting evidence.
4. Confirm the generated reference and complaint history.
5. Open the same complaint in the Administrator Portal.
6. Start the investigation.
7. Send a private enquiry to the handyman.
8. Reply from the Handyman Portal.
9. Confirm receipt in the Administrator Portal.
10. Resolve the complaint with an outcome.
11. Verify the resolution, timeline and reply restrictions.

Temporary complaint records, associated messages, timeline
records, evidence records and identified test notifications
were removed following manual verification.

### Limitations and Future Improvements

- Complaint updates are displayed when the page is refreshed;
  real-time conversation updates are not implemented.
- Only one attachment is supported per submission or reply.
- File extension and size validation do not provide malware
  scanning or full file-content verification.
- Mobile responsiveness has not been manually verified.
- Attachment access was tested automatically, but opening
  attachments in the browser was not manually verified.
- Shared complaint context-building logic could be refactored
  to reduce duplication.
- Concurrent complaint resolution and reply operations could
  benefit from additional transaction locking.

### Complaint Direction and Default Case Selection

Updated following pull request review feedback on 9 December 2026.

The Handyman Report Customer page supports both complaints submitted by the handyman and complaints submitted against the handyman.

#### Updated Behaviour

- Complaints submitted by the handyman are labelled **Filed by you**.
- Complaints submitted against the handyman are labelled **Filed against you**.
- Direction labels appear in both the complaint history and selected case details.
- The latest complaint submitted by the handyman is selected by default.
- If the handyman has not submitted any complaints, no case is automatically opened.
- Incoming complaints remain accessible through explicit selection.
- Invalid complaint submissions follow the same default case selection rules.
- Existing permissions, private communication, evidence handling and resolution restrictions remain unchanged.

#### Regression Testing

Six additional automated tests cover:

1. Complaint direction labels.
2. Default selection of the latest outgoing complaint.
3. Prevention of automatic incoming complaint selection.
4. Explicit incoming complaint selection.
5. Default selection following invalid submissions with mixed complaints.
6. Prevention of incoming complaint selection following invalid submissions.

All 38 complaint tests and the full project test suite passed.

Browser verification confirmed that incoming complaints are correctly labelled, do not open automatically and remain accessible through manual selection with their existing investigation and reply functionality.

No database changes or migrations were required.