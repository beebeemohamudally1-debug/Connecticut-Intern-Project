
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from accounts.paging import filter_by_age, filter_rows, paginate
from accounts.row_actions import back
from jobs.models import Job
from .forms import ReviewForm, ReviewAssessmentForm
from .models import Review


def is_admin(user):
    return user.is_active and (
        user.is_superuser or (
            user.role == 'admin' and user.is_staff
        )
    )


# ==========================================
# CUSTOMER - SUBMIT REVIEW
# ==========================================

@login_required
@require_http_methods(["GET", "POST"])
def submit_review(request, job_id):
    if request.user.role != 'customer':
        raise PermissionDenied

    job = get_object_or_404(
        Job,
        pk=job_id,
        customer=request.user
    )

    if job.status != Job.COMPLETED:
        raise PermissionDenied(
            'Only completed jobs can be reviewed.'
        )

    if Review.objects.filter(job=job).exists():
        raise PermissionDenied(
            'This job has already been reviewed.'
        )

    if request.method == 'POST':
        form = ReviewForm(request.POST)

        if form.is_valid():
            review = form.save(commit=False)
            review.job = job
            review.customer = request.user
            review.status = Review.PENDING
            review.save()

            return redirect('reviews:my_reviews')
    else:
        form = ReviewForm()

    return render(
        request,
        'reviews/submit_review.html',
        {
            'form': form,
            'job': job
        }
    )


# ==========================================
# CUSTOMER - REVIEW HISTORY
# ==========================================

@login_required
def my_reviews(request):
    if request.user.role != 'customer':
        raise PermissionDenied

    reviews = Review.objects.filter(
        customer=request.user
    ).select_related(
        'job'
    ).order_by('-created_at', '-pk')
    pager = paginate(request, reviews, noun=('feedback', 'feedback'), order='Newest first')

    return render(
        request,
        'reviews/my_reviews.html',
        {
            'reviews': pager.rows,
            'pager': pager
        }
    )


# ==========================================
# ADMIN - VIEW ALL REVIEWS
# ==========================================

@login_required
def admin_reviews(request):
    if not is_admin(request.user):
        raise PermissionDenied

    reviews = Review.objects.select_related(
        'job',
        'customer',
        'assessed_by'
    ).order_by('-created_at')

    selected_status = request.GET.get('status', '')

    if selected_status in (
        Review.PENDING,
        Review.APPROVED,
        Review.REJECTED
    ):
        reviews = reviews.filter(
            status=selected_status
        )

    # Search (q) and the date filter (?date=7, 30, 365) on the server, then one page of 5
    reviews = list(reviews.select_related('job__handyman'))
    for r in reviews:
        handyman = r.job.handyman
        r.search_text = ' '.join([f'fb-{r.pk}', r.job.reference, r.customer.get_full_name() or r.customer.username,
                                  (handyman.get_full_name() or handyman.username) if handyman else '',
                                  r.job.service_name or ''])
    shown = filter_rows(request, reviews, search=('search_text',))
    pager = paginate(request, filter_by_age(request, shown, lambda r: timezone.localdate(r.created_at)),
                     noun=('feedback', 'feedback'), order='Newest first')
    for r in pager.rows:
        r.ra_actions = _assess_actions(r)               # Approve / Reject (section 6.12)

    return render(
        request,
        'reviews/admin_reviews.html',
        {
            'reviews': pager.rows,
            'pager': pager,
            'any_rows': bool(reviews),
            'selected_status': selected_status,
            'pending_count': Review.objects.filter(
                status=Review.PENDING
            ).count(),
            'approved_count': Review.objects.filter(
                status=Review.APPROVED
            ).count(),
            'rejected_count': Review.objects.filter(
                status=Review.REJECTED
            ).count(),
        }
    )


def _assess_actions(review):
    """Approve or Reject pending feedback from its row, with the same form as the feedback page."""
    if review.status != Review.PENDING:
        return []
    ref = f'FB-{review.pk:04d}'
    return [
        {'label': 'Approve', 'tone': 'ok', 'url': reverse('reviews:approve_review', args=[review.pk]),
         'title': f'Approve {ref}?', 'confirm': 'Approve', 'reason': 'optional', 'reason_name': 'assessment_note',
         'reason_label': 'Assessment note', 'reason_max': 1000,
         'text': f'The {review.rating}-star feedback counts in the handyman\'s rating. The decision is final.'},
        {'label': 'Reject', 'tone': 'bad', 'url': reverse('reviews:reject_review', args=[review.pk]),
         'title': f'Reject {ref}?', 'confirm': 'Reject', 'reason': 'required', 'reason_name': 'assessment_note',
         'reason_label': 'Reason for rejecting', 'reason_max': 1000,
         'text': 'The feedback does not count in the handyman\'s rating. The decision is final.'},
    ]


# ==========================================
# ADMIN - REVIEW DETAILS
# ==========================================

@login_required
def review_detail(request, review_id):
    if not is_admin(request.user):
        raise PermissionDenied

    review = get_object_or_404(
        Review.objects.select_related(
            'job',
            'customer',
            'assessed_by'
        ),
        pk=review_id
    )

    return render(
        request,
        'reviews/review_detail.html',
        {
            'review': review
        }
    )


# ==========================================
# ADMIN - ASSESS REVIEW
# ==========================================

def _assess_review(request, review_id, decision):
    if not is_admin(request.user):
        raise PermissionDenied

    with transaction.atomic():
        review = get_object_or_404(
            Review.objects.select_for_update(),
            pk=review_id
        )

        from_row = bool(request.POST.get('next'))       # sent from a Private Feedback row
        if review.status != Review.PENDING:
            if from_row:
                messages.error(request, 'This feedback was already assessed.')
                return back(request, 'reviews:admin_reviews')
            raise PermissionDenied(
                'Only pending reviews can be assessed.'
            )

        form = ReviewAssessmentForm(
            request.POST,
            decision=decision
        )

        if not form.is_valid() and from_row:
            messages.error(request, ' '.join(e for errors in form.errors.values() for e in errors))
            return back(request, 'reviews:admin_reviews')
        if not form.is_valid():
            return render(
                request,
                'reviews/review_detail.html',
                {
                    'review': review,
                    'assessment_form': form,
                    'assessment_decision': decision,
                },
                status=400
            )

        review.status = decision
        review.assessed_by = request.user
        review.assessed_at = timezone.now()
        review.assessment_note = form.cleaned_data['assessment_note']

        review.save(update_fields=[
            'status',
            'assessed_by',
            'assessed_at',
            'assessment_note',
            'updated_at'
        ])

    messages.success(request, f'FB-{review.pk:04d} {review.get_status_display().lower()}.')
    return back(request, 'reviews:review_detail', review.pk)


@login_required
@require_POST
def approve_review(request, review_id):
    return _assess_review(
        request, review_id, Review.APPROVED
    )


@login_required
@require_POST
def reject_review(request, review_id):
    return _assess_review(
        request, review_id, Review.REJECTED
    )