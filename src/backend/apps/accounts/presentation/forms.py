import re

from django import forms

from config.http import DeskError

from ..services import password_matches
from ..roles import ROLE_NAMES

DOMAIN_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
EMAIL_PATTERN = re.compile(rf"[a-z0-9]{{5,15}}@{DOMAIN_LABEL}(?:\.{DOMAIN_LABEL})+", re.ASCII | re.IGNORECASE)


def credentials(data):
    email, password = data.get("email"), data.get("password")
    if not isinstance(email, str) or not isinstance(password, str) or len(email) > 254 or len(password) > 1024:
        raise DeskError(422, "INVALID_REQUEST", "이메일과 비밀번호를 문자열로 입력해 주세요.")
    if not EMAIL_PATTERN.fullmatch(email):
        raise DeskError(422, "INVALID_EMAIL", "회사 이메일 형식을 확인해 주세요." if email else "회사 이메일을 입력해 주세요.")
    if not password:
        raise DeskError(422, "PASSWORD_REQUIRED", "비밀번호를 입력해 주세요.")
    return email.lower(), password


class WorkPermissionsForm(forms.Form):
    permissions = forms.MultipleChoiceField(
        label="업무 권한", required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "desk-switch", "role": "switch"}),
    )

    def __init__(self, *args, permissions, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["permissions"].choices = permissions


class DepartmentForm(forms.Form):
    name = forms.CharField(label="부서명", max_length=100)


class StaffProfileForm(forms.Form):
    name = forms.CharField(label="이름", max_length=100)
    email = forms.EmailField(label="회사 이메일", max_length=254)
    team_id = forms.ChoiceField(label="소속 부서", required=False)

    def __init__(self, *args, domain, teams, **kwargs):
        super().__init__(*args, **kwargs)
        self.domain = domain.lower()
        self.fields["team_id"].choices = [("", "소속 부서 없음"), *teams]

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if not EMAIL_PATTERN.fullmatch(email) or email.split("@", 1)[1] != self.domain:
            raise forms.ValidationError("로그인에 사용할 수 있는 소속 회사 이메일을 입력해 주세요.")
        return email


class StaffRoleForm(StaffProfileForm):
    role = forms.ChoiceField(label="역할", help_text="이 사원에게 적용할 역할을 선택합니다.")

    def __init__(self, *args, roles, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].choices = [(role, ROLE_NAMES[role]) for role in roles]
        self.fields["role"].initial = roles[0]


class StaffCreationForm(StaffRoleForm):
    password = forms.CharField(label="초기 비밀번호", min_length=8, max_length=1024, strip=False,
                               widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))


class CurrentPasswordForm(forms.Form):
    current_password = forms.CharField(
        label="현재 비밀번호", max_length=1024, strip=False,
        widget=forms.PasswordInput(attrs={
            "autocomplete": "current-password", "placeholder": "현재 비밀번호를 입력해 주세요.",
        }),
    )

    def confirms(self, password_hash):
        if not self.is_valid():
            return False
        if password_matches(password_hash, self.cleaned_data["current_password"]):
            return True
        self.add_error("current_password", "현재 비밀번호를 확인해 주세요.")
        return False


class PasswordChangeForm(CurrentPasswordForm):
    new_password = forms.CharField(
        label="새 비밀번호", min_length=8, max_length=1024, strip=False,
        widget=forms.PasswordInput(attrs={
            "autocomplete": "new-password", "placeholder": "새 비밀번호를 입력해 주세요.",
        }),
    )
    confirm_password = forms.CharField(
        label="새 비밀번호 확인", max_length=1024, strip=False,
        widget=forms.PasswordInput(attrs={
            "autocomplete": "new-password", "placeholder": "새 비밀번호를 다시 입력해 주세요.",
        }),
    )

    def clean(self):
        data = super().clean()
        new = data.get("new_password")
        if new and new == data.get("current_password"):
            self.add_error("new_password", "현재 비밀번호와 다른 비밀번호를 입력해 주세요.")
        if new and data.get("confirm_password") and new != data["confirm_password"]:
            self.add_error("confirm_password", "새 비밀번호가 일치하지 않습니다.")
        return data
