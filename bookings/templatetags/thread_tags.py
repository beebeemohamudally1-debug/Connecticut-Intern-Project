from django import template

from bookings.thread import MAX_LENGTH, threads_for

register = template.Library()


@register.inclusion_tag('bookings/_request_thread.html', takes_context=True)
def request_thread(context, service_request):
    """The question-and-reply thread of a request, for whoever is signed in (customer, handyman or administrator).
    Drop it into a request page:  {% load thread_tags %}  {% request_thread record %}"""
    request = context['request']
    threads = threads_for(request.user, service_request)
    focus_request = request.GET.get('request', '')
    focus_thread = request.GET.get('thread', '')
    for t in threads:
        targeted = focus_thread == str(t['handyman'].pk) and focus_request in ('', str(service_request.pk))
        last = t['messages'][-1] if t['messages'] else None
        # waiting: the other side wrote last and this person can answer
        t['waiting'] = bool(last and last.author_id != request.user.pk and t['can_write'])
        t['open'] = targeted or t['waiting']
    return {'request': request, 'sr': service_request, 'max_length': MAX_LENGTH,
            'threads': threads, 'viewer': request.user,
            'next': request.get_full_path(), 'csrf_token': context.get('csrf_token')}
