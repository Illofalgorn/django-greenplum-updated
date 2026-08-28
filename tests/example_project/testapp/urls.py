from django.urls import path

from . import views

app_name = 'testapp'

urlpatterns = [
    path('', views.index, name='index'),
    path('<str:key>/', views.model_list, name='model_list'),
    path('<str:key>/<int:pk>/delete/', views.model_delete, name='model_delete'),
]
