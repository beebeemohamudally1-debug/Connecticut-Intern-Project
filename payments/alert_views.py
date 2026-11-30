from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.http import require_POST

from .alerts import notify_handyman_about_quotation
from .models import Quotation
from .views import role_required


@role_required('admin')
@require_POST
def quotation_notify_handyman(request, pk):
    """The 'Notify Handyman' button in the customer-answer pop-up.

    The pop-up sends it in the background (so it stays open) and gets JSON back; without JavaScript it is a
    normal form post that redirects back to the page with a message."""
    quotation = get_object_or_404(Quotation.objects.select_related('request'), pk=pk)
    wants_json = request.headers.get('x-requested-with') == 'XMLHttpRequest'
    try:
        notification = notify_handyman_about_quotation(quotation, request.user)
    except ValidationError as error:
        text = ' '.join(error.messages)
        if wants_json:
            return JsonResponse({'ok': False, 'error': text}, status=400)
        messages.error(request, text)
    else:
        if wants_json:
            return JsonResponse({'ok': True, 'notified_on': f'{timezone.localtime(notification.created_at):%d %b}'})
        messages.success(request, 'The handyman was notified.')
    return redirect('payments:quotation_detail_admin', pk=pk)
