import re

from django import forms

from config.http import DeskError

from ..services import WORK_PERMISSIONS, password_matches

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
        label="업무 권한", choices=WORK_PERMISSIONS, required=False, widget=forms.CheckboxSelectMultiple,
    )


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
