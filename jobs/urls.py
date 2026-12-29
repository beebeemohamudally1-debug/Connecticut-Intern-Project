from django.urls import path

from . import views, visit_views

app_name = 'jobs'

urlpatterns = [
    path('', views.job_list, name='list'),
    path('<int:pk>/', views.job_detail, name='detail'),
    path('<int:pk>/clock-in/', views.clock_in, name='clock_in'),
    path('<int:pk>/clock-out/', views.clock_out, name='clock_out'),
    path('<int:pk>/report/', views.submit_report, name='report'),
    path('<int:pk>/report/missing/', views.submit_missing_report, name='missing_report'),
    path('<int:pk>/evidence/', views.upload_evidence, name='evidence'),
    path('<int:pk>/complete/', views.complete_job, name='complete'),
    path('<int:pk>/payout/<slug:stage>/', views.payout_stage, name='payout'),
    path('<int:pk>/flag/', views.flag_job, name='flag'),
    path('evidence/<int:pk>/file/', views.evidence_file, name='evidence_file'),
    path('<int:pk>/on-my-way/', visit_views.on_my_way, name='on_my_way'),
    path('<int:pk>/cancel-travel/', visit_views.cancel_travel, name='cancel_travel'),
    path('<int:pk>/customer-absent/', visit_views.customer_absent, name='customer_absent'),
    path('<int:pk>/location-issue/', visit_views.location_issue, name='location_issue'),
    path('visits/<int:pk>/review/', visit_views.review_visit, name='review_visit'),
    path('visits/<int:pk>/photo/', visit_views.visit_photo, name='visit_photo'),
    path('<int:pk>/confirm-address-location/', visit_views.confirm_job_address, name='confirm_job_address'),
]
