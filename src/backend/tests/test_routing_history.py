import json
from unittest.mock import Mock, patch
from uuid import uuid4

from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.chat import trace, views
from config.http import DeskError


@override_settings(VOC_POLICY_ROUTING="shadow")
class RoutingHistoryTests(SimpleTestCase):
    def setUp(self):
        self.url = reverse("policy:routing")
        self.actor = dict(company_id=uuid4(), is_company_admin=True, staff_user_id=uuid4(),
                          can_lookup_policy=True, restricted_menu_codes=[])
        self.cursor = Mock()
        snapshot = self.enterContext(patch("apps.chat.views.read_snapshot"))
        snapshot.return_value.__enter__.return_value = self.cursor
        self.identity = self.enterContext(patch("apps.chat.access.current_actor"))

    def request(self):
        self.identity.return_value = dict(self.actor, password_hash="fixture")
        return views.routing_history(RequestFactory().get(self.url, {"company_id": uuid4()}))

    def test_admin_lookup_and_lineage_permissions_are_all_required(self):
        for change in (dict(is_company_admin=False), dict(can_lookup_policy=False),
                       dict(restricted_menu_codes=["lineage"])):
            with self.subTest(change=change), patch.dict(self.actor, change):
                with self.assertRaises(DeskError) as caught:
                    self.request()
                self.assertEqual(caught.exception.status, 403)
                self.cursor.execute.assert_not_called()
                if self.actor["is_company_admin"]:
                    self.assertNotIn(self.url, render_to_string("chat/policy_libraries.html", {"actor": self.actor}))

    def test_read_only_empty_and_legacy(self):
        self.assertEqual(views.routing_history(RequestFactory().post(self.url)).status_code, 405)
        self.cursor.fetchall.return_value = [(uuid4(), timezone.now(), '[]')]
        response = self.request()
        self.assertContains(response, "아직 표시할 자동 판단 내역이 없습니다.")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.cursor.execute.call_args.args[1], (self.actor["company_id"], trace.ROUTING_RUN_LIMIT))

    def test_multiple_decisions_with_bounded_labels_and_metrics(self):
        route = dict(requested_mode="auto", strategy="shadow", selected_mode="standard", recommended_mode="detailed",
                     outcome="answered", score_gap=0, top1_score="비공개", reason_codes=["EXCEPTION", "비공개"])
        routes = [route, dict(route, strategy="active", selected_mode="detailed", outcome="abstain"),
                  dict(route, selected_mode=[]), dict(route, strategy="비공개"), {}, None]
        self.cursor.fetchall.return_value = [(uuid4(), timezone.now(), json.dumps(routes))]
        response = self.request()
        self.assertContains(response, "최상위 조항에 예외 조건이 있음", count=2)
        self.assertContains(response, "0.0000")
        self.assertContains(response, "코사인 유사도")
        self.assertContains(response, "0 이상 0.03 미만")
        self.assertContains(response, "교집합을 합집합")
        self.assertContains(response, "자동 모드 기록 <strong>1건</strong>")
        self.assertContains(response, "자동 판단 2건")
        self.assertContains(response, "비교 기록 (Shadow)")
        self.assertContains(response, "운영 적용")
        self.assertContains(response, "추천과 적용이 다른 항목만")
        self.assertContains(response, 'class="routing-different"', count=1)
        self.assertContains(response, "답변 보류")
        self.assertNotContains(response, "비공개")
        history = trace.routing_history(self.cursor, self.actor["company_id"])
        self.assertEqual([history[k] for k in ("different", "detailed", "answered")], [1, 1, 1])

    @override_settings(VOC_POLICY_ROUTING="comparison")
    def test_comparison_strategy_is_visible_in_history(self):
        route = dict(requested_mode="auto", strategy="comparison", selected_mode="detailed",
                     recommended_mode="detailed", outcome="answered", reason_codes=["COMPARISON"])
        self.cursor.fetchall.return_value = [(uuid4(), timezone.now(), json.dumps([route]))]
        response = self.request()
        self.assertContains(response, "비교 질문만 적용", count=2)
        self.assertContains(response, "자동 판단 1건")
