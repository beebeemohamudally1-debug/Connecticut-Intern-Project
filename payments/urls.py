from django.urls import path
from django.contrib.auth.decorators import login_required
from .payout_urls import urlpatterns as payout_urlpatterns
from .subscription_urls import urlpatterns as subscription_urlpatterns
from .completion_urls import urlpatterns as completion_urlpatterns
from . import alert_views, pdf_views, refund_pdfs, views

app_name = 'payments'

urlpatterns = [
    # View or save a PDF copy of an existing payment document
    path('documents/quotations/<int:pk>.pdf', login_required(pdf_views.quotation_pdf), name='quotation_pdf'),
    path('documents/invoices/<int:pk>.pdf', login_required(pdf_views.invoice_pdf), name='invoice_pdf'),
    path('documents/receipts/<int:pk>.pdf', login_required(pdf_views.receipt_pdf), name='receipt_pdf'),
    path('documents/refunds/<int:pk>.pdf', login_required(refund_pdfs.refund_pdf), name='refund_pdf'),
    path('documents/payments/<int:pk>.pdf', login_required(pdf_views.payment_pdf), name='payment_pdf'),
    path('documents/payouts/<int:pk>.pdf', login_required(pdf_views.payout_pdf), name='payout_pdf'),
    # administrator: labour estimates
    path('estimates/', views.estimate_list, name='estimate_list'),
    path('estimates/<int:pk>/action/', views.estimate_action, name='estimate_action'),
    # administrator: quotations
    path('quotations/', views.quotation_list, name='quotation_list'),
    path('quotations/new/<int:request_id>/', views.quotation_create, name='quotation_create'),
    path('quotations/<int:pk>/', views.quotation_detail_admin, name='quotation_detail_admin'),
    path('quotations/<int:pk>/check/', views.quotation_check, name='quotation_check'),
    path('quotations/<int:pk>/materials-provider/', views.quotation_confirm_provider, name='quotation_confirm_provider'),
    path('quotations/<int:pk>/edit/', views.quotation_edit, name='quotation_edit'),
    path('quotations/<int:pk>/send/', views.quotation_send, name='quotation_send'),
    path('quotations/<int:pk>/send-to-handyman/', views.quotation_send_to_handyman, name='quotation_send_to_handyman'),
    path('quotations/<int:pk>/cancel/', views.quotation_cancel, name='quotation_cancel'),
    path('quotations/<int:quotation_id>/pay/', views.payment_record, name='payment_record'),
    path('quotations/<int:pk>/notify-handyman/', alert_views.quotation_notify_handyman, name='quotation_notify_handyman'),
    # administrator: materials
    path('materials/', views.admin_materials, name='admin_materials'),
    path('materials/quotations/', views.material_quotation_list, name='material_quotation_list'),
    path('materials/<int:pk>/action/', views.material_request_action, name='material_request_action'),
    path('receipts/<int:pk>/action/', views.receipt_action, name='receipt_action'),
    # administrator: invoices and offline payments
    path('invoices/', views.invoice_list, name='invoice_list'),
    path('invoices/new/<int:request_id>/', views.invoice_issue, name='invoice_issue'),
    path('invoices/inspection/new/<int:request_id>/', views.inspection_invoice_issue, name='inspection_invoice_issue'),
    path('invoices/<int:pk>/pay/', views.invoice_record_payment, name='invoice_record_payment'),
    path('invoices/<int:pk>/cancel/', views.invoice_cancel, name='invoice_cancel'),
    path('invoices/transfers/<int:pk>/close/', views.reported_transfer_close, name='reported_transfer_close'),
    # administrator: refunds and credits
    path('refunds/', views.refund_list, name='refund_list'),
    path('invoices/<int:pk>/refund/', views.refund_create, name='refund_create'),
    path('refunds/<int:pk>/action/', views.refund_action, name='refund_action'),
    path('refunds/<int:pk>/', views.refund_detail, name='refund_detail'),     # the notice, for customer and admin
    # handyman
    path('handyman/estimates/', views.my_estimates, name='my_estimates'),
    path('handyman/estimates/new/<int:request_id>/', views.estimate_submit, name='estimate_submit'),
    path('handyman/estimates/<int:pk>/revise/', views.estimate_resubmit, name='estimate_resubmit'),
    path('handyman/quotations/<int:pk>/', views.handyman_quotation_detail, name='handyman_quotation_detail'),
    path('handyman/quotations/<int:pk>/revise/', views.handyman_quotation_revise, name='handyman_quotation_revise'),
    path('handyman/materials/', views.my_materials, name='my_materials'),
    path('handyman/materials/new/<int:request_id>/', views.material_request_submit, name='material_request_submit'),
    path('handyman/materials/<int:pk>/revise/', views.material_request_resubmit, name='material_request_resubmit'),
    path('handyman/materials/<int:pk>/receipt/', views.receipt_upload, name='receipt_upload'),
    path('handyman/materials/<int:pk>/receipts-done/', views.receipts_done, name='receipts_done'),
    path('handyman/materials/<int:pk>/higher-cost/', views.higher_cost_send, name='higher_cost_send'),
    path('handyman/jobs/<int:job_id>/additional-materials/', views.on_site_material_request, name='on_site_material_request'),
    path('handyman/higher-cost/<int:pk>/revise/', views.higher_cost_revise, name='higher_cost_revise'),
    path('handyman/higher-cost/<int:pk>/withdraw/', views.higher_cost_withdraw, name='higher_cost_withdraw'),
    # customer
    path('my/quotations/', views.my_quotations, name='my_quotations'),
    path('my/quotations/<int:pk>/', views.quotation_detail, name='quotation_detail'),
    path('my/quotations/materials/<int:pk>/photo/', views.customer_material_upload, name='customer_material_upload'),
    path('quotations/materials/<int:pk>/photo/', views.customer_material_photo, name='customer_material_photo'),
    path('my/payments/', views.payment_history, name='payment_history'),
    path('my/invoices/', views.my_invoices, name='my_invoices'),
    path('my/invoices/<int:pk>/', views.invoice_detail, name='invoice_detail'),
    path('my/receipts/<int:pk>/', views.receipt_detail, name='receipt_detail'),
    path('transfers/<int:pk>/proof/', views.transfer_proof, name='transfer_proof'),
    
    # administrator: penalties
    path('penalties/', views.penalty_list, name='penalty_list'),
    path('penalties/<int:pk>/paid/', views.penalty_mark_paid, name='penalty_mark_paid'),
    # customer
    path('my/penalties/', views.my_penalties, name='my_penalties'),
    path('additional-material-evidence/<int:pk>/', views.additional_material_evidence, name='additional_material_evidence'),
    path('additional-materials/<int:pk>/confirm/', views.confirm_customer_materials, name='confirm_customer_materials'),
]

urlpatterns += payout_urlpatterns
urlpatterns += subscription_urlpatterns
urlpatterns += completion_urlpatterns
