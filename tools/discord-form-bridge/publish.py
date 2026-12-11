"""Forward the local Discord form outbox to the team's signed intake endpoint."""
import json
import os
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cryptography.hazmat.primitives.serialization import load_pem_private_key

from collector.discord_forms import form_categories
from collector.events import DISCORD_FORM_THREAD_DELETE, ROOT
from collector.spool import CaptureStore


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def submission(event, labels):
    context = event["context"]
    raw = event["raw"]
    thread = {
        "guild": event["connection_id"], "parent": context["form_parent"],
        "thread": context["channel_id"], "root": context["form_root"],
    }
    if event["origin"] == DISCORD_FORM_THREAD_DELETE:
        return {**thread, "event": "thread_delete", "actor": raw["user_id"]}
    message = raw["d"] if raw.get("t") == "MESSAGE_CREATE" else raw
    return {
        **thread,
        "message": event["source_message_id"], "sender": context["form_requester"],
        "name": (context.get("form_requester_name") or (message.get("member") or {}).get("nick")
                 or message["author"].get("global_name") or message["author"]["username"]),
        "category": labels[context["form_category_id"]], "title": context.get("form_title", ""),
        "content": message["content"], "occurred_at": message["timestamp"],
    }


def forward(store, opener, url, signing_key, labels):
    event = store.pending()
    if event is None:
        return False
    data = json.dumps(submission(event, labels), ensure_ascii=False, separators=(",", ":")).encode()
    stamp = str(int(time.time()))
    signature = signing_key.sign(b"voc-discord-form-v1\n" + stamp.encode("ascii") + b"\n" + data).hex()
    request = Request(url, data=data, headers={
        "Content-Type": "application/json", "X-Voc-Form-Time": stamp, "X-Voc-Form-Signature": signature,
    })
    with opener.open(request, timeout=8) as response:
        if response.status != 202:
            raise RuntimeError(f"Unexpected Discord intake status: {response.status}")
        json.loads(response.read(4096))["event_id"]
    store.published(event["event_id"])
    print(f"Discord form accepted: {event['source_message_id']}", flush=True)
    return True


def run_bridge():
    url = os.environ["DISCORD_FORM_BRIDGE_URL"]
    target = urlsplit(url)
    if (target.path != "/api/intake/discord-form" or target.query or target.fragment or target.username
            or (target.scheme != "https" and not (target.scheme == "http" and target.hostname == "192.168.0.16"))):
        raise RuntimeError("Use the team's HTTPS intake endpoint or demo LAN address")
    key = load_pem_private_key(Path(os.environ["DISCORD_FORM_BRIDGE_KEY"]).read_bytes(), password=None)
    labels = {value: label for label, value in form_categories(os.environ["DISCORD_FORM_CATEGORIES"])}
    store = CaptureStore(ROOT)
    opener = build_opener(NoRedirect)
    while True:
        try:
            if not forward(store, opener, url, key, labels):
                time.sleep(.5)
        except HTTPError as exc:
            try:
                print(f"Discord intake rejected request: HTTP {exc.code}", flush=True)
            finally:
                exc.close()
            time.sleep(15)
        except (URLError, TimeoutError):
            print("Discord intake connection unavailable; queued submission retained", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    run_bridge()
