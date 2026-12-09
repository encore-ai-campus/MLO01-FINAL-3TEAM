"""Read completed body features in bounded batches during dataset preparation."""

import json
import os
from urllib.request import Request, urlopen


BATCH_SIZE = 250


def read_rows(rows):
    url = os.environ["FEATURE_STORE_URL"].rstrip("/")
    token = os.environ["FEATURE_STORE_TOKEN"]
    release = os.getenv("FEATURE_STORE_RELEASE_ID", "body-v1")
    candidates = [row for row in rows if row["silver_event_id"] and row["body_version"] is not None]
    matched = {}
    for start in range(0, len(candidates), BATCH_SIZE):
        group = candidates[start:start + BATCH_SIZE]
        keyed = [row for row in group if row.get("offline_feature_key")]
        historical = [row for row in group if not row.get("offline_feature_key")]
        payload = {
            "feature_keys": [row["offline_feature_key"] for row in keyed],
            "items": [{"event_id": row["silver_event_id"], "body_version": row["body_version"],
                       "release_id": release, "as_of_at": row["received_at"].isoformat()} for row in historical],
        }
        request = Request(url + "/offline-features/query", data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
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
            body = value["features"]["body"]
            if not isinstance(body, str) or not body.strip():
                raise ValueError("Offline Store returned an empty feature")
            matched[row["feature_uuid"]] = value
    return matched
