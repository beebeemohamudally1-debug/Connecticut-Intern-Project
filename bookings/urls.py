from django.urls import path

from . import cancel_views, reschedule_views, thread_views, views

app_name = 'bookings'

urlpatterns = [
    # Customer requests and appointment responses
    path('my/requests/', views.my_requests, name='my_requests'),
    path('my/requests/new/', views.create_request, name='create_request'),
    path('my/requests/<int:pk>/', views.my_request_detail, name='my_request_detail'),
    path('my/requests/<int:pk>/choose-handyman/', views.choose_another_handyman, name='choose_handyman'),
    path('my/requests/<int:pk>/tell-me/', views.customer_watch, name='customer_watch'),
    path('my/requests/<int:pk>/cancel/', cancel_views.cancel_request, name='cancel_request'),
    path('my/appointments/', views.my_appointments, name='my_appointments'),
    path('my/appointments/<int:pk>/respond/', views.appointment_respond, name='appointment_respond'),
    path('appointments/<int:pk>/reschedule/', reschedule_views.reschedule_ask, name='reschedule_ask'),
    path('appointments/<int:pk>/reschedule/open/', reschedule_views.reschedule_open, name='reschedule_open'),
    path('reschedule/<int:pk>/answer/', reschedule_views.reschedule_answer, name='reschedule_answer'),
    path('my/inspections/<int:pk>/answer/', views.customer_answer_inspection, name='customer_answer_inspection'),
    path('attachments/<int:pk>/', views.attachment_file, name='attachment_file'),
    # Handyman request inbox
    path('requests/<int:pk>/messages/', thread_views.thread_post, name='thread_post'),
    path('requests/<int:pk>/conversation/', thread_views.thread_page, name='thread_page'),
    path('handyman/requests/', views.handyman_requests, name='handyman_requests'),
    path('handyman/requests/<int:pk>/respond/', views.handyman_respond, name='handyman_respond'),
    path('handyman/requests/<int:pk>/withdraw/', cancel_views.withdraw, name='withdraw'),
    path('handyman/profile/service-requests/', views.handyman_service_change_requests, name='handyman_service_change_requests'),
    # Admin portal - Manage Service Requests
    path('admin/requests/', views.admin_requests, name='admin_requests'),
    path('admin/requests/<int:pk>/', views.admin_request_detail, name='admin_request_detail'),
    path('admin/requests/<int:pk>/forward/', views.admin_forward_request, name='admin_forward_request'),
    path('admin/requests/<int:pk>/decline/', views.admin_decline_request, name='admin_decline_request'),
    path('admin/requests/<int:pk>/reassign/', cancel_views.admin_reassign, name='admin_reassign'),
    path('admin/requests/<int:pk>/cancel/', cancel_views.admin_cancel, name='admin_cancel_request'),
    path('admin/requests/<int:pk>/keep/', cancel_views.admin_keep_rest, name='admin_keep_rest'),
    path('admin/requests/<int:pk>/notify-rejection/', views.admin_notify_rejection, name='admin_notify_rejection'),
    path('handyman/requests/<int:pk>/inspection/', views.handyman_request_inspection, name='handyman_request_inspection'),
    path('handyman/inspections/<int:pk>/done/', views.handyman_inspection_done, name='handyman_inspection_done'),
]
