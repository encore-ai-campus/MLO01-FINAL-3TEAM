from django.urls import path
from . import views

app_name = "accounts"
urlpatterns = [
    path("login/", views.login, name="login"),
    path("logout/", views.logout, name="logout"),
    path("api/auth/login", views.api_login),
    path("api/auth/resume", views.resume, name="resume"),
    path("api/auth/me", views.me),
    path("api/auth/logout", views.api_logout),
    path("settings/account/", views.account, name="account"),
    path("settings/staff/", views.staff_directory, name="staff-directory"),
    path("settings/permissions/", views.permissions, name="permissions"),
    path("settings/permissions/<uuid:staff_uuid>/", views.employee_permissions, name="employee-permissions"),
]
