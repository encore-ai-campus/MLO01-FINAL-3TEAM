from django.db import models
from django.db.models.functions import Lower


class OperatorAccount(models.Model):
    id = models.BigAutoField(primary_key=True)
    email = models.EmailField()
    password_hash = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "platform_operator_account"
        constraints = [models.UniqueConstraint(Lower("email"), name="operator_account_email_ci_unique")]


class OperatorSession(models.Model):
    token_hash = models.CharField(max_length=64, primary_key=True)
    operator = models.ForeignKey(OperatorAccount, on_delete=models.CASCADE)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "platform_operator_session"
