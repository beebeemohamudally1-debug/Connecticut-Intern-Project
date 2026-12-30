
from django.core.paginator import Paginator
from django.urls import reverse

HANDYMAN_PAGE_SIZE = 5


def paginate(
    request,
    records,
    parameter="page",
    per_page=HANDYMAN_PAGE_SIZE,
    page_number=None,
    drop_parameters=(),
    base_url="",
    anchor="",
    set_parameters=None,
):
    """Paginate records while preserving query parameters and optional anchors.
    set_parameters: values every page link must carry, such as the tab the list is in."""

    paginator = Paginator(records, per_page)

    if page_number is None:
        page_number = request.GET.get(parameter)

    page = paginator.get_page(page_number)

    def page_url(number):
        params = request.GET.copy()

        for name in drop_parameters:
            params.pop(name, None)

        for name, value in (set_parameters or {}).items():
            params[name] = value

        params[parameter] = number

        fragment = f"#{anchor}" if anchor else ""

        return f"{base_url}?{params.urlencode()}{fragment}"

    links = []

    for number in paginator.get_elided_page_range(
        page.number, on_each_side=1, on_ends=1
    ):
        if number == paginator.ELLIPSIS:
            links.append({"ellipsis": True})
        else:
            links.append({
                "number": number,
                "url": page_url(number),
                "current": number == page.number,
            })

    return {
        "page": page,
        "total": paginator.count,
        "start": page.start_index(),
        "end": page.end_index(),
        "links": links,
        "previous_url": (
            page_url(page.previous_page_number())
            if page.has_previous()
            else None
        ),
        "next_url": (
            page_url(page.next_page_number())
            if page.has_next()
            else None
        ),
    }


def paginate_work(request, works, anchor=""):
    """Paginate work lists while keeping the selected job visible."""

    selected_key = request.GET.get("job")
    selected = None
    page_number = None

    if selected_key:
        for index, work in enumerate(works):
            if work.key == selected_key:
                selected = work
                page_number = index // HANDYMAN_PAGE_SIZE + 1
                break

    pagination = paginate(
    request,
    works,
    page_number=page_number,
    drop_parameters=("job",),
    anchor=anchor,
    )

    visible_works = pagination["page"].object_list

    if selected is None:
        selected = visible_works[0] if visible_works else None

    return {
        "works": visible_works,
        "current": selected,
        "pagination": pagination,
    }


def paginate_complaints(request, complaints, selected=None):
    """Paginate complaint history while supporting direct case selection."""

    complaints = complaints.order_by('-created_at', '-pk')

    page_number = None

    if (
        request.method == 'GET'
        and selected is not None
        and request.GET.get('complaint')
    ):
        position = complaints.filter(
            created_at__gt=selected.created_at
        ).count()

        position += complaints.filter(
            created_at=selected.created_at,
            pk__gt=selected.pk,
        ).count()

        page_number = position // HANDYMAN_PAGE_SIZE + 1

    pagination = paginate(
    request,
    complaints,
    page_number=page_number,
    drop_parameters=('complaint', 'job'),
    base_url=reverse('dashboard:report_customer'),
    anchor="history",
    )

    return {
        'complaints': pagination['page'].object_list,
        'complaint_pagination': pagination,
    }
