"""Read completed body features in bounded batches during dataset preparation."""

from datetime import datetime
import json
import os
from urllib.parse import urlencode
from urllib.request import Request, urlopen


BATCH_SIZE = 25


def strict_body_v1():
    return os.getenv("FEATURE_STORE_STRICT_BODY_V1") == "1"


def read_rows(rows, *, strict=False):
    release = os.getenv("FEATURE_STORE_RELEASE_ID", "body-v1")
    if strict and (release != "body-v1" or not os.getenv("FEATURE_STORE_URL") or not os.getenv("FEATURE_STORE_TOKEN")):
        raise ValueError("Strict body-v1 requires the body-v1 release, Feature Store URL, and API token")
    url = os.environ["FEATURE_STORE_URL"].rstrip("/")
    token = os.environ["FEATURE_STORE_TOKEN"]
    candidates = [row for row in rows if row["silver_event_id"] and row["body_version"] is not None]
    if strict and (len(candidates) != len(rows) or any(not row.get("offline_feature_key") for row in candidates)):
        raise ValueError("Strict body-v1 requires a recorded feature key, event ID, and body version for each row")
    matched = {}
    for start in range(0, len(candidates), BATCH_SIZE):
        group = candidates[start:start + BATCH_SIZE]
        keyed = [row for row in group if row.get("offline_feature_key")]
        historical = [row for row in group if not row.get("offline_feature_key")]
        params = [("feature_key", row["offline_feature_key"]) for row in keyed]
        if historical:
            params.append(("release_id", release))
            for row in historical:
                params.extend((("event_id", row["silver_event_id"]), ("body_version", row["body_version"]),
                               ("as_of_at", row["received_at"].isoformat())))
        request = Request(url + "/offline-features?" + urlencode(params),
                          headers={"Authorization": f"Bearer {token}"})
        with urlopen(request, timeout=5) as response:
            results = json.load(response)["items"]
        if len(results) != len(group):
            raise ValueError("Offline Store did not return one result per input")
        for row, value in zip(keyed + historical, results, strict=True):
            if value is None and not row.get("offline_feature_key"):
                continue
            if not isinstance(value, dict) or value.get("event_id") != row["silver_event_id"] or (
                value.get("body_version") != row["body_version"] or value.get("release_id") != release
                or (row.get("offline_feature_key") and value.get("feature_key") != row["offline_feature_key"])
            ):
                raise ValueError("Offline Store did not return the recorded feature")
            if strict:
                saved_at = value.get("as_of_at")
                if not isinstance(saved_at, str) or datetime.fromisoformat(saved_at) != row["received_at"]:
                    raise ValueError("Offline Store feature time differs from the recorded reception time")
            body = value["features"]["body"]
            if not isinstance(body, str) or not body.strip():
                raise ValueError("Offline Store returned an empty feature")
            matched[row["feature_uuid"]] = value
    return matched
