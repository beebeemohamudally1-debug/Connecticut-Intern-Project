from django.urls import path

from . import completion_views, payout_extra_views

urlpatterns = [
    path('jobs/<int:job_id>/completion/confirm/', completion_views.completion_confirm, name='completion_confirm'),
    path('jobs/<int:job_id>/completion/problem/', completion_views.completion_problem, name='completion_problem'),
    path('jobs/<int:job_id>/completion/review/', completion_views.completion_review, name='completion_review'),
    path('jobs/<int:job_id>/completion/close-problem/', completion_views.completion_close_problem,
         name='completion_close_problem'),
    path('payout-statements/pay-cycle/', payout_extra_views.cycle_pay, name='payout_cycle_pay'),
    path('payout-statements/<int:pk>/', payout_extra_views.batch_detail, name='batch_detail'),
    path('payout-statements/<int:pk>/confirm/', payout_extra_views.batch_confirm, name='batch_confirm'),
    path('handyman/bank-details/', payout_extra_views.bank_details, name='bank_details'),
]
