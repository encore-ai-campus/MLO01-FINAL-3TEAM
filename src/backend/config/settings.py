import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from .database import database_config
from .service_settings import aws_gpu_settings, secret
from .embedding_settings import (
    EMBEDDING_DOCUMENT_URL,
    EMBEDDING_TICKET_QUERY_URL,
    EMBEDDING_TICKET_QUERY_FORMAT,
    EMBEDDING_POLICY_QUERY_URL,
    EMBEDDING_REVISION,
    EMBEDDING_QUERY_REVISION,
    EMBEDDING_INDEX_URL,
    EMBEDDING_TOKENIZER_FILE,
    EMBEDDING_QUERY_TOKENIZER_FILE,
    EMBEDDING_API_TOKEN,
)

BASE_DIR = Path(__file__).resolve().parent.parent


SECRET_KEY = secret("DJANGO_SECRET_KEY", "django_secret_key")
if not SECRET_KEY:
    raise ImproperlyConfigured("Set DJANGO_SECRET_KEY or mount /run/secrets/django_secret_key")
DEBUG = False
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"model_console": {"class": "logging.StreamHandler"}},
    "loggers": {
        name: {"handlers": ["model_console"], "level": "INFO", "propagate": False}
        for name in ("config.timing", "apps.tickets.softening", "apps.skills.ollama", "apps.skills.runpod")
    },
}
VOC_TICKET_EMBEDDING_URL = os.getenv("VOC_TICKET_EMBEDDING_URL", "http://ticket-embeddings:8080")
VOC_POC_RANDOM_ASSIGNMENT = os.getenv("VOC_POC_RANDOM_ASSIGNMENT") == "1"
VOC_ASSIGNMENT_WORKER_TOKEN = secret("VOC_ASSIGNMENT_WORKER_TOKEN", "voc_assignment_worker_token")
MLFLOW_TRACKING_URI = os.getenv("MLFLOW_TRACKING_URI", "")
MLFLOW_TRACKING_TOKEN = secret("MLFLOW_TRACKING_TOKEN", "mlflow_tracking_token")
ARGO_WORKFLOWS_URL = os.getenv("ARGO_WORKFLOWS_URL", "")
ARGO_WORKFLOWS_TOKEN = os.getenv("ARGO_WORKFLOWS_TOKEN", "")
ARGO_WORKFLOWS_TOKEN_FILE = os.getenv("ARGO_WORKFLOWS_TOKEN_FILE", "/run/secrets/argo_workflows_token")
ARGO_WORKFLOWS_NAMESPACE = os.getenv("ARGO_WORKFLOWS_NAMESPACE", "argo")
ARGO_WORKFLOWS_UI_URL = os.getenv("ARGO_WORKFLOWS_UI_URL", "")
CANARY_KUBE_API_URL = os.getenv("CANARY_KUBE_API_URL", "")
CANARY_KUBE_TOKEN = secret("CANARY_KUBE_TOKEN", "canary_kube_token")
CANARY_KUBE_CA_FILE = os.getenv("CANARY_KUBE_CA_FILE", "")
ARGO_CD_APPLICATION = os.getenv("ARGO_CD_APPLICATION", "")
ARGO_CD_APPLICATION_NAMESPACE = os.getenv("ARGO_CD_APPLICATION_NAMESPACE") or "argocd"
MLFLOW_UI_URL = os.getenv("MLFLOW_UI_URL", "")
MINIO_CONSOLE_URL = os.getenv("MINIO_CONSOLE_URL", "")
VOC_GRAFANA_URL = os.getenv("VOC_GRAFANA_URL", "")
VOC_OLLAMA_URL = os.getenv("VOC_OLLAMA_URL", "http://127.0.0.1:11434")
VOC_LLM_PROVIDER = os.getenv("VOC_LLM_PROVIDER", "runpod").strip().lower()
if VOC_LLM_PROVIDER not in {"runpod", "aws_gpu"}:
    raise ImproperlyConfigured("Check VOC_LLM_PROVIDER (runpod or aws_gpu).")
_gpu = aws_gpu_settings(VOC_LLM_PROVIDER)
VOC_AWS_GPU_HOST = _gpu["VOC_AWS_GPU_HOST"]
VOC_AWS_GPU_MODEL = _gpu["VOC_AWS_GPU_MODEL"]
VOC_AWS_GPU_CA_FILE = _gpu["VOC_AWS_GPU_CA_FILE"]
VOC_AWS_GPU_API_KEY = _gpu["VOC_AWS_GPU_API_KEY"]
del _gpu
VOC_RUNPOD_ENDPOINT_ID = os.getenv("VOC_RUNPOD_ENDPOINT_ID", "").strip()
VOC_RUNPOD_API_KEY = secret("RUNPOD_API_KEY", "runpod_api_key")
VOC_RUNPOD_READ_API_KEY = secret("RUNPOD_READ_API_KEY", "runpod_read_api_key")
VOC_RUNPOD_MODEL = os.getenv("VOC_RUNPOD_MODEL", "google/gemma-4-e4b-it")
VOC_RUNPOD_TRANSPORT = os.getenv("VOC_RUNPOD_TRANSPORT", "queue").strip().lower()
VOC_SOFTENING_CANARY_URL = os.getenv("VOC_SOFTENING_CANARY_URL", "").strip()
VOC_SOFTENING_CANARY_MODEL = os.getenv("VOC_SOFTENING_CANARY_MODEL", "").strip()
VOC_SOFTENING_CANARY_API_KEY = secret("VOC_SOFTENING_CANARY_API_KEY", "softening_canary_api_key")
EMBEDDING_DOCUMENT_BATCH = int(os.getenv("VOC_EMBEDDING_DOCUMENT_BATCH", "1"))
if not 1 <= EMBEDDING_DOCUMENT_BATCH <= 4 or EMBEDDING_TICKET_QUERY_FORMAT not in ("common", "legacy"):
    raise ImproperlyConfigured("Check VOC_EMBEDDING_DOCUMENT_BATCH (1..4) and TICKET_QUERY_FORMAT (common/legacy).")
VOC_TRAINING_MODEL_NAME = os.getenv("VOC_TRAINING_MODEL_NAME", "voc-bert")
ALLOWED_HOSTS = os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]").split(",")
ROOT_URLCONF = "config.urls"
# legacy disables routing. Shadow records decisions without changing generation.
VOC_POLICY_FREIGHT_SYNONYMS = os.getenv("VOC_POLICY_FREIGHT_SYNONYMS", "0").strip() == "1"
VOC_POLICY_CONTEXT_RULES = os.getenv("VOC_POLICY_CONTEXT_RULES", "0").strip() == "1"
VOC_POLICY_RULE_PRIORITY = os.getenv("VOC_POLICY_RULE_PRIORITY", "0").strip() == "1"
VOC_POLICY_COMPACT_EVIDENCE = os.getenv("VOC_POLICY_COMPACT_EVIDENCE", "0").strip() == "1"
VOC_POLICY_PLAN_GUARD = os.getenv("VOC_POLICY_PLAN_GUARD", "0").strip() == "1"
VOC_POLICY_SCOPE_COVERAGE = os.getenv("VOC_POLICY_SCOPE_COVERAGE", "0").strip() == "1"
VOC_POLICY_PARALLEL_SEARCH = os.getenv("VOC_POLICY_PARALLEL_SEARCH", "0").strip() == "1"
VOC_POLICY_COMPLETENESS = os.getenv("VOC_POLICY_COMPLETENESS", "0").strip() == "1"
VOC_POLICY_GROUNDING = os.getenv("VOC_POLICY_GROUNDING", "0").strip() == "1"
VOC_COUNSELOR_NEXT_QUESTION = os.getenv("VOC_COUNSELOR_NEXT_QUESTION", "0").strip() == "1"
VOC_POLICY_ROUTING = os.getenv("VOC_POLICY_ROUTING", "shadow").strip().lower()
VOC_POLICY_UPLOAD_BUCKET = os.getenv("VOC_POLICY_UPLOAD_BUCKET", "").strip()
VOC_POLICY_UPLOAD_REGION = os.getenv("VOC_POLICY_UPLOAD_REGION", "ap-northeast-2")
VOC_SPLIT_WEB_WORKERS = os.getenv("VOC_SPLIT_WEB_WORKERS") == "1"
ASGI_APPLICATION = "config.asgi.application"
DATABASES = {"default": database_config(os.getenv("DATABASE_URL", "dbname=voc"))}
if os.getenv("VOC_WEB_DB_RECYCLE") == "1":
    DATABASES["default"]["ENGINE"] = "config.recycled_postgres"
if not DATABASES["default"]["PASSWORD"]:
    DATABASES["default"]["PASSWORD"] = secret("PGPASSWORD", "postgres_password")

OPERATOR_CONSOLE_ENABLED = os.getenv("TICATS_OPERATOR_CONSOLE_ENABLED") == "1"
operator_dsn = os.getenv("TICATS_OPERATOR_DATABASE_URL")
if OPERATOR_CONSOLE_ENABLED and not operator_dsn:
    raise ImproperlyConfigured("Set TICATS_OPERATOR_DATABASE_URL to enable the operator console")
if operator_dsn:
    DATABASES["operators"] = database_config(operator_dsn)
DATABASE_ROUTERS = ["apps.platform_operators.router.OperatorDatabaseRouter"]

INSTALLED_APPS = ["django.contrib.staticfiles", "apps.accounts", "apps.tickets", "apps.workspace",
                  "apps.collaboration", "apps.analytics", "apps.preferences", "apps.followup", "apps.assignment",
                  "apps.chat", "apps.semantic", "apps.platform_operators"]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "config.http.DeskMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": ["django.template.context_processors.request"]},
}]
CSRF_FAILURE_VIEW = "config.http.csrf_failure"
SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "").lower() == "true"
CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
USE_TZ = True
TIME_ZONE = "Asia/Seoul"
LANGUAGE_CODE = "ko"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "config.assets.LoginStorage"},
}
# Enable hashed URLs only after every web replica can serve the same manifest.
VIP_HASHED_LOGIN_ASSETS = os.getenv("VIP_HASHED_LOGIN_ASSETS") == "1"
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
