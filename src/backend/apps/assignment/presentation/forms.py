from django import forms

from apps.tickets.presentation.forms import SENTIMENTS


class AssignmentPolicyForm(forms.Form):
    enabled = forms.BooleanField(label="자동 배정 사용", required=False)
    batch_size = forms.IntegerField(
        label="배정 건수", min_value=1, max_value=2147483647,
        widget=forms.NumberInput(attrs={"list": "assignment-batch-sizes"}),
        help_text="1, 5, 10 중에서 선택하거나 건수를 직접 입력하세요.",
    )
    refill_mode = forms.ChoiceField(label="재배정 시점", choices=(
        ("immediate", "소진 즉시 보충"),
        ("after_all", "전체 소진 후 재배정"),
    ))


class CategoryNameForm(forms.Form):
    name = forms.CharField(label="새 카테고리명", max_length=80, error_messages={"required": "새 이름을 입력해 주세요."},
                           help_text="우리 회사의 기존 티켓과 신속답변에도 새 이름이 적용됩니다. 담당 부서는 유지됩니다.")
    previous = forms.CharField(widget=forms.HiddenInput, strip=False)


class CategoryRouteForm(forms.Form):
    category_id = forms.UUIDField()
    team_id = forms.UUIDField(required=False)


class CategoryChangeForm(forms.Form):
    category_id = forms.UUIDField()
    reason = forms.CharField(max_length=1000, required=False)
    feature_snapshot_id = forms.UUIDField(required=False)


class SentimentField(forms.ChoiceField):
    def valid_value(self, value):
        return value == "매우 부정" or super().valid_value(value)


class AnalysisChangeForm(CategoryChangeForm):
    category_id = forms.UUIDField(required=False)
    sentiment = SentimentField(choices=[(value, value) for value in SENTIMENTS], required=False)
    team_id = forms.UUIDField(required=False)
    is_urgent = forms.TypedChoiceField(
        choices=(("", "기록하지 않음"), ("yes", "긴급"), ("no", "일반")),
        coerce=lambda value: value == "yes", empty_value=None, required=False,
    )


class CategoryResultForm(forms.Form):
    company_id = forms.UUIDField()
    event_id = forms.UUIDField()
    preprocess_version = forms.IntegerField(min_value=1, max_value=2147483647)
    body_version = forms.IntegerField(min_value=1, max_value=2147483647)
    category_id = forms.UUIDField(required=False)
