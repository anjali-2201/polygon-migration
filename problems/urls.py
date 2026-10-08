from django.urls import path

from . import views

app_name = 'problems'

urlpatterns = [
    path('', views.index, name='index'),
    path('health/', views.health, name='health'),
]
