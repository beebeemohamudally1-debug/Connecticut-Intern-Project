from django.urls import path

from . import views

app_name = 'archive'

urlpatterns = [
    path('', views.archive_list, name='list'),
    path('<str:kind>/<int:pk>/', views.archive_detail, name='detail'),
    path('<str:kind>/<int:pk>/archive/', views.archive_record, name='archive'),
    path('<str:kind>/<int:pk>/unarchive/', views.unarchive_record, name='unarchive'),
]
