import json
from urllib.parse import urlencode

from config.database import fetch_rows
from config.http import DeskError
from django import forms
from django.core import signing
from django.db import connection, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods, require_POST

from apps.accounts.presentation.views import session_token
from apps.accounts.roles import VOC_ROLES
from apps.accounts.services import (
    current_actor,
    require_settings_admin,
    settings_employee,
)
from apps.assignment.repository import routing_options, save_route, team_choices
from apps.assignment.services import UNLIMITED, refill_team

from ..capacity import ACTIVE
from ..policy import adopt_defaults, sync
from .forms import AssignmentPolicyForm

BASE = "/settings/assignment/"
FIELDS = ("enabled", "batch_size", "refill_mode")


def describe(rule):
    size = rule["batch_size"]
    return dict(
        rule,
        limit="무제한" if size == UNLIMITED else f"{size}건",
        mode="즉시 보충"
        if size in (1, UNLIMITED) or rule["refill_mode"] == "immediate"
        else "전체 소진 후 충원",
    )


def merge(parent, own):
    return describe({k: own[k] if own.get(k) is not None else parent[k] for k in FIELDS})


class RuleForm(forms.Form):
    enabled = forms.ChoiceField(label="자동 배정", choices=[("on", "ON"), ("off", "OFF")])
    capacity = forms.ChoiceField(
        label="자동 배정 한도", choices=[("fixed", "건수 지정"), ("all", "무제한")]
    )
    batch_size = forms.IntegerField(label="한도 건수", required=False, min_value=1, max_value=UNLIMITED - 1)
    refill_mode = forms.ChoiceField(
        label="충원 방식", choices=[("immediate", "빈자리마다 즉시 보충"), ("after_all", "전체 소진 후 충원")]
    )

    def __init__(self, data, own, parent):
        size = own.get("batch_size")
        super().__init__(
            data,
            initial={
                "enabled": {True: "on", False: "off", None: "inherit"}[own.get("enabled")],
                "capacity": "inherit" if not size else "all" if size == UNLIMITED else "fixed",
                "batch_size": (size or parent.get("batch_size"))
                if (size or parent.get("batch_size")) != UNLIMITED
                else None,
                "refill_mode": own.get("refill_mode") or "inherit",
            },
        )
        if parent:
            for key, label in [
                ("enabled", "ON" if parent["enabled"] else "OFF"),
                ("capacity", parent["limit"]),
                ("refill_mode", parent["mode"]),
            ]:
                field = self.fields[key]
                field.choices = [("inherit", f"상위 규칙 따르기 · {label}"), *field.choices]

    def clean(self):
        d = super().clean()
        if d.get("capacity") == "fixed" and not d.get("batch_size") and not self.errors.get("batch_size"):
            self.add_error("batch_size", "1 이상의 건수를 입력해 주세요.")
        return d

    def values_for_db(self):
        d = self.cleaned_data
        return (
            {"on": True, "off": False, "inherit": None}[d["enabled"]],
            {"fixed": d.get("batch_size"), "all": UNLIMITED, "inherit": None}[d["capacity"]],
            None if d["refill_mode"] == "inherit" else d["refill_mode"],
        )


@require_http_methods(["GET", "POST"])
def dashboard(request, kind="home", team=None, staff_uuid=None):
    saving = request.method == "POST"
    query = request.GET.get("q", "").strip()[:100]
    with transaction.atomic(), connection.cursor() as cur:
        actor = current_actor(session_token(request), cur)
        require_settings_admin(actor)
        cid = actor["company_id"]
        if saving:
            cur.execute("SELECT company_id FROM company WHERE company_id=%s FOR NO KEY UPDATE", (cid,))
        teams = {str(t["team_id"]): t for t in team_choices(cur, cid)}
        if team and str(team) not in teams:
            raise DeskError(404, "TEAM", "팀을 찾을 수 없습니다.")
        cur.execute(
            """SELECT NULL::uuid,NULL::uuid,assignment_defaults::text FROM company WHERE company_id=%s
            UNION ALL SELECT team_id,NULL,assignment_overrides::text FROM team
              WHERE company_id=%s AND assignment_overrides<>'{}'::jsonb
            UNION ALL SELECT NULL,staff_user_id,coalesce(assignment_overrides,jsonb_build_object(
              'enabled',is_enabled,'batch_size',batch_size,'refill_mode',refill_mode))::text FROM staff_assignment_policy
              WHERE company_id=%s AND assignment_overrides IS DISTINCT FROM '{}'::jsonb""",
            (cid, cid, cid),
        )
        rules = {(str(t or ""), str(s or "")): json.loads(v) if v else None for t, s, v in cur.fetchall()}
        configured = bool(rules["", ""])
        common = describe(rules["", ""] or dict(enabled=False, batch_size=1, refill_mode="after_all"))
        for key, t in teams.items():
            t.update(
                rule=merge(common, rules.get((key, ""), {})), custom=(key, "") in rules, count=0, exceptions=0
            )
        cur.execute(
            """SELECT staff_user_id,team_id,coalesce(name,email) AS name,email FROM staff_user s
          WHERE company_id=%s AND coalesce(role,'agent')=ANY(%s) AND to_jsonb(s)->>'deactivated_at' IS NULL
          ORDER BY name,staff_user_id""",
            (cid, list(VOC_ROLES)),
        )
        people = fetch_rows(cur)
        for p in people:
            group = teams.get(str(p["team_id"]))
            key = ("", str(p["staff_user_id"]))
            p.update(
                group=group,
                custom=key in rules,
                rule=merge(group["rule"] if group else common, rules.get(key, {})),
            )
            if group:
                group["count"] += 1
                group["exceptions"] += int(p["custom"])
        back = BASE
        if query:
            back += "?" + urlencode({"q": query})
        selected = teams.get(str(team))
        form = None
        parent = None
        own = {}
        categories, revision = [], None
        heading = "자동 배정 설정"
        if kind == "person":
            settings_employee(cur, actor, staff_uuid, lock=saving)
            person = next(p for p in people if str(p["staff_user_id"]) == str(staff_uuid))
            selected = person["group"]
            if selected and not query:
                back = BASE + "team/" + str(selected["team_id"]) + "/"
            heading = person["name"] + " · 개인 규칙"
            parent = selected["rule"] if selected else common
            own = rules.get(("", str(staff_uuid)), {})
        elif kind == "team":
            people = [p for p in people if p["group"] is selected]
            heading = selected["name"]
            categories, revision = category_state(cur, cid, team, heading)
            parent = common
            own = rules.get((str(team), ""), {})
        elif kind == "common":
            heading = "공통 규칙"
            own = common
        elif query:
            people = [p for p in people if query.casefold() in (p["name"] + " " + p["email"]).casefold()]
        if kind != "home":
            legacy = (
                saving and kind == "person" and "capacity" not in request.POST and "reset" not in request.POST
            )
            form = (
                AssignmentPolicyForm(request.POST)
                if legacy
                else RuleForm(request.POST if saving else None, own, parent)
            )
            reset = parent and request.POST.get("reset") == "1"
            if saving and (reset or form.is_valid()):
                values = (
                    (None, None, None)
                    if reset
                    else tuple(form.cleaned_data[k] for k in FIELDS)
                    if legacy
                    else form.values_for_db()
                )
                rule = {k: v for k, v in zip(FIELDS, values) if v is not None}
                cur.execute("SELECT staff_user_id,batch_size FROM staff_assignment_policy WHERE company_id=%s", (cid,))
                previous = dict(cur.fetchall())
                if kind == "person":
                    sync(cur, cid, staff_uuid, rule)
                else:
                    if kind == "team":
                        cur.execute(
                            "UPDATE team SET assignment_overrides=%s::jsonb WHERE company_id=%s AND team_id=%s",
                            (json.dumps(rule), cid, team),
                        )
                    else:
                        mode = request.POST.get("sentiment_enabled")
                        if mode in ("on", "off"):
                            rule["sentiment_enabled"] = mode == "on"
                        elif "sentiment_enabled" in common:
                            rule["sentiment_enabled"] = common["sentiment_enabled"]
                        if not configured:
                            adopt_defaults(cur, cid, rule)
                        cur.execute(
                            "UPDATE company SET assignment_defaults=%s::jsonb WHERE company_id=%s",
                            (json.dumps(rule), cid),
                        )
                    if configured or kind == "common":
                        sync(cur, cid)
                    else:
                        raise DeskError(409, "SET_DEFAULTS", "공통 규칙을 먼저 저장해 주세요.")
                # Evaluate actual inherited values in this transaction, before any refills.
                lowered = []
                if any(cap > 1 for cap in previous.values()):
                    cur.execute("SELECT staff_user_id,batch_size FROM staff_assignment_policy WHERE company_id=%s", (cid,))
                    lowered = [uid for uid, cap in cur.fetchall() if cap < previous.get(uid, cap)]
                if lowered:
                    cur.execute(f"""
                        SELECT p.staff_user_id, p.batch_size, count(*)
                        FROM staff_assignment_policy p JOIN visible_ticket t
                          ON t.company_id=p.company_id AND t.assignee_id=p.staff_user_id
                        WHERE p.company_id=%s AND p.staff_user_id=ANY(%s::uuid[]) AND {ACTIVE}
                        GROUP BY p.staff_user_id, p.batch_size HAVING count(*)>p.batch_size
                        ORDER BY p.staff_user_id
                    """, (cid, lowered))
                    affected = [(str(uid), cap, held) for uid, cap, held in cur.fetchall()]
                    if affected:
                        signature = signing.Signer(salt="capacity.lower").signature(
                            str((actor["staff_user_id"], request.path, values, affected))
                        )
                        if request.POST.get("confirm_lower") != signature:
                            transaction.set_rollback(True)
                            return render(request, "assignment/lower_capacity.html", dict(
                                actor=actor, heading=heading, cancel_url=request.path, active="settings", management_section="work",
                                management_tab="assignment", count=len(affected),
                                excess=sum(n-cap for _, cap, n in affected), signature=signature,
                                fields=[(k, v) for k, v in request.POST.items()
                                        if k in ("enabled", "capacity", "batch_size", "refill_mode", "reset", "unlimited", "sentiment_enabled")],
                            ), status=409)
                if not legacy:
                    for tid in sorted(teams):
                        refill_team(cur, cid, tid)
                    refill_team(cur, cid, None)
                dest = request.path if kind == "team" else back
                return redirect(dest + ("&" if "?" in dest else "?") + "saved=1")
    return render(
        request,
        "assignment/rules.html",
        dict(
            actor=actor,
            active="settings",
            management_section="work",
            management_tab="assignment",
            configured=configured,
            kind=kind,
            heading=heading,
            categories=categories,
            revision=revision,
            common=common,
            teams=teams.values(),
            people=people,
            query=query,
            back=back,
            selected=selected,
            form=form,
            parent=parent,
            custom=bool(own),
            effective=merge(parent, own) if parent else common,
            unlimited=UNLIMITED,
        ),
        status=400 if saving else 200,
    )


def category_state(cur, cid, team, name):
    categories, _ = routing_options(cur, cid)
    mapping = [(str(c["category_id"]), c["name"], str(c["team_id"]), c["team_name"]) for c in categories]
    revision = signing.Signer(salt="assignment.routes").signature(str((cid, team, name, mapping)))
    return categories, revision


@require_POST
def team_categories(request, team):
    with transaction.atomic(), connection.cursor() as cur:
        actor = current_actor(session_token(request), cur)
        require_settings_admin(actor)
        cid = actor["company_id"]
        cur.execute("SELECT company_id FROM company WHERE company_id=%s FOR NO KEY UPDATE", (cid,))
        cur.execute("SELECT name FROM team WHERE company_id=%s AND team_id=%s FOR SHARE", (cid, team))
        target = cur.fetchone()
        if not target:
            raise DeskError(404, "TEAM", "팀을 찾을 수 없습니다.")
        categories, revision = category_state(cur, cid, team, target[0])
        if request.POST.get("revision") != revision:
            return JsonResponse({"error": "카테고리 또는 담당 팀이 변경됐습니다. 새로고침 후 다시 선택하세요."}, status=409)
        selected = set(request.POST.getlist("category"))
        if selected.difference(str(c["category_id"]) for c in categories):
            return JsonResponse({"error": "회사에 등록된 카테고리만 선택할 수 있습니다."}, status=422)
        changes = []
        transfers = []
        for c in categories:
            checked = str(c["category_id"]) in selected
            if checked == (c["team_id"] == team):
                continue
            changes.append((c["category_id"], team if checked else None))
            if checked and c["team_id"] is not None:
                transfers.append({"category": c["name"], "previous": c["team_name"]})
        if transfers:
            signature = signing.Signer(salt="assignment.transfer").signature(
                str((actor["staff_user_id"], revision, sorted(selected)))
            )
            if request.POST.get("confirm") != signature:
                return JsonResponse({"transfers": transfers, "target": target[0], "confirm": signature})
        for category_id, owner in changes:
            save_route(cur, cid, category_id, owner)
        _, revision = category_state(cur, cid, team, target[0])
        return JsonResponse({"revision": revision, "changed": len(changes)})
