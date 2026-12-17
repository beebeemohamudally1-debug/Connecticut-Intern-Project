from django.urls import reverse


def material_request_url(purchase):
    """Open My Materials on the page containing this purchase request."""
    url = reverse('payments:my_materials')

    if purchase is None:
        return url

    return url + f'?material={purchase.pk}#material-{purchase.pk}'