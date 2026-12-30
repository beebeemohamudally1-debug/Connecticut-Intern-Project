"""One way to send a private upload (a proof of payment, a receipt, evidence). The view checks the person first."""
from django.http import FileResponse, Http404


def private_file(file):
    """The uploaded file, shown in the browser and never kept in a cache. A 404 when there is none on the disk."""
    if not file:
        raise Http404
    try:
        response = FileResponse(file.open('rb'))
    except (OSError, ValueError):
        raise Http404
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
