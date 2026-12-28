from django import template

from bookings.rescheduling import panel_for

register = template.Library()


@register.inclusion_tag('bookings/_reschedule_panel.html', takes_context=True)
def reschedule_panel(context, appointment):
    """Ask to move a confirmed visit, or answer the other side's request, for the customer and the handyman.
    {% load reschedule_tags %}  {% reschedule_panel appointment %}  (nothing is shown when it does not apply)."""
    request = context['request']
    panel = panel_for(appointment, request.user) if appointment is not None else None
    return {'panel': panel, 'next': request.get_full_path(), 'csrf_token': context.get('csrf_token')}
