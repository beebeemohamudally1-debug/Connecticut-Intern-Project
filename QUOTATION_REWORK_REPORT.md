# Quotation rework report

Task 2 (automated quotations): one quotation with labour, materials and fee, sent straight to the
customer unless a check holds it for the administrator. Steps 1 to 8 are done (step 7: the final material
quotation is sent automatically; step 8: the quotation checks).

## The new flow

1. The handyman accepts a request. It shows under **Waiting for your quotation** on **My Quotations**.
2. The handyman fills in one quotation: labour (work to be done, parts or areas involved, amount), material
   rows if they provide the materials (item, quantity, unit price; at cost) and an optional note.
3. The system adds the **processing fee to labour only** (15%), saves labour, material and fee lines, and
   runs the **quotation checks**. If they pass, it is **sent straight to the customer**, who is notified.
   If one fails, it is **held**: the administrators are notified and the customer sees nothing yet. The
   administrator **approves** it (sent to the customer) or **returns** it to the handyman with a reason;
   the handyman edits and resends, and the checks run again.
4. The customer **approves**, **declines** or **asks for changes**. The handyman is notified.
5. Changes asked: the handyman edits and resends. This makes a **new version** (checked again); the old one
   is kept as "Replaced" and everyone can still open it.
6. Approved: that version is the agreed record. Payment Status, the job invoice and scheduling read it.
7. Materials: the handyman checks the prices **before buying anything**. If they are higher than the
   quotation, they click **Materials cost more** on **My Materials** and send the new prices with a reason,
   instead of buying. The customer approves (the new amount is used, and an invoice for the difference is
   issued, paid before the extra is bought), asks for changes (the handyman sends a new version, or withdraws
   it) or declines (nothing extra is bought; the request is **cancelled** only if nothing is paid yet).
   Receipt uploads wait for the answer and the payment. Then the handyman buys, uploads each receipt, and clicks
   **All receipts uploaded**. After that only a replacement for a rejected receipt can be uploaded.
8. The administrator approves or rejects each receipt on Payment Status.
9. Once no receipt is waiting (and no rejected one is still to be replaced), the system sends the
   **Final Material Quotation**: the actual cost, one line per approved receipt. It is always sent, even
   when the cost is the same. The customer and the handyman are notified; the customer only reads it.
   If the receipts come to more than the customer approved (the handyman bought without asking), the
   customer pays only the approved amount.
10. The job invoice is issued by the system as soon as the customer approves the quotation (spec 3.1). It is
    labour + fee + the materials as quoted, and its amounts are locked. The customer pays it by bank transfer
    before the work starts. The handyman buys the materials only after the payment is confirmed. After the
    final material quotation, any unused amount is recorded as a refund (spec 5.7a). Then the appointment is
    scheduled. Jobs without materials skip steps 7 to 9.
11. The administrator sees every quotation and can cancel one. The only decision is on held quotations;
    there is nothing to prepare, send or notify.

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
of the Job Completion page. The customer pays the quoted materials on the job invoice when they approve the
quotation (spec 3.1), before anything is bought, so the final material quotation shows the actual cost and
**any unused amount is recorded as a pending refund** (spec 5.7a), which the administrator completes (or
turns into a credit) on Refunds and credits. Requests that were invoiced the earlier way (after the final
material quotation) are unchanged.

# Step 8: quotation checks

Spec 2.5, 2.5a, 2.9 and "Quotation checks". Before a quotation (or a new version) reaches the customer, the
system checks it. A quotation that fails is held for the administrator.

| Check | Held when | Set where |
| --- | --- | --- |
| Price | The total is outside the usual price range of the service the handyman chose | Manage Services (Add / Edit Service: "Usual Price From / To"); empty means not checked |
| Missing details | Work to be done, or parts or areas, is empty | Always on |
| Too short | The work to be done has fewer than 5 words | `QUOTATION_MIN_WORDS` in `settings.py` (default 5) |
| Does not match | The description shares no word with the request's category, its services, the chosen service or their keywords | Manage Services ("Keywords"); skipped when the category is not one of the admin's categories |

Hours against price is left out (hours were scrapped). The ranges are empty until the team sets them (the
spec says not to guess them); the demo gives every catalogue service rough example ranges and keywords,
only when they are empty.

| File | Change |
| --- | --- |
| `services/models.py`, `services/migrations/0004_service_price_range.py` | Service: `price_min`, `price_max`, `keywords`. |
| `accounts/admin_service_forms.py`, `templates/services/add_service.html`, `edit_service.html`, `view_service.html` | Manage Services: the usual price range and keywords (lowest must be below highest). |
| `payments/models.py`, `payments/migrations/0010_quotation_checks.py` | Quotation: statuses `held` and `returned`, the chosen `service`, `hold_reasons`, `checked_by`, `checked_at`, `admin_note`. A held quotation can be sent. |
| `payments/quotations.py` | `check_quotation`, `services_for`, `approve_held`, `return_held`; submit and resend run the checks; notifications. |
| `payments/forms.py`, `payments/views.py`, `payments/urls.py` | Handyman form: **Service** list (the request's category, else all services). Messages "sent" or "checked by the administrator". New `quotation_check` view (Approve / Return). The customer never sees held, returned or never-sent versions. |
| `templates/payments/quotation_list.html` | "Held for your check" number card and filter; Held and Returned labels. |
| `templates/payments/quotation_admin_service.html`, `static/payments/css/quotation_admin_service.css` | Held box with the reasons, **Approve and Send** and **Return to Handyman** (reason pop-up); returned box; the chosen service and its range. |
| `templates/payments/handyman_quotation_detail.html`, `handyman_quotation_form.html`, `_handyman_quote_pill.html`, `my_estimates.html`, `static/payments/css/handyman_quotations.css` | Handyman: "Being checked" with the reasons; "Returned by the admin" with the reason and **Edit and Resend**. |
| `templates/payments/quotation_detail.html` | Customer: "Your handyman is preparing a new version" when the newer version is not sent yet. |
| `bookings/views.py` | Service Requests Next Action: "Quote held: Review Quotation", "Quote returned". |
| `customer_portal/views.py` | Customer requests list: "Being prepared" instead of a held or returned quotation; the final material quotation no longer shows as the request's quotation. |
| `dashboard/services.py` | Admin dashboard task: "Quotations Held for Your Check". |
| `seed_demo` | One held quotation per reason (price, too short, does not match) and one returned. |

# Step 9: higher material cost (before buying)

Spec 5.5a ("the handyman sends a quotation for the difference; the customer approves before the extra is
bought"). Before, a final material quotation above the estimate was simply charged to the customer.

| Case | What happens |
| --- | --- |
| Same or lower cost | Nothing changes: the handyman buys, and the customer pays the actual cost. |
| Higher, before buying | The handyman sends the new prices and a reason (no fee). Receipt uploads wait. The customer **approves** (the new amount is used), **asks for changes** (the handyman sends a new version or withdraws it) or **declines** (the request and its quotation are cancelled; the handyman and the administrators are told). |
| Bought more without asking | The final material quotation charges only the approved amount; the receipts total is still shown. My Materials warns the handyman as soon as the receipts go over. |

The administrator has nothing to do: the higher cost shows on the Service Quotation details, Payment Status
and the Service Requests Next Action.

Differences from the spec (agreed): it happens **before the job** (the materials are bought before the work
starts). When the customer approves, the system issues **an invoice for the difference** (ADD-...), as the
spec says (5.5a, 5.12): the handyman buys the extra materials only after the administrator confirms that
payment, and the unused-materials refund counts both payments. A decline **cancels the request and its unpaid
invoices** when nothing has been paid; once the job invoice has money on it, a decline keeps the job open and
the administrator decides. It can be sent only before any receipt is uploaded, and only once approved (a new
version replaces one the customer asked to change).

| File | Change |
| --- | --- |
| `payments/models.py`, `payments/migrations/0011_higher_material_cost.py` | Quotation type `extra` ("Higher material cost") linked to its Service Quotation (`extra_for`): `total_amount` is the difference, `materials_amount` the new total. Paid with its Service Quotation. Receipt uploads wait while one is unanswered. Payment state ignores it. |
| `payments/quotations.py` | `approved_materials`, `higher_cost_issue`, `send_higher_cost`, `withdraw_higher_cost`, `answer_higher_cost` (decline cancels the request), notifications. The final material quotation waits for the answer and charges at most the approved amount. |
| `payments/views.py`, `payments/urls.py` | Handyman: send, edit and resend, withdraw. Customer: approve, ask for changes, decline. Admin details: the higher cost opens its Service Quotation. |
| `templates/payments/handyman_higher_cost_form.html`, `static/payments/js/handyman_quotation_form.js` | New form: the material rows with the new prices, the reason, and "More to approve" (the row script is shared). |
| `templates/payments/my_materials.html`, `static/payments/css/handyman_quotations.css` | Approved amount (and the quoted one when raised), the higher cost status, **Materials cost more**, **Edit and resend**, **Withdraw**, and the over-the-approved-amount warning. |
| `templates/payments/quotation_detail.html`, `my_quotations.html` | Customer page for the higher cost (approve, ask for changes, decline and cancel); the service quotation links to it; the final quotation explains an approved or capped amount. |
| `templates/payments/quotation_admin_service.html`, `static/payments/css/quotation_admin_service.css` | "Higher Material Cost" table (every version, reason, customer's note). |
| `accounts/admin_payments.py` | Payment Status: higher cost row, "waiting for the customer" in the checklist, approved material amount. |
| `bookings/views.py`, `customer_portal/views.py` | Next Action "Higher cost sent"; customer requests list "Review higher cost". |
| `dashboard/handyman_work.py` | Job pages hide Upload receipt when the upload rules say no. |
| `seed_demo` | Three tap replacements: higher cost waiting (demo_aisha), approved (demo_priya), declined (demo_david). |

# Small fixes

- Material quantities must be whole numbers (1 or more), on the form and on the server.
- My Materials: new wording, "Quoted (MUR)" and "Quotation" columns, Upload receipt hidden once paid.

# Files changed in other teams' areas (please let them know)

| File | Team | Change |
| --- | --- | --- |
| `bookings/services.py` | Customer | Readiness check counts the Service Quotation (3 lines). |
| `bookings/views.py` | Customer | Next Action follows the Service Quotation (4 lines). |
| `templates/dashboard/handyman_base.html` | Handyman | Sidebar label "My Quotations" and active state for the new pages (1 line). |
| `customer_portal/views.py` | Customer | Requests list hides held and returned quotations (step 8, 5 lines). |
| `dashboard/services.py` | Admin dashboard | "Quotations Held for Your Check" task (step 8). |
| `services/models.py`, Manage Services files | Admin (services) | Usual price range and keywords on each service (step 8). |
| `dashboard/handyman_work.py` | Handyman | `can_upload_receipt` also follows the Service Quotation upload rules (step 9, 2 lines). |
| `customer_portal/views.py`, `bookings/views.py` | Customer | "Review higher cost" and "Higher cost sent" (step 9). |

# Tests and checks

- Full suite: **482 tests, all passing** (including 22 in `payments/test_service_quotation.py`, 7 in
  `payments/test_final_material_quotation.py`, 16 in `payments/test_quotation_checks.py` and 14 in
  `payments/test_higher_material_cost.py`). Step 7's tests now use receipts below the quotation, since a
  higher amount is capped. Older tests were
  updated for the new behaviour (`test_views.py`, `test_invoicing.py`, and longer descriptions plus the
  Service choice in `test_service_quotation.py`).
- `makemigrations --check`: no missing migrations.
- Checked in a browser as handyman (list, new quotation, details, edit and resend, phone size),
  customer (latest and older version) and admin (list, details, Material Quotations, Payment Status).
- Step 7 in a browser: admin approved the last receipt (final sent, Issue Invoice opened: 3,450 + 3,100 =
  6,550); handyman uploaded a receipt and clicked All receipts uploaded, admin approved it (final MUR 880);
  customer list and final quotation page, also at phone size.
- Step 8 in a browser: admin list (Held card and labels), held details, Approve and Send, Return with a
  reason; handyman returned page, edit form with the reason and Service list, resend (sent); customer
  requests list ("Being prepared"), held quotation not found for the customer; Add, Edit and View Service;
  admin dashboard task.
- Step 9 in a browser: handyman My Materials, Materials cost more form (preview), sent; customer requests
  list ("Review higher cost"), service quotation notice, higher cost page, ask for changes; handyman edit and
  resend (version 2); customer approve with the confirm pop-up; declined page (request cancelled); admin
  Service Quotation details, Payment Status and Next Action; handyman withdraw; phone size.

# How to try it

1. Copy the files into the project, then run `python manage.py migrate`.
2. Run `python manage.py seed_demo --reset`.
3. Log in as `demo_marcus` (handyman) and open **My Quotations**; as `demo_aisha` (customer) open
   **Quotations**; as the admin open **Service Quotations**.
4. Final material quotation: open the Payment Status link printed by `seed_demo` and approve the last
   receipt, then log in as `demo_david` and open **Quotations**. Or, as `demo_marcus`, upload a receipt for
   Gate repair on **My Materials**, click **All receipts uploaded**, then approve it as the admin.
5. Quotation checks: open the links printed under "Quotation checks" by `seed_demo` (price, too short,
   does not match, returned). Approve one, return another; then log in as the handyman (`demo_marcus` or
   `demo_alex`) and edit and resend it. Change a service's range on **Services → Edit** to see it used.
6. Higher material cost: open the links printed under "Higher material cost" by `seed_demo`. As `demo_aisha`
   approve, ask for changes or decline; as `demo_marcus` open **My Materials** to send one (any approved
   quotation with no receipts yet), edit and resend, or withdraw.

# Not done yet

- The validity date and expiry of quotations (spec 2.10): waiting for the team to decide how long.
- The usual price ranges and keywords for every service: for the team to set on Manage Services.
- Admin confirming who provides the materials, customer-provided materials and extra materials during the
  job (task 6, spec 5.9 to 5.13).
- If a rejected receipt cannot be replaced (for example it was a mistake), the final quotation waits: there
  is no "skip" yet. Quotation PDFs (task 4).
- The dashboard's quotation count also counts replaced versions.
- The minimum number of words lives in `settings.py` until a Settings page exists.
