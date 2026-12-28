# Settings page (admin)

## What it is

One page where the administrator sets the company details, the logo and the payment values.
Whatever is saved there is used across the whole website and on every PDF, so nobody has to change the code.

**Where:** Admin portal → sidebar → **System** → **Settings** (`/admin-portal/settings/`). Only administrators can open it.

## The three tabs

| Tab | Fields | Where they show |
|---|---|---|
| **Company** | Company name, address, phone, email, support hours | Next to the logo on every page, browser tab titles, copyright lines, PDF footer, Contact page |
| **Logo and PDFs** | Logo (PNG or JPG, up to 2 MB), BRN, VAT number | Logo on every page and PDF; BRN and VAT in every PDF footer. A preview shows the PDF header and footer before saving |
| **Payments** | Bank name, account number, processing fee %, inspection fee, quotation hold amount, quotation validity (days), lowest and highest hourly rate, who confirms the materials | Payment instructions on new invoices, fee on new quotations, new inspection invoices, quotation checks |

Every field is optional. An empty box shows the value in use in grey, and that value keeps being used (the old value from `config/settings.py`, for example a 15% fee or "BRN: Not configured").

## Changing the details

Everything is changed **on the website**: open Settings, type the new details, click **Save settings**. No code change and no restart are needed.

- **Logo:** click **Upload logo** (or **Replace logo**), choose a picture and save. It replaces the temporary logo (the orange square with the white house) in the admin, customer and handyman portals, job pages, login pages, the home page top bar and footer, printed reports and every PDF. Tick **Remove logo** and save to go back to the temporary logo.
- **Old documents:** PDFs are drawn when they are opened, so a new logo, BRN or VAT also shows on older PDFs. The fee %, inspection fee and bank details only apply to **new** quotations and invoices; ones already issued keep their amounts and payment instructions.
- **Inspection fee:** must be more than 0. A MUR 0.00 invoice could never be marked paid, so the inspection could not be confirmed; free inspections would need their own flow.
- **Quotation hold amount:** a Service Quotation with a total above it waits for admin approval ("High amount") before the customer sees it. Leave it empty for no limit.
- **Quotation valid for (days):** a quotation the customer has not answered expires after this many days (14 while the box is empty, `QUOTATION_VALID_DAYS` in `config/settings.py`). Changing it applies to quotations sent afterwards. Expiry needs `python manage.py expire_quotations` to run every day.
- **Lowest and highest hourly rate:** the labour amount divided by the estimated hours must be in this range, or the quotation waits for admin approval ("Hours and price"). Empty boxes mean no limit.
- **An administrator confirms who provides the materials:** on by default (spec v4, step 2.2): a request's first quotation waits until an administrator confirms the customer's answer, and again after another handyman takes over. Additional material quotations are not held for it. When it is off, the customer's answer stands.

## Test details (demo only)

A small command fills the page with **test details**, so the logo, PDFs, footer and Contact page can be checked during development and demos:

```
python manage.py seed_settings           fill the test details
python manage.py seed_settings --logo    also upload the home logo (orange house)
python manage.py seed_settings --clear   remove the test details (and the test logo) again
python manage.py seed_settings --force   fill them even over details already saved on the page
```

- It is **only for testing and demos**. Every value is marked "(test)" or uses a `.test` email (for example `BRN: C00000000 (test)`, `Test Bank`).
- It **never replaces details already saved** on the page: it stops and lists them, unless `--force` is given. `--clear` only removes values that are still the test ones (and the test logo), so real details stay.
- It does **not** touch the processing fee %, inspection fee or hold amount, because the team has not decided them yet (Feature Specification v4, "Open decisions").
- When the real details are known, type them in **on the Settings page** (or run `--clear` first to empty the test details).

## Not on this page

- **Price range for each service:** set per service on **Services** (add or edit a service), as before.
- **Subscription plans and prices:** part of the separate subscription plan editor task.

## For developers

- **In a template:** `{{ site.company_name }}`, `{{ site.logo_url }}` (empty when no logo is uploaded), `{{ site.email }}`, `{{ site.phone }}`, `{{ site.support_hours }}`. Available on every page.
- **In Python:** `from site_settings.values import current`, then `current().brn`, `current().processing_fee_percent`, `current().bank_name` and so on. Empty fields already fall back to `config/settings.py`.
- **Logo in a header:** `{% if site.logo_url %}{% include "site_settings/_logo_img.html" %}{% else %}`*the house icon*`{% endif %}` inside the existing logo box.
- **Tab titles:** `base.html` and `handyman_base.html` replace the word "HandyConnect" with the company name, so page titles need no change.

### Files

| File | What it does |
|---|---|
| `site_settings/models.py` | `SiteSettings`: one row with all the fields |
| `site_settings/values.py` | `current()`: the values in use, with the fallbacks |
| `site_settings/forms.py`, `views.py`, `urls.py` | The page, its checks and saving |
| `site_settings/context.py` | Makes `{{ site }}` available in every template |
| `site_settings/templatetags/site_brand.py` | Puts the company name in the browser tab titles |
| `site_settings/management/commands/seed_settings.py` | Test details command (demo only) |
| `site_settings/tests.py` | Tests for the page, the logo, PDFs and payment values |
| `templates/site_settings/` | The page, one field, and the shared logo picture |
| `static/site_settings/` | Page CSS and JS, and the temporary logo as a picture (for PDFs) |
