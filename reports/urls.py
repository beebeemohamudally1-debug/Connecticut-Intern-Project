
from django.urls import path
from . import finance, views

app_name = 'reports'

urlpatterns = [
    path(
        'job-summary/',
        views.job_summary_report,
        name='job_summary'
    ),
    path('payments-received/', finance.payments_received_report, name='payments_received'),
    path('payouts/', finance.payouts_report, name='payouts'),
    path('subscriptions/', finance.subscriptions_report, name='subscriptions'),
]
