from django import template
from django.conf import settings
from django.urls import reverse


register = template.Library()


@register.simple_tag
def operator_login_url():
    return reverse("platform_operators:login") if settings.OPERATOR_CONSOLE_ENABLED else ""
