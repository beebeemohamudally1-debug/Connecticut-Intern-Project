from django.urls import path
from . import admin_appointments as appointments
from . import admin_payments as payments
from . import admin_services as services
from . import admin_skills as skills
from . import admin_views as views
from . import admin_actions as actions
from . import admin_user_actions as user_actions
from . import admin_verification as verification
from django.views.generic import TemplateView
from dashboard.permissions import role_required
app_name = 'accounts_admin'

urlpatterns = [
    path('profile/', views.profile, name='profile'),
    path('users/', views.users, name='users'),
    path('users/add-admin/', user_actions.add_admin, name='add_admin'),
    path('users/<int:pk>/suspend/', actions.suspend_user, name='suspend_user'),
    path('users/<int:pk>/reactivate/', actions.reactivate_user, name='reactivate_user'),
    path('users/<int:pk>/delete/', actions.delete_user, name='delete_user'),
    path('search/', views.search, name='search'),
    path('users/customer/<int:pk>/', views.customer_detail, name='customer_detail'),
    path('users/handyman/<int:pk>/', views.handyman_profile, name='handyman_profile'),
    path('notifications/', views.notifications, name='notifications'),   
    path('users/handyman/<int:pk>/verify/', verification.handyman_verify, name='handyman_verify'),
    path('users/handyman/<int:pk>/documents/', verification.handyman_verify, name='handyman_documents'),
    path('users/handyman/<int:pk>/decide/', verification.handyman_decide, name='handyman_decide'),
    path('users/handyman/documents/file/<int:doc_pk>/', verification.handyman_document_file, name='handyman_document_file'),
    path('work-progress/', views.work_progress, name='work_progress'),
    path('work-progress/<int:pk>/', views.job_progress, name='work_progress_job'),
    path('work-progress/<int:pk>/reports/', views.daily_reports, name='work_progress_reports'),
    path('work-progress/<int:pk>/evidence/', views.work_evidence, name='work_progress_evidence'),
    path('work-progress/<int:pk>/evidence/<int:report_pk>/', views.work_evidence, name='work_progress_report_evidence'),
    path('complaints/', views.complaint_queue, name='complaints'),

    path('services/', services.manage_services, name='manage_services'),
    path('services/add/', services.add_service, name='add_service'),
    path('services/<int:service_id>/edit/', services.edit_service, name='edit_service'),
    path('services/<int:service_id>/view/', services.view_service, name='view_service'),
    path('services/<int:service_id>/deactivate/', services.deactivate_service, name='deactivate_service'),
    path('services/<int:service_id>/reactivate/', services.reactivate_service, name='reactivate_service'),
    path('services/handyman-requests/', services.handyman_requests, name='handyman_requests'),
    path('services/handyman-requests/<int:request_id>/review/', services.review_service_request, name='review_service_request'),
    path('complaints/<int:pk>/', views.complaint_case, name='complaint_case'),
    path('complaints/<int:pk>/customer/', views.complaint_conversation, {'who': 'customer'}, name='complaint_customer'),
    path('complaints/<int:pk>/handyman/', views.complaint_conversation, {'who': 'handyman'}, name='complaint_handyman'),
    path('complaints/<int:pk>/resolve/', views.complaint_resolve, name='complaint_resolve'),
    path('appointments/', appointments.appointments, name='appointments'),
    path('appointments/calendar/', appointments.appointment_calendar, name='appointment_calendar'),
    path('appointments/schedule/<str:kind>/', appointments.appointment_schedule, name='appointment_schedule'),
    path('appointments/<int:pk>/', appointments.appointment_detail, name='appointment_detail'),
    path('appointments/<int:pk>/reschedule/', appointments.appointment_reschedule, name='appointment_reschedule'),
    path('payments/<int:request_id>/', payments.payment_status, name='payment_status'),
    path('appointments/<int:pk>/confirm/', appointments.appointment_confirm, name='appointment_confirm'),
    path('appointments/<int:pk>/done/', appointments.appointment_done, name='appointment_done'),
    path('appointments/<int:pk>/cancel/', appointments.appointment_cancel, name='appointment_cancel'),
    path('skills/', skills.skills, name='skills'),
    path('skills/add/', skills.skill_form, name='skill_add'),
    path('skills/<int:pk>/', skills.skill_detail, name='skill_detail'),
    path('skills/<int:pk>/edit/', skills.skill_form, name='skill_edit'),
    path('skills/<int:pk>/availability/', skills.skill_availability, name='skill_availability'),
    path('skills/requests/', skills.skill_requests, name='skill_requests'),
    path('skills/requests/<int:pk>/', skills.skill_request_detail, name='skill_request_detail'),
]
