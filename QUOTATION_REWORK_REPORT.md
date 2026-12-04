# Quotation rework report

Task 2 (automated quotations): one quotation with labour, materials and fee, sent straight to the
customer. Steps 1 to 7 are done (step 7: the final material quotation is sent automatically). Quotation
checks and holds for the administrator are planned for later.

## The new flow

1. The handyman accepts a request. It shows under **Waiting for your quotation** on **My Quotations**.
2. The handyman fills in one quotation: labour (work to be done, parts or areas involved, amount), material
   rows if they provide the materials (item, quantity, unit price; at cost) and an optional note.
3. The system adds the **processing fee to labour only** (15%), saves labour, material and fee lines, and
   **sends it straight to the customer**, who is notified.
4. The customer **approves**, **declines** or **asks for changes**. The handyman is notified.
5. Changes asked: the handyman edits and resends. This makes a **new version**; the old one is kept as
   "Replaced" and everyone can still open it.
6. Approved: that version is the agreed record. Payment Status, the job invoice and scheduling read it.
7. Materials: the handyman buys them, uploads each receipt on **My Materials**, then clicks
   **All receipts uploaded**. After that only a replacement for a rejected receipt can be uploaded.
8. The administrator approves or rejects each receipt on Payment Status.
9. Once no receipt is waiting (and no rejected one is still to be replaced), the system sends the
   **Final Material Quotation**: the actual cost, one line per approved receipt. It is always sent, even
   when the cost is the same. The customer and the handyman are notified; the customer only reads it.
10. Issue Invoice opens. The invoice is labour + fee + the actual material cost, paid before the work
    starts. Then the appointment is scheduled. Jobs without materials skip steps 7 to 9.
11. The administrator sees every quotation (view only) and can cancel one. There is nothing to prepare,
    send or notify.

Requests that started the earlier way (estimate reviewed by the administrator) still finish that way, so
nothing in progress breaks. The demo data no longer uses the earlier way; its pages (Earlier estimates,
Prepare and Revise Quotation, material request review) are kept for now and can be removed in a later step.

# Step 1: how a quotation is stored

| File | Change |
| --- | --- |
| `payments/models.py` | Labour estimate: `work_to_do` and `parts_or_areas` (no hours). Quotation: type `service`, labour, fee and materials amounts, fee %, handyman note, sent date, link to the earlier version, status `replaced`. New `QuotationLine` model. `processing_fee_percent()`. |
| `payments/migrations/0007_service_quotation_lines.py` | Adds the new fields and the lines table. |
| `payments/migrations/0008_fill_quotation_lines.py` | Gives every existing quotation its lines and amounts. |
| `payments/admin.py` | Lines show inside a quotation in Django admin. |

- `total_amount` = `labour_amount` + `fee_amount` + `materials_amount`.
- The fee comes from `PROCESSING_FEE_PERCENT` in `config/settings.py` (15% if not set) until the
  Settings page exists.
- Older labour and material quotations are **not merged** (payments, invoices and receipts are tied to
  each one). Migration 0008 gives them lines so they display the same way: labour + fee lines, or one
  material line.

# Step 2: the rules

New file `payments/quotations.py`:

- `submit_service_quotation`: checks the handyman accepted the request, the labour fields are filled, the
  amount is above 0 and each material row has an item, a quantity above 0 and a price; adds the fee;
  creates the lines; sends it; notifies the customer.
- `revise_service_quotation`: only by the same handyman, only after the customer asked for changes; marks
  the old version "Replaced" and sends the new one.
- `notify_handyman_answer`: tells the handyman when the customer approves, declines or asks for changes.
- One live Service Quotation per request. A request started the earlier way cannot get one.
- Material lines keep one material purchase record in step, so the handyman can still upload receipts once
  the quotation is approved.
- `fill_missing_lines`: gives lines to quotations still made the earlier way (used by `seed_demo`).

# Step 3: handyman pages

| Page | URL | Template |
| --- | --- | --- |
| My Quotations (waiting list, sent quotations, earlier estimates) | `/payments/handyman/estimates/` | `payments/my_estimates.html` |
| New quotation | `/payments/handyman/estimates/new/<request_id>/` | `payments/handyman_quotation_form.html` (new) |
| Quotation details (lines, totals, versions) | `/payments/handyman/quotations/<id>/` | `payments/handyman_quotation_detail.html` (new) |
| Edit and resend | `/payments/handyman/quotations/<id>/revise/` | `payments/handyman_quotation_form.html` |

- The form adds and removes material rows and shows what the customer will see (labour, fee, materials,
  total) while typing. The server works the totals out again when saving.
- The URL names `my_estimates` and `estimate_submit` are kept, so existing links still work.
- New files: `static/payments/css/handyman_quotations.css`, `static/payments/js/handyman_quotation_form.js`,
  `templates/payments/_handyman_quote_pill.html`.

# Step 4: customer page

- `payments/quotation_detail.html` shows each line with its type, then labour, fee (with %) and materials,
  the total, the handyman's note, and the other versions. An older version says it was replaced and links
  to the latest. "Your handyman will send a new version" after asking for changes.
- `payments/my_quotations.html` hides replaced versions and shows the version number.

# Step 5: admin pages

- **Service Quotations** (sidebar) now opens the **Quotations** tab. The old Labour estimates tab is
  **Earlier estimates** and lists only estimates from the earlier process.
- New view-only **Service Quotation Details** (`payments/quotation_admin_service.html`,
  `static/payments/css/quotation_admin_service.css`): lines, fee, totals, customer response, receipts and
  versions, with **View Payment Status** once approved and **Cancel**.
- Prepare Quotation, Revise and Send are refused for a request with a Service Quotation.
- **Material Quotations**: the overview and Quotations tab show only the materials part of a Service
  Quotation.
- **Payment Status**: reads the one quotation; receipts are checked against its materials part.

# Step 6: everything that reads quotations

- `payments/models.py`: `invoice_quotations` and `Invoice.issue_job` bill the one quotation (labour + fee
  as labour, materials as materials).
- `bookings/services.py`: the "accepted and paid before scheduling" check counts the Service Quotation.
- `bookings/views.py`: Service Requests **Next Action** follows the Service Quotation.
- `seed_demo`: all demo quotations now use the current system. Same accounts, the same request names
  and the same jobs, appointments, reviews and reports; each request's old labour and material quotations
  are replaced by one Service Quotation at the same stage (waiting for the quotation, sent, changes asked,
  revised to version 2, approved with or without materials, receipts uploaded, paid, declined, cancelled).
  The printed links point to the new pages.

# Step 7: final material quotation (automatic)

Spec 5.7 and 5.7a, AD2 and "Fewer admin steps": the **Send Final Material Quotation** demo button is gone;
the system sends it.

| File | Change |
| --- | --- |
| `payments/models.py` | Quotation type `final` ("Final material quotation") with a link to its Service Quotation (`based_on`). The customer cannot accept, decline or ask for changes on it. `amount_due`: labour + fee + the actual material cost once the final quotation is sent. Material record: `receipts_done_at` and the upload rules (`upload_issue`, `replacements_needed`). `invoice_amounts`; `Invoice.issue_job` refuses to bill materials before the final quotation and bills the actual cost. |
| `payments/migrations/0009_final_material_quotation.py` | Adds the two fields and the new type. |
| `payments/quotations.py` | `receipts_done` (the handyman's button; tells the administrators), `final_waiting_for`, `send_final_if_ready` (creates and sends it, notifies the customer and the handyman). |
| `payments/views.py`, `payments/urls.py` | Approve / Reject a receipt then checks for the final quotation. New `receipts_done` URL. Upload refused once finished (except replacements). Customer page context for the final quotation. Issue Invoice shows labour + fee and the actual material cost. |
| `accounts/admin_payments.py`, `admin_payment_status.html`, `admin_payment_status.js`, `.css` | Demo button, pop-up and demo script removed. Checklist: **Final material quotation sent**. Quotations table: a Final material quotation row. Owed = labour + fee + actual cost. |
| `my_materials.html` | **All receipts uploaded** button, and the final quotation once sent. |
| `my_quotations.html`, `quotation_detail.html` | The customer sees it as **For your information**: quoted vs actual material cost, the lines, and the invoice total. The Service Quotation links to it. |
| `quotation_admin_service.html`, `admin_issue_invoice.html` | Show the final quotation and the actual cost. |
| `seed_demo` | Garden fence repair: one receipt to approve (approve it to see the final quotation sent). Bathroom tap replacement: final sent, ready to invoice (same cost). Paid jobs: final sent, then a job invoice paid by bank transfer and cleared (with its receipt). Gate repair: no receipts yet. |

Differences from the spec (agreed): the handyman's **All receipts uploaded** button is the trigger instead
of the Job Completion page, because the customer pays the actual cost **before** the work starts. So there is
no refund or credit for unused money.

# Small fixes

- Material quantities must be whole numbers (1 or more), on the form and on the server.
- My Materials: new wording, "Quoted (MUR)" and "Quotation" columns, Upload receipt hidden once paid.

# Files changed in other teams' areas (please let them know)

| File | Team | Change |
| --- | --- | --- |
| `bookings/services.py` | Customer | Readiness check counts the Service Quotation (3 lines). |
| `bookings/views.py` | Customer | Next Action follows the Service Quotation (4 lines). |
| `templates/dashboard/handyman_base.html` | Handyman | Sidebar label "My Quotations" and active state for the new pages (1 line). |

# Tests and checks

- Full suite: **437 tests, all passing** (408 existing, 22 in `payments/test_service_quotation.py` and 7 in
  `payments/test_final_material_quotation.py`). Three older tests were updated for the new behaviour
  (`test_views.py`, `test_invoicing.py`).
- `makemigrations --check`: no missing migrations.
- Checked in a browser as handyman (list, new quotation, details, edit and resend, phone size),
  customer (latest and older version) and admin (list, details, Material Quotations, Payment Status).
- Step 7 in a browser: admin approved the last receipt (final sent, Issue Invoice opened: 3,450 + 3,100 =
  6,550); handyman uploaded a receipt and clicked All receipts uploaded, admin approved it (final MUR 880);
  customer list and final quotation page, also at phone size.

# How to try it

1. Copy the files into the project, then run `python manage.py migrate`.
2. Run `python manage.py seed_demo --reset`.
3. Log in as `demo_marcus` (handyman) and open **My Quotations**; as `demo_aisha` (customer) open
   **Quotations**; as the admin open **Service Quotations**.
4. Final material quotation: open the Payment Status link printed by `seed_demo` and approve the last
   receipt, then log in as `demo_david` and open **Quotations**. Or, as `demo_marcus`, upload a receipt for
   Gate repair on **My Materials**, click **All receipts uploaded**, then approve it as the admin.

# Not done yet

- **Checks and holds** (price, missing details, too short), admin approve or reject of held quotations, and
  the validity date with expiry: planned for later. The model has room for them.
- Admin confirming who provides the materials, customer-provided materials and extra materials during the
  job (task 6). The additional quotation for higher material costs (spec 5.5a, 5.9 to 5.13).
- If a rejected receipt cannot be replaced (for example it was a mistake), the final quotation waits: there
  is no "skip" yet. Quotation PDFs (task 4). Invoice issued automatically on approval (task 3).
- The dashboard's quotation count also counts replaced versions.
- Times on the pages follow the project time zone, which is set to UTC.
