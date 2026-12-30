"""Public information pages: Terms, Privacy, Help, About, Contact, Trust & safety, Accessibility, Pro resources.

Every page is rendered by one template (accounts/public_page.html) from the dictionaries below, so adding or
editing a page means editing text here, not markup.

PLACEHOLDERS: the Terms and Privacy pages are screens only. Their sections carry no real legal text yet; the
wording must be supplied by whoever owns HandyConnect's policies. Contact details on the Contact page are
placeholders for the same reason. Search for `placeholder` to find them.

Block types used in a section's "blocks" list:
  {"p": "paragraph"}  {"ul": ["item", ...]}  {"steps": [("Title", "text"), ...]}
  {"placeholder": "what goes here"}   a clearly marked empty slot for text still to be written
  {"faq": [("Question", "Answer"), ...]}
"""
from django.shortcuts import render
from django.urls import reverse_lazy

from services.models import Service, ServiceArea, ServiceCategory
from services.views import _approved_professionals

PLACEHOLDER_NOTE = (
    "This page is a placeholder. The final wording will be added once it has been written and approved. "
    "Nothing on this page is binding yet."
)

PAGES = {
    "terms": {
        "title": "Terms and Conditions",
        "eyebrow": "Legal",
        "intro": "The rules for using HandyConnect as a customer or a service provider.",
        "icon": "file-text",
        "placeholder": True,
        "notice_title": "Placeholder: Terms and Conditions",
        "notice": PLACEHOLDER_NOTE,
        "updated": "Not yet published",
        "sister": ("privacy", "Read the Privacy Policy"),
        "sections": [
            ("about", "About these terms", [{"placeholder": "Who the terms apply to and what accepting them means."}]),
            ("accounts", "Accounts and eligibility", [{"placeholder": "Who may register, account security and accurate information."}]),
            ("customers", "Using HandyConnect as a customer", [{"placeholder": "Requesting services, quotations, offline payment and confirmation of sessions."}]),
            ("providers", "Using HandyConnect as a service provider", [{"placeholder": "Verification, paid listings, assignments and conduct on jobs."}]),
            ("payments", "Quotations, payments and fees", [{"placeholder": "How quotations, offline payments, listing fees and penalties work."}]),
            ("conduct", "Conduct, complaints and suspension", [{"placeholder": "Expected behaviour, how complaints are handled and when accounts may be suspended."}]),
            ("liability", "Liability and disclaimers", [{"placeholder": "Limits of responsibility for work carried out by service providers."}]),
            ("changes", "Changes to these terms", [{"placeholder": "How changes are announced and when they take effect."}]),
            ("contact", "Contact", [{"placeholder": "Where to send questions about these terms."}]),
        ],
    },
    "privacy": {
        "title": "Privacy Policy",
        "eyebrow": "Legal",
        "intro": "How HandyConnect collects, uses and protects personal information.",
        "icon": "lock",
        "placeholder": True,
        "notice_title": "Placeholder: Privacy Policy",
        "notice": PLACEHOLDER_NOTE,
        "updated": "Not yet published",
        "sister": ("terms", "Read the Terms and Conditions"),
        "sections": [
            ("overview", "Overview", [{"placeholder": "Who is responsible for personal information and what this policy covers."}]),
            ("collect", "Information we collect", [{"placeholder": "Account details, service requests, verification documents, messages and payment records."}]),
            ("use", "How we use information", [{"placeholder": "Providing the service, verification, support and legal obligations."}]),
            ("sharing", "Who sees your information", [{"placeholder": "What is shared with an assigned service provider and what stays with the service team."}]),
            ("documents", "Verification documents", [{"placeholder": "How ID photos, BRN documents and certificates are stored, who can view them and how long they are kept."}]),
            ("retention", "Keeping and deleting information", [{"placeholder": "Retention periods and how to ask for information to be removed."}]),
            ("rights", "Your choices and rights", [{"placeholder": "Access, correction, deletion and complaints."}]),
            ("security", "Security", [{"placeholder": "The measures that protect accounts and stored information."}]),
            ("changes", "Changes to this policy", [{"placeholder": "How changes are announced."}]),
            ("contact", "Contact", [{"placeholder": "Where to send privacy questions."}]),
        ],
    },
    "help-center": {
        "title": "Help center",
        "eyebrow": "Support",
        "intro": "Quick answers about requesting a service, quotations, payment and your account.",
        "icon": "messages",
        "sections": [
            ("customers", "For customers", [{"faq": [
                ("How do I request a service?",
                 "Create a free customer account, then describe the job, add a photo if it helps and choose a preferred morning or afternoon session."),
                ("What does a service cost?",
                 "After reviewing your request, the service team sends a fixed quotation in MUR that sets out the included work. You can accept or decline it before paying anything."),
                ("How do I pay?",
                 "Payment is made offline. Once the service team has verified your full payment, they confirm your session."),
                ("Can I follow my job?",
                 "Yes. Signed-in customers can track requests, appointments and notifications from their account."),
                ("What if something goes wrong?",
                 "After a job you can send private feedback or raise a complaint. Complaints have their own private thread so an administrator can help resolve them."),
            ]}]),
            ("providers", "For service providers", [{"faq": [
                ("How do I join as a professional?",
                 "Choose “Become a pro”, create your account and upload an ID card photo, a BRN document and at least one certificate. An administrator reviews your documents."),
                ("Is there a cost to join?",
                 "Customer accounts are free. Provider listings are paid; the details are confirmed during registration."),
                ("How will I know when I am approved?",
                 "Sign in at any time to see the status of your application. If something needs fixing, the reason is shown there."),
                ("What can customers see about me?",
                 "Only authorised information is shared with the handyman assigned to a confirmed visit. Verification documents are visible to administrators only."),
            ]}]),
            ("account", "Your account", [{"faq": [
                ("I forgot my password.",
                 "Use “Forgot password” on the login page. We email a one-time code so you can choose a new password."),
                ("My account is locked or suspended.",
                 "The login screen explains why. If you need more help, use the contact details on the Contact page."),
            ]}]),
        ],
        "cta": ("Can't find your answer?", "Our team is happy to help.", "contact", "Contact support"),
    },
    "about": {
        "title": "About HandyConnect",
        "eyebrow": "Company",
        "intro": "A little help. A better home. HandyConnect connects households across Mauritius with vetted local professionals.",
        "icon": "house",
        "sections": [
            ("what", "What we do", [
                {"p": "From a leaking tap to a long-overdue repaint, HandyConnect helps you find a trusted professional and keeps the whole job organised in one place: the request, the quotation, the payment confirmation, the visit and the follow-up."},
            ]),
            ("how", "How it works", [{"steps": [
                ("Tell us what you need", "Describe the project, share a photo and pick a morning or afternoon session."),
                ("Get a clear quote", "The service team sends a fixed quotation in MUR. Accept or decline before paying."),
                ("Pay offline. We confirm.", "After full payment verification your session is confirmed and you can track the job."),
            ]}]),
            ("promise", "What we stand for", [{"ul": [
                "Professionals you can feel good about: identity verified, skills reviewed and background checked.",
                "No surprises on your bill: see the breakdown and approve your quote before work starts.",
                "Privacy by default: only authorised information is shared with the handyman on your confirmed visit.",
                "Support that stays with you: a dedicated team and private complaint handling.",
            ]}]),
        ],
        "cta": ("Ready to get started?", "Create a free account and request your first service.", "register", "Get started"),
    },
    "contact": {
        "title": "Contact & support",
        "eyebrow": "Support",
        "intro": "Questions about a request, a quotation or your account? Here is how to reach the team.",
        "icon": "headphones",
        "contact_card": True,
        "sections": [
            ("signed-in", "If you already have an account", [{"ul": [
                "Customers can raise a complaint or send private feedback about a job from their account.",
                "Service providers can check the status of their application after signing in.",
                "Forgot your password? Use “Forgot password” on the login page and we will email you a one-time code.",
            ]}]),
            ("faq", "Before you write", [{"p": "Many questions about quotations, payments and sessions are answered in the Help center."}]),
        ],
        "cta": ("Looking for a quick answer?", "The Help center covers the most common questions.", "help_center", "Open the Help center"),
    },
    "trust-safety": {
        "title": "Trust & safety",
        "eyebrow": "Company",
        "intro": "How we help you feel comfortable inviting someone into your home.",
        "icon": "shield-check",
        "sections": [
            ("verification", "Verified professionals", [
                {"p": "Every service provider registers with an ID card photo, a BRN document and at least one certificate. An administrator reviews these documents before the provider can receive assignments."},
                {"p": "Verification documents are private and can only be opened by administrators."},
            ]),
            ("pricing", "Clear scope and pricing", [
                {"p": "You receive a fixed quotation in MUR that sets out the included work. You decide whether to accept it before you pay, and your session is confirmed only after your payment has been verified."},
            ]),
            ("privacy", "Controlled access", [
                {"p": "Only authorised information is shared with the handyman assigned to your confirmed visit. Your contact details otherwise stay with the service team."},
            ]),
            ("followup", "Private follow-up", [
                {"p": "After a job you can send private feedback or raise a complaint. There are no public reviews, and each complaint has its own private thread handled by an administrator."},
            ]),
        ],
        "cta": ("Have a concern?", "Tell us and we will look into it.", "contact", "Contact support"),
    },
    "accessibility": {
        "title": "Accessibility",
        "eyebrow": "Company",
        "intro": "HandyConnect should be usable by everyone, on any device.",
        "icon": "user",
        "sections": [
            ("commitment", "Our approach", [
                {"p": "Public pages are built to work with a keyboard, include a skip-to-content link, use visible focus outlines, keep text readable against its background and adapt to small screens. Animations are reduced for people who ask their device for less motion."},
            ]),
            ("feedback", "Tell us if something is hard to use", [
                {"p": "If you find a page or a form that is difficult to use, please tell us what you were trying to do and what got in the way. We will use it to improve the site."},
            ]),
            ("statement", "Formal accessibility statement", [
                {"placeholder": "Conformance level, known limitations and the date of the last review, to be completed after an accessibility review."},
            ]),
        ],
        "cta": ("Need help using the site?", "We can help you request a service another way.", "contact", "Contact support"),
    },
    "professional-resources": {
        "title": "Professional resources",
        "eyebrow": "For professionals",
        "intro": "Everything you need to know before joining HandyConnect as a service provider.",
        "icon": "hard-hat",
        "join_cta": True,
        "sections": [
            ("steps", "How joining works", [{"steps": [
                ("Create your account", "Verify your email, choose a password and add your details, categories and service areas."),
                ("Upload your documents", "Add a clear ID card photo, your BRN document and at least one certificate (JPEG or PNG, up to 5 MB each)."),
                ("Wait for review", "An administrator checks your documents. You can sign in at any time to see your status."),
                ("Receive suitable assignments", "Once approved, you receive local assignments that match your skills and areas."),
            ]}]),
            ("good-to-know", "Good to know", [{"ul": [
                "Customer accounts are free. Provider listings are paid; details are confirmed during registration.",
                "Customers pay offline and an administrator verifies payment before a session is confirmed.",
                "Only authorised customer information is shared with you for a confirmed visit.",
                "Verification documents are private and visible to administrators only.",
            ]}]),
        ],
        "cta": ("Questions before you join?", "The Help center has answers for providers.", "help_center", "Provider FAQ"),
    },
}

# Pages the template links to by name in its "cta" tuple
CTA_URLS = {
    "contact": reverse_lazy("accounts:contact"),
    "help_center": reverse_lazy("accounts:help_center"),
    "register": reverse_lazy("accounts:register"),
}


def render_page(request, slug):
    page = PAGES[slug]
    cta = page.get("cta")
    return render(request, "accounts/public_page.html", {
        "slug": slug,
        "page": page,
        "cta": {"title": cta[0], "text": cta[1], "url": CTA_URLS[cta[2]], "label": cta[3]} if cta else None,
        "sister_url": reverse_lazy(f"accounts:{page['sister'][0]}") if page.get("sister") else None,
        "sister_label": page["sister"][1] if page.get("sister") else "",
        "show_toc": len(page["sections"]) >= 3,
    })


def terms(request): return render_page(request, "terms")
def privacy(request): return render_page(request, "privacy")
def help_center(request): return render_page(request, "help-center")
def about(request): return render_page(request, "about")
def contact(request): return render_page(request, "contact")
def trust_safety(request): return render_page(request, "trust-safety")
def accessibility(request): return render_page(request, "accessibility")
def professional_resources(request): return render_page(request, "professional-resources")


# ---------------------------------------------------------------- landing page ("/")
# Icon and one-line teaser per catalogue category. A category added later still shows up (default icon, its own
# description or a generic line), so nothing here has to change when the admin adds one.
CATEGORY_UI = {
    "Plumbing": ("droplets", "Leaks, taps & installations"),
    "Electrical": ("zap", "Safe fixes & brighter spaces"),
    "Painting": ("roller", "A fresh coat, a fresh start"),
    "Cleaning": ("sparkles", "A cleaner, calmer home"),
    "Carpentry": ("hammer", "Built and repaired with care"),
    "Gardening": ("sprout", "Lawns, hedges & tidy gardens"),
    "Air conditioning": ("wind", "Installed, serviced & running cool"),
    "Appliance repair": ("wrench", "Get your essentials working again"),
}
DEFAULT_REGIONS = ["Port Louis", "Pamplemousses", "Riviere du Rempart", "Flacq", "Grand Port",
                   "Savanne", "Plaines Wilhems", "Moka", "Black River"]

HOME_FAQ = [
    ("How much does it cost to use HandyConnect?",
     "Customer accounts are free. You pay only for the service, set out in a fixed MUR quotation that you accept before paying."),
    ("How do I pay?",
     "Payment is made offline. After the service team verifies your full payment, your session is confirmed."),
    ("Are the professionals checked?",
     "Yes. Every professional registers with an ID card photo, a BRN document and at least one certificate, which an administrator reviews before they receive assignments."),
    ("Who can see my contact details?",
     "Only authorised information is shared with the handyman assigned to your confirmed visit. Your contact details otherwise stay with the service team."),
    ("What if I am not happy with the work?",
     "After completion you can send private feedback or raise a complaint. Each complaint has its own private thread handled by an administrator."),
]


def _initials(name):
    parts = name.split()
    return "".join(w[0] for w in (parts[:1] + parts[-1:])).upper()[:2] or "HC"


def home(request):
    """Visitor landing page. Every number, category, region and professional on it comes from the database."""
    categories = []
    order = list(CATEGORY_UI)  # known categories first, in design order; any new one follows alphabetically
    cats = sorted(ServiceCategory.objects.filter(is_active=True), key=lambda c: (order.index(c.name) if c.name in order else len(order), c.name))
    for c in cats:
        icon, blurb = CATEGORY_UI.get(c.name, ("wrench", ""))
        categories.append({"name": c.name, "icon": icon, "blurb": blurb or c.description or "Trusted local help"})

    region_names = list(ServiceArea.objects.filter(is_active=True).values_list("name", flat=True)) or DEFAULT_REGIONS
    pros_qs = _approved_professionals()
    pro_count = pros_qs.count()

    # Up to three approved professionals who have said what they do and where. Full list: services:results.
    professionals = []
    for p in pros_qs.filter(categories__isnull=False, service_areas__isnull=False).select_related("user").order_by("-updated_at")[:3]:
        name = p.user.get_full_name() or p.user.username
        cats = [c.name for c in p.categories.all()[:2]]
        area = p.service_areas.first()
        professionals.append({
            "name": name, "initials": _initials(name),
            "role": " & ".join(cats), "area": area.name if area else "",
            "category": cats[0] if cats else "",
        })

    stats = [
        {"label": "Service categories", "value": len(categories)},
        {"label": "Services you can request", "value": Service.objects.active().count()},
        {"label": "Regions covered", "value": len(region_names)},
    ]
    if pro_count:
        stats.append({"label": "Verified local pros", "value": pro_count})
    else:
        stats.append({"label": "Customer accounts", "value": "Free"})

    return render(request, "accounts/home.html", {
        "categories": categories, "regions": region_names, "professionals": professionals,
        "stats": stats, "faq": HOME_FAQ,
    })
