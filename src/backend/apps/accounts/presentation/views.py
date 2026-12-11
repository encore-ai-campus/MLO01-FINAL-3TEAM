import json
from urllib.parse import urlencode

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.http import HttpResponse, JsonResponse
from django.middleware.csrf import rotate_token
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.decorators.debug import sensitive_post_parameters

from config.http import DeskError
from .. import repository, services
from ..department_policy import CODES as DEPARTMENT_CODES, PERMISSION_GROUPS
from ..repository import SESSION_SECONDS
from ..roles import (
    ROLE_NAMES, SUPER_ADMIN, VOC_ADMIN, is_voc_role, may_change_account_role, may_delete_account, may_edit_account,
)
from .forms import (
    DepartmentForm, PasswordChangeForm, StaffCreationForm, StaffProfileForm, StaffRoleForm, WorkPermissionsForm, credentials,
)

# Existing API clients retain their /api cookie. The desk token covers server-rendered pages.
COOKIE_PATHS = {"voc_desk_session": "/", "voc_session": "/api"}


def session_token(request):
    return request.COOKIES.get("voc_desk_session") or request.COOKIES.get("voc_session")


def authenticated_response(request, response, token):
    rotate_token(request)
    for name, path in COOKIE_PATHS.items():
        response.set_cookie(name, token, max_age=SESSION_SECONDS, path=path, httponly=True,
                            secure=request.is_secure() or settings.SESSION_COOKIE_SECURE, samesite="Lax")
    return response


def clear_session(request, response):
    for token in {request.COOKIES.get(name) for name in COOKIE_PATHS}:
        services.logout(token)
    for name, path in COOKIE_PATHS.items():
        response.delete_cookie(name, path=path, samesite="Lax")
    return response


@require_POST
def api_login(request):
    try:
        body = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        body = None
    email, password = credentials(body if isinstance(body, dict) else {})
    return authenticated_response(request, JsonResponse({"email": email}), services.login(email, password))


@require_GET
def me(request):
    actor = services.current_actor(session_token(request))
    return JsonResponse({"email": actor["email"], "name": actor["name"]})


@require_POST
def api_logout(request):
    return clear_session(request, HttpResponse(status=204))


@require_GET
def resume(request):
    # A cookie issued by the previous desk at Path=/api reaches this URL.
    dest = safe_destination(request)
    legacy_token = request.COOKIES.get("voc_session")
    if legacy_token:
        try:
            services.current_actor(legacy_token)
        except DeskError as error:
            if error.code != "LOGIN_REQUIRED":
                raise
        else:
            response = redirect(dest)
            response.set_cookie("voc_desk_session", legacy_token, max_age=SESSION_SECONDS, path="/",
                                httponly=True, secure=request.is_secure() or settings.SESSION_COOKIE_SECURE,
                                samesite="Lax")
            return response
    return redirect(reverse("accounts:login") + "?" + urlencode({"next": dest}))


def safe_destination(request):
    dest = request.POST.get("next") or request.GET.get("next")
    if dest and url_has_allowed_host_and_scheme(dest, {request.get_host()}, require_https=request.is_secure()):
        return dest
    return reverse("index")


@require_GET
def entry(request):
    actor = services.current_actor(session_token(request))
    if actor["role"] == SUPER_ADMIN:
        return redirect("accounts:staff-directory")
    restricted = actor["restricted_menu_codes"]
    if actor["can_view_engineering"]:
        if "lineage" not in restricted:
            return redirect("preferences:lineage")
        if "training" not in restricted:
            return redirect("preferences:model-training")
    if actor["can_read"] and "tickets" not in restricted:
        return redirect("tickets:list")
    if "profile" not in restricted:
        return redirect("accounts:account")
    if "personal" not in restricted:
        return redirect("preferences:display")
    raise DeskError(403, "DEPARTMENT_MENU_RESTRICTED", "현재 부서에서 열 수 있는 메뉴가 없습니다.")


@require_http_methods(["GET", "POST"])
@ensure_csrf_cookie
def login(request):
    dest = safe_destination(request)
    if request.method == "POST":
        try:
            email, password = credentials(request.POST)
            token = services.login(email, password)
        except DeskError as error:
            return render(request, "accounts/login.html", {
                "email": request.POST.get("email", ""), "next": dest,
                "error": error.message, "error_code": error.code,
            }, status=error.status)
        return authenticated_response(request, redirect(dest), token)
    if session_token(request):
        try:
            services.current_actor(session_token(request))
        except DeskError as error:
            if error.code != "LOGIN_REQUIRED":
                raise
        else:
            return redirect(dest)
    return render(request, "accounts/login.html", {"next": dest})


@require_POST
def logout(request):
    return clear_session(request, redirect("accounts:login"))


@require_http_methods(["GET", "POST"])
def account(request):
    token = session_token(request)
    saving = request.method == "POST"
    with connection.cursor() as cursor:
        actor = services.current_actor(token, cursor)
        team_name = repository.staff_team_name(cursor, actor) if actor["team_id"] else None
    form = PasswordChangeForm(request.POST if saving else None)
    if saving and form.is_valid():
        data = form.cleaned_data
        if services.change_password(token, data["current_password"], data["new_password"]):
            rotate_token(request)
            return redirect(reverse("accounts:account") + "?changed=1")
        form.add_error("current_password", "현재 비밀번호를 확인해 주세요.")
    return render(request, "accounts/account.html", {
        "actor": actor, "active": "settings", "personal_tab": "account",
        "team_name": team_name, "role_name": ROLE_NAMES.get(actor["role"], actor["role"]),
        "password_form": form,
    }, status=400 if saving else 200)


@require_GET
def departments(request):
    query = request.GET.get("q", "").strip()
    with connection.cursor() as cursor:
        actor = services.current_actor(session_token(request), cursor)
        services.account_roles(actor)
        teams = repository.department_overview(cursor, actor["company_id"])
    query_key = query.casefold()
    return render(request, "accounts/departments.html", {
        "actor": actor, "active": "settings", "management_section": "hr", "management_tab": "departments",
        "departments": [team for team in teams if query_key in team["name"].casefold()],
        "query": query,
    })


def department_actor(request, cursor, *, lock):
    actor = services.current_actor(session_token(request), cursor, lock=lock)
    if not actor["is_company_admin"]:
        raise DeskError(403, "DEPARTMENT_MANAGEMENT_FORBIDDEN", "회사 관리자만 부서를 변경할 수 있습니다.")
    return actor


@require_http_methods(["GET", "POST"])
def department_permissions(request, team_id):
    saving = request.method == "POST"
    with transaction.atomic(), connection.cursor() as cursor:
        actor = department_actor(request, cursor, lock=saving)
        if not actor["is_super_admin"]:
            raise DeskError(403, "DEPARTMENT_PERMISSIONS_FORBIDDEN", "슈퍼 어드민만 부서 권한을 변경할 수 있습니다.")
        company = actor["company_id"]
        if saving:
            if repository.company_department(cursor, company, team_id, lock=True) is None:
                raise DeskError(404, "DEPARTMENT_NOT_FOUND", "부서를 찾을 수 없습니다.")
            allowed = set(request.POST.getlist("allow"))
            if request.POST.get("department_permissions") != "1" or not allowed <= DEPARTMENT_CODES:
                raise DeskError(400, "DEPARTMENT_PERMISSIONS_INVALID", "부서 권한 항목을 확인해 주세요.")
            repository.save_department_restrictions(cursor, company, team_id, DEPARTMENT_CODES - allowed)
            return redirect("accounts:departments")
        departments = repository.department_overview(cursor, company, team_id=team_id)
        if not departments:
            raise DeskError(404, "DEPARTMENT_NOT_FOUND", "부서를 찾을 수 없습니다.")
        restricted = set(repository.department_restrictions(cursor, company, team_id))
    return render(request, "accounts/department_permissions.html", {
        "actor": actor, "active": "settings", "management_section": "hr", "management_tab": "departments",
        "department": departments[0],
        "permission_groups": [
            (group, [(code, label, scope, code not in restricted) for code, label, scope in permissions])
            for group, permissions in PERMISSION_GROUPS
        ],
    })


@require_http_methods(["GET", "POST"])
def manage_department(request, team_id=None):
    saving = request.method == "POST"
    with transaction.atomic(), connection.cursor() as cursor:
        actor = department_actor(request, cursor, lock=saving)
        company = actor["company_id"]
        name = None
        if team_id is not None:
            name = repository.company_department(cursor, company, team_id, lock=saving)
            if name is None:
                raise DeskError(404, "DEPARTMENT_NOT_FOUND", "부서를 찾을 수 없습니다.")
        form = DepartmentForm(request.POST if saving else None, initial={"name": name})
        if saving and form.is_valid():
            if repository.save_department(cursor, company, team_id, form.cleaned_data["name"]):
                result = "updated" if team_id is not None else "saved"
                return redirect(reverse("accounts:departments") + f"?{result}=1")
            form.add_error("name", "같은 이름의 부서가 이미 등록되어 있습니다.")
    return render(request, "preferences/form.html", {
        "actor": actor, "active": "settings", "management_section": "hr", "management_tab": "departments",
        "title": "부서 수정" if team_id is not None else "부서 등록",
        "form": form, "back_url": "accounts:departments",
    }, status=400 if saving else 200)


@require_http_methods(["GET", "POST"])
def delete_department(request, team_id):
    saving = request.method == "POST"
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            actor = department_actor(request, cursor, lock=saving)
            company = actor["company_id"]
            name = repository.company_department(cursor, company, team_id, lock=saving)
            if name is None:
                raise DeskError(404, "DEPARTMENT_NOT_FOUND", "부서를 찾을 수 없습니다.")
            if saving and repository.delete_department(cursor, company, team_id):
                return redirect(reverse("accounts:departments") + "?deleted=1")
    except IntegrityError as exc:
        cause = exc.__cause__
        if (getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)) != "23503":
            raise
    return render(request, "accounts/retire_department.html", {
        "actor": actor, "active": "settings", "management_section": "hr", "management_tab": "departments",
        "department": name, "in_use": saving,
    }, status=409 if saving else 200)


@require_GET
def staff_directory(request):
    with connection.cursor() as cursor:
        actor = services.current_actor(session_token(request), cursor)
        staff = services.directory_staff(cursor, actor)
        teams = list(dict.fromkeys(name for _, name in repository.company_teams(cursor, actor["company_id"])))
    query = request.GET.get("q", "").strip()
    selected_team = request.GET.get("team", "")

    query_key = query.casefold()
    matching = [
        {**employee, "role_name": ROLE_NAMES.get(employee["role"], employee["role"]),
         "can_edit": may_edit_account(actor["role"], employee["role"]),
         "can_change_role": may_change_account_role(actor["role"], employee["role"]),
         "can_delete": may_delete_account(actor["role"], employee["role"] or "agent")}
        for employee in staff
        if (not selected_team or employee["team"] == selected_team)
        and (query_key in employee["name"].casefold() or query_key in employee["email"].casefold())
    ]
    return render(request, "accounts/staff_directory.html", {
        "actor": actor, "active": "settings", "management_section": "hr", "management_tab": "staff",
        "staff": matching, "teams": teams, "query": query, "selected_team": selected_team,
    })


@sensitive_post_parameters("password")
@require_http_methods(["GET", "POST"])
def manage_staff(request, staff_uuid=None):
    saving = request.method == "POST"
    with transaction.atomic(), connection.cursor() as cursor:
        actor = services.current_actor(session_token(request), cursor, lock=saving)
        roles = services.account_roles(actor)
        company = actor["company_id"]
        target = None
        if staff_uuid is not None:
            target = repository.company_employee(cursor, company, staff_uuid, lock=saving)
            if not target or not may_edit_account(actor["role"], target["role"]):
                raise DeskError(404, "STAFF_NOT_FOUND", "직원을 찾을 수 없습니다.")
        domain, teams = repository.account_options(cursor, company)
        data = request.POST if saving else None
        if target:
            initial = {**target, "role": target["role"] or "agent",
                       "team_id": str(target["team_id"]) if target["team_id"] else ""}
            if may_change_account_role(actor["role"], target["role"]):
                form = StaffRoleForm(data, domain=domain, teams=teams, roles=roles, initial=initial)
            else:
                form = StaffProfileForm(data, domain=domain, teams=teams, initial=initial)
        else:
            form = StaffCreationForm(data, domain=domain, teams=teams, roles=roles)
        if saving and form.is_valid():
            values = form.cleaned_data
            if not repository.account_email_available(cursor, values["email"], staff_uuid):
                form.add_error("email", "이미 등록된 회사 이메일입니다.")
            else:
                if target:
                    role = values.get("role", target["role"])
                    if is_voc_role(target["role"]) and not is_voc_role(role):
                        services.require_handover_complete(cursor, company, target["staff_user_id"])
                    if not repository.update_company_account(cursor, company, target, values):
                        raise DeskError(503, "PERMISSIONS_UNAVAILABLE", "계정을 수정할 권한 설정이 준비되지 않았습니다.")
                elif not repository.create_company_account(cursor, actor, values, services.hasher.hash(values["password"])):
                    raise DeskError(503, "PERMISSIONS_UNAVAILABLE", "계정을 생성할 권한 설정이 준비되지 않았습니다.")
                result = "updated" if target else "saved"
                return redirect(reverse("accounts:staff-directory") + f"?{result}=1")
    return render(request, "preferences/form.html", {
        "actor": actor, "active": "settings", "title": "사원 수정" if target else "사원 등록",
        "form": form, "back_url": "accounts:staff-directory", "management_section": "hr", "management_tab": "staff",
    }, status=400 if saving else 200)


@require_http_methods(["GET", "POST"])
def retire_staff(request, staff_uuid):
    saving = request.method == "POST"
    with transaction.atomic(), connection.cursor() as cursor:
        actor = services.current_actor(session_token(request), cursor, lock=saving)
        services.account_roles(actor)
        target = repository.company_employee(cursor, actor["company_id"], staff_uuid, lock=saving)
        if not target or not may_delete_account(actor["role"], target["role"] or "agent"):
            raise DeskError(404, "STAFF_NOT_FOUND", "직원을 찾을 수 없습니다.")
        if saving:
            if is_voc_role(target["role"]):
                services.require_handover_complete(cursor, actor["company_id"], staff_uuid)
            repository.deactivate_company_account(cursor, actor["company_id"], staff_uuid)
            return redirect(reverse("accounts:staff-directory") + "?deleted=1")
    return render(request, "accounts/retire_staff.html", {
        "actor": actor, "active": "settings", "staff": target, "management_section": "hr", "management_tab": "staff",
    })


@require_GET
def permissions(request):
    with connection.cursor() as cursor:
        actor = services.current_actor(session_token(request), cursor)
        staff = services.work_permission_targets(cursor, actor)
    return render(request, "preferences/employees.html", {
        "actor": actor, "active": "settings", "title": "업무 권한 설정", "staff": staff,
        "employee_url": "accounts:employee-permissions", "management_section": "hr", "management_tab": "permissions",
    })


@require_http_methods(["GET", "POST"])
def employee_permissions(request, staff_uuid):
    saving = request.method == "POST"
    with transaction.atomic(), connection.cursor() as cursor:
        actor = services.current_actor(session_token(request), cursor, lock=saving)
        company = actor["company_id"]
        targets = services.work_permission_targets(cursor, actor, staff_uuid=staff_uuid, lock=saving)
        if not targets:
            raise DeskError(404, "STAFF_NOT_FOUND", "직원을 찾을 수 없습니다.")
        staff = targets[0]
        codes = services.WORK_PERMISSION_CODES
        choices = [(code, label) for code, label in services.WORK_PERMISSIONS
                   if code != services.DASHBOARD_READ or staff["role"] == VOC_ADMIN]
        granted = repository.work_permissions(cursor, company, staff_uuid, [code for code, _ in choices])
        form = WorkPermissionsForm(request.POST if saving else None, permissions=choices,
                                   initial={"permissions": granted})
        if saving and form.is_valid():
            if not repository.set_work_permissions(cursor, company, staff_uuid, codes, form.cleaned_data["permissions"]):
                raise DeskError(503, "PERMISSIONS_UNAVAILABLE", "업무 권한을 저장할 수 없습니다. 설정 스키마 적용 상태를 확인해 주세요.")
            return redirect(reverse("accounts:permissions") + "?saved=1")
    return render(request, "accounts/work_permissions.html", {
        "actor": actor, "active": "settings", "title": "업무 권한 설정", "subject": staff["name"],
        "form": form, "back_url": "accounts:permissions", "management_section": "hr", "management_tab": "permissions",
    }, status=400 if saving else 200)
