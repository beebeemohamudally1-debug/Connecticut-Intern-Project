from django.urls import path
from . import views

app_name = 'dashboard'

urlpatterns = [
    path('admin/', views.admin_dashboard, name='admin_dashboard'),
    path('customer/', views.customer_dashboard, name='customer_dashboard'),
    path('handyman/', views.handyman_dashboard, name='handyman_dashboard'),

    path('handyman/assigned-jobs/', views.assigned_jobs, name='assigned_jobs'),
    path('handyman/job-requests/', views.job_requests, name='job_requests'),
    path('handyman/job-in-progress/', views.job_in_progress, name='job_in_progress'),
    path('handyman/job-completed/', views.job_completed, name='job_completed'),
    path('handyman/performance/', views.performance, name='performance'),
    path('handyman/report-customer/', views.report_customer, name='report_customer'),
    path('handyman/profile/', views.handyman_profile, name='handyman_profile'),
    path('handyman/profile/take-jobs-again/', views.take_jobs_again, name='take_jobs_again'),
    path('handyman/profile/skill-request/', views.skill_request, name='skill_request'),
    path('handyman/profile/skill-request/<int:pk>/withdraw/', views.skill_withdraw, name='skill_withdraw'),
    path('handyman/photo/<int:user_id>/', views.handyman_photo, name='handyman_photo'),
    path('handyman/notifications/', views.notifications, name='notifications'),
    path('handyman/assigned-jobs/<int:request_id>/propose-date/', views.propose_date, name='propose_date'),
]
