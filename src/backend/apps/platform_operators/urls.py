from django.urls import path

from . import views


app_name = "platform_operators"
urlpatterns = [
    path("", views.console, name="console"),
    path("login/", views.login, name="login"),
    path("logout/", views.logout, name="logout"),
    path("styles.css", views.console, {"filename": "styles.css"}),
    path("app.js", views.console, {"filename": "app.js"}),
]
