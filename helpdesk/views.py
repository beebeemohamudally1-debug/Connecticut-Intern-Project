from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods
from archive.services import in_lists
from jobs.permissions import get_role, role_required
from .forms import TicketForm, ReplyForm
from .models import Ticket
from .services import create_ticket, reply_to_ticket, close_ticket


def visible_tickets(user, *, include_archived=False):
    qs = Ticket.objects.select_related('opened_by')

    if not include_archived:
        qs = in_lists(qs, 'tickets', user)

    if get_role(user) == 'admin':
        return qs

    return qs.filter(opened_by=user)


def base_for(user):
    return {'admin': 'base_admin.html', 'customer': 'base_customer.html', 'handyman': 'dashboard/handyman_base.html'}[get_role(user)]


@role_required('handyman', 'customer', 'admin')
@require_http_methods(['GET'])
def ticket_list(request):
    qs = visible_tickets(request.user)
    status = request.GET.get('status', 'open')

    if status == 'closed':
        qs = qs.filter(status=Ticket.CLOSED)
    else:
        status = 'open'
        qs = qs.exclude(status=Ticket.CLOSED)

    return render(
        request,
        'helpdesk/list.html',
        {
            'base': base_for(request.user),
            'page_obj': Paginator(qs, 10).get_page(
                request.GET.get('page')
            ),
            'status': status,
            'is_admin': get_role(request.user) == 'admin',
            'is_handyman': get_role(request.user) == 'handyman',
        }
    )

@role_required('handyman', 'customer')
@require_http_methods(['GET', 'POST'])
def ticket_new(request):

    initial = {}

    if request.method == 'GET':

        category = request.GET.get('category')

        allowed = Ticket.CATEGORIES_BY_ROLE.get(
            get_role(request.user), []
        )
        job_id = request.GET.get('job', '')

        if job_id.isdigit():
            from .services import jobs_for_user

            job = jobs_for_user(request.user).filter(
                pk=int(job_id)
            ).first()

            if job:
                initial['job'] = job.pk

        if category in allowed:
            initial['category'] = category

    form = TicketForm(
        request.POST if request.method == 'POST' else None,
        user=request.user,
        initial=initial,
    )

    if request.method == 'POST' and form.is_valid():

        try:
            ticket = create_ticket(
                user=request.user,
                **form.cleaned_data
            )

        except ValidationError as exc:
            form.add_error(None, exc)

        else:
            return redirect(
                'helpdesk:detail',
                pk=ticket.pk
            )

    return render(
        request,
        'helpdesk/new.html',
        {
            'base': base_for(request.user),
            'form': form,
        }
    )


@role_required('handyman', 'customer', 'admin')
@require_http_methods(['GET', 'POST'])
def ticket_detail(request, pk):
    ticket = get_object_or_404(
        visible_tickets(
            request.user,
            include_archived=True,
        ).select_related(
            'job',
            'job__customer',
            'closed_by',
        ).prefetch_related(
            'messages__author',
        ),
        pk=pk,
    )
    if ticket.archived_at and request.method == 'POST':
        return render(
            request,
            'helpdesk/detail.html',
            {
                'base': base_for(request.user),
                'ticket': ticket,
                'form': ReplyForm(),
                'error': 'Archived tickets are read-only.',
                'is_admin': get_role(request.user) == 'admin',
            },
            status=403,
        )
    form = ReplyForm()
    error = ''
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            if action == 'reply':
                form = ReplyForm(request.POST)
                if form.is_valid():
                    reply_to_ticket(ticket=ticket, user=request.user, **form.cleaned_data)
                    return redirect('helpdesk:detail', pk=pk)
            elif action == 'close':
                close_ticket(ticket=ticket, user=request.user, outcome=request.POST.get('outcome', ''))
                return redirect('helpdesk:detail', pk=pk)
            else:
                error = 'Invalid action.'
        except ValidationError as exc:
            error = ' '.join(exc.messages)
        ticket.refresh_from_db()
    return render(request, 'helpdesk/detail.html', {'base': base_for(request.user), 'ticket': ticket, 'form': form, 'error': error, 'is_admin': get_role(request.user) == 'admin'})
