from django import forms
from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from . import services


ASSET_TYPES = {"styles.css": "text/css; charset=utf-8", "app.js": "text/javascript; charset=utf-8"}


class LoginForm(forms.Form):
    email = forms.EmailField(max_length=254)
    password = forms.CharField(max_length=256, strip=False)


def ensure_enabled():
    if not settings.OPERATOR_CONSOLE_ENABLED:
        raise Http404


@require_http_methods(["GET", "POST"])
def login(request):
    ensure_enabled()
    token = request.COOKIES.get(services.COOKIE_NAME)
    if request.method == "GET":
        if services.active_session(token):
            return redirect("platform_operators:console")
        return render(request, "platform_operators/login.html")

    form = LoginForm(request.POST)
    if form.is_valid():
        operator = services.authenticate(form.cleaned_data["email"].lower(), form.cleaned_data["password"])
        if operator:
            services.revoke_session(token)
            response = redirect("platform_operators:console")
            response.set_cookie(
                services.COOKIE_NAME, services.issue_session(operator), path=services.COOKIE_PATH,
                max_age=services.SESSION_SECONDS, httponly=True, samesite="Lax",
                secure=request.is_secure() or settings.SESSION_COOKIE_SECURE,
            )
            return response
    return render(request, "platform_operators/login.html", {
        "email": request.POST.get("email", ""), "error": "이메일 또는 비밀번호를 확인해 주세요.",
    }, status=401)


@require_POST
def logout(request):
    ensure_enabled()
    services.revoke_session(request.COOKIES.get(services.COOKIE_NAME))
    response = redirect("platform_operators:login")
    response.delete_cookie(services.COOKIE_NAME, path=services.COOKIE_PATH, samesite="Lax")
    return response


@require_safe
def console(request, filename="index.html"):
    ensure_enabled()
    if not services.active_session(request.COOKIES.get(services.COOKIE_NAME)):
        if filename == "index.html":
            return redirect("platform_operators:login")
        raise Http404

    path = settings.BASE_DIR.parent / "operator-console" / filename
    try:
        if filename == "index.html":
            markup = path.read_text(encoding="utf-8")
            logout_form = render_to_string("platform_operators/logout.html", request=request)
            return HttpResponse(markup.replace("<!-- operator-console:session-actions -->", logout_form, 1))
        return FileResponse(path.open("rb"), content_type=ASSET_TYPES[filename])
    except FileNotFoundError as error:
        raise Http404 from error
