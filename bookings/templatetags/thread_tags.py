from django import template

from bookings.thread import MAX_LENGTH, threads_for

register = template.Library()


@register.inclusion_tag('bookings/_request_thread.html', takes_context=True)
def request_thread(context, service_request):
    """The question-and-reply thread of a request, for whoever is signed in (customer, handyman or administrator).
    Drop it into a request page:  {% load thread_tags %}  {% request_thread record %}"""
    request = context['request']
    return {'request': request, 'sr': service_request, 'max_length': MAX_LENGTH,
            'threads': threads_for(request.user, service_request), 'viewer': request.user,
            'next': request.get_full_path(), 'csrf_token': context.get('csrf_token')}
