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
    path("settings/departments/", views.departments, name="departments"),
    path("settings/departments/<uuid:team_id>/permissions/", views.department_permissions, name="department-permissions"),
    path("settings/departments/new/", views.manage_department, name="department-create"),
    path("settings/departments/<uuid:team_id>/edit/", views.manage_department, name="department-edit"),
    path("settings/departments/<uuid:team_id>/delete/", views.delete_department, name="department-delete"),
    path("settings/staff/", views.staff_directory, name="staff-directory"),
    path("settings/staff/new/", views.manage_staff, name="staff-create"),
    path("settings/staff/<uuid:staff_uuid>/edit/", views.manage_staff, name="staff-edit"),
    path("settings/staff/<uuid:staff_uuid>/delete/", views.retire_staff, name="staff-delete"),
    path("settings/permissions/", views.permissions, name="permissions"),
    path("settings/permissions/<uuid:staff_uuid>/", views.employee_permissions, name="employee-permissions"),
]
