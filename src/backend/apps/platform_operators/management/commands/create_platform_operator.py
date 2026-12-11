import getpass
import sys

from django import forms
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, connections

from ...models import OperatorAccount
from ...services import password_hasher


class Command(BaseCommand):
    help = "Create a TiCats platform operator in the dedicated operator database."

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument("--password-stdin", action="store_true")

    def handle(self, *args, **options):
        if "operators" not in connections.databases:
            raise CommandError("TICATS_OPERATOR_DATABASE_URL을 설정해 주세요.")
        field = forms.EmailField(max_length=254)
        try:
            email = field.clean(options["email"]).lower()
        except forms.ValidationError as error:
            raise CommandError("올바른 업무용 이메일을 입력해 주세요.") from error

        if options["password_stdin"]:
            password = sys.stdin.readline().rstrip("\r\n")
        else:
            password = getpass.getpass("운영자 비밀번호: ")
            if password != getpass.getpass("비밀번호 확인: "):
                raise CommandError("비밀번호가 일치하지 않습니다.")
        if not 12 <= len(password) <= 256:
            raise CommandError("비밀번호는 12자 이상 256자 이하로 입력해 주세요.")

        try:
            OperatorAccount.objects.create(email=email, password_hash=password_hasher.hash(password))
        except IntegrityError as error:
            raise CommandError("이미 등록된 운영자 이메일입니다.") from error
        self.stdout.write(self.style.SUCCESS(f"운영자 계정을 생성했습니다. {email}"))
