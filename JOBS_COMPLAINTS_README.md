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