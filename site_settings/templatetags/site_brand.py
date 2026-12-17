from django import template
from django.utils.html import conditional_escape
from django.utils.safestring import mark_safe

register = template.Library()

PRODUCT = 'HandyConnect'


@register.filter
def brand(text, site):
    """Swap the word HandyConnect for the company name from the Settings page.

    Used on the browser tab titles (base templates), so the 120+ page titles that end in
    "| HandyConnect" follow the Settings page without editing every page.
    """
    name = getattr(site, 'company_name', '') or PRODUCT
    if name == PRODUCT:
        return text
    return mark_safe(str(text).replace(PRODUCT, str(conditional_escape(name))))
