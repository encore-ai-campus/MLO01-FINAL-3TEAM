import os
from http.client import HTTPConnection
from pathlib import Path
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django
django.setup()
from django.conf import settings
from django.db import connection
host = next(h for h in settings.ALLOWED_HOSTS if h and h != "*" and not h.startswith("."))
client = HTTPConnection("127.0.0.1", 8000, timeout=6)
client.request("GET", "/login/", headers={"Host": host})
if client.getresponse().status != 200:
    raise SystemExit("Login unavailable")
with connection.cursor() as cur:
    cur.execute("SELECT 1 FROM public.ticket LIMIT 1")
if settings.VOC_SPLIT_WEB_WORKERS:
    if not Path(settings.EMBEDDING_TOKENIZER_FILE).is_file():
        raise SystemExit("Tokenizer missing")
    print("Login, ticket query and tokenizer path OK")
else:
    root = Path(os.environ["VOC_POLICY_PDF_RUNTIME"])
    if not os.access(root / "env/bin/python", os.X_OK) or not any((root / "models").iterdir()):
        raise SystemExit("PDF runtime missing")
    print("Login, ticket query and PDF paths OK")
