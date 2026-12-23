from django import template

from django.urls import reverse

from bookings.thread import MAX_LENGTH, threads_for

register = template.Library()


@register.inclusion_tag('bookings/_thread_button.html', takes_context=True)
def thread_button(context, service_request):
    """A "Messages" action for a request that opens its conversation on a page of its own (handyman lists)."""
    user = context['request'].user
    threads = threads_for(user, service_request)
    count = sum(len(t['messages']) for t in threads)
    waiting = any(t['messages'] and t['messages'][-1].author_id != user.pk and t['can_write'] for t in threads)
    return {'url': reverse('bookings:thread_page', args=[service_request.pk]), 'count': count, 'waiting': waiting,
            'reference': service_request.reference}


@register.inclusion_tag('bookings/_request_thread.html', takes_context=True)
def request_thread(context, service_request, expanded=False):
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
        t['open'] = expanded or targeted or t['waiting']
    return {'request': request, 'sr': service_request, 'max_length': MAX_LENGTH,
            'threads': threads, 'viewer': request.user,
            'next': request.get_full_path(), 'csrf_token': context.get('csrf_token')}
