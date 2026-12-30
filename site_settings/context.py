from django.utils.functional import SimpleLazyObject


def site(request):
    """`site` in every template: company name, uploaded logo URL and contact details.

    Lazy, so pages that never use it do not query the database.
    """
    from .values import current
    return {'site': SimpleLazyObject(current)}
