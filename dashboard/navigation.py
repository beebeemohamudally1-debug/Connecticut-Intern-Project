"""The back link at the top of every customer and handyman page (templates/_back_link.html).

The link always has a working address: the parent page from PARENTS, or the portal's home page for a page that
is not listed. So a new page gets a back link without doing anything; add it to PARENTS to send it somewhere
better. static/js/back_link.js then returns to the page the user really came from, when there is one.
The two home pages have no back link.
"""
from django.urls import NoReverseMatch, reverse

HOME = {
    'customer': ('dashboard:customer_dashboard', 'Services'),
    'handyman': ('dashboard:handyman_dashboard', 'Dashboard'),
}

_REQUESTS = ('customer_portal:requests', 'Requests')
_QUOTATIONS = ('payments:my_quotations', 'Quotations')
_PAYMENTS = ('payments:payment_history', 'Payments')
_INVOICES = ('payments:my_invoices', 'Invoices')
_FEEDBACK = ('reviews:my_reviews', 'Private feedback')
_JOBS = ('jobs:list', 'Jobs')
_COMPLAINTS = ('complaints:list', 'Complaints')
_HELP = ('helpdesk:list', 'Help Centre')
_MY_QUOTES = ('payments:my_estimates', 'My quotations')
_MATERIALS = ('payments:my_materials', 'My materials')
_EARNINGS = ('payments:my_earnings', 'Earnings')
_BILLING = ('payments:my_subscription', 'Billing')

# page -> (parent page, its name)
PARENTS = {
    # customer
    'customer_portal:new_request': _REQUESTS,
    'customer_portal:request_submitted': _REQUESTS,
    'bookings:my_requests': _REQUESTS,
    'bookings:create_request': _REQUESTS,
    'bookings:cancel_request': _REQUESTS,
    'payments:quotation_detail': _QUOTATIONS,
    'payments:my_invoices': _PAYMENTS,
    'payments:invoice_detail': _INVOICES,
    'payments:receipt_detail': _INVOICES,
    'payments:refund_detail': _PAYMENTS,
    'reviews:submit_review': _FEEDBACK,
    # handyman
    'payments:estimate_submit': _MY_QUOTES,
    'payments:estimate_resubmit': _MY_QUOTES,
    'payments:handyman_quotation_detail': _MY_QUOTES,
    'payments:handyman_quotation_revise': _MY_QUOTES,
    'payments:material_request_submit': _MATERIALS,
    'payments:material_request_resubmit': _MATERIALS,
    'payments:receipt_upload': _MATERIALS,
    'payments:higher_cost_send': _MATERIALS,
    'payments:higher_cost_revise': _MATERIALS,
    'payments:payout_detail': _EARNINGS,
    'payments:batch_detail': _EARNINGS,
    'payments:bank_details': _EARNINGS,
    'payments:subscription_receipt': _BILLING,
    'bookings:withdraw': ('dashboard:assigned_jobs', 'Assigned Jobs'),
    'dashboard:report_customer': _HELP,
    'dashboard:skill_request': ('dashboard:handyman_profile', 'My Profile'),      # shown again when it has errors
    # both
    'jobs:detail': _JOBS,
    'complaints:detail': _COMPLAINTS,
    'complaints:create': _COMPLAINTS,
    'helpdesk:new': _HELP,
    'helpdesk:detail': _HELP,
    'archive:detail': ('archive:list', 'Archive'),
}

# Pages that are only a form. Nobody is sent back to one: after sending it, Back skips it.
FORMS = {
    'customer_portal:new_request', 'bookings:create_request', 'bookings:cancel_request', 'reviews:submit_review', 'complaints:create',
    'helpdesk:new', 'payments:estimate_submit', 'payments:estimate_resubmit', 'payments:handyman_quotation_revise',
    'payments:material_request_submit', 'payments:material_request_resubmit', 'payments:receipt_upload',
    'payments:higher_cost_send', 'payments:higher_cost_revise', 'payments:bank_details', 'dashboard:skill_request',
    'bookings:withdraw',
}


def back_link(request):
    """Context processor: `back_link` = {'url', 'label', 'form'} on a customer or handyman page, else absent."""
    user = getattr(request, 'user', None)
    match = getattr(request, 'resolver_match', None)
    if user is None or match is None or not user.is_authenticated:
        return {}
    home = HOME.get(getattr(user, 'role', ''))
    if home is None or match.view_name == home[0]:
        return {}
    name, label = PARENTS.get(match.view_name, home)
    try:
        url = reverse(name)
    except NoReverseMatch:              # never let the back link break a page
        return {}
    return {'back_link': {'url': url, 'label': label, 'form': match.view_name in FORMS}}
