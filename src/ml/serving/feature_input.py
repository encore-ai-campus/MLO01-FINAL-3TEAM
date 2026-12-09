"""Read an immutable body feature from the internal Feature Store API."""

import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID


class FeatureUnavailable(Exception):
    pass


def read_body(feature_key, release_id):
    base = os.getenv("FEATURE_STORE_URL")
    token = os.getenv("FEATURE_STORE_TOKEN")
    if not base or not token:
        raise FeatureUnavailable("Feature Store is not configured")
    feature_key = str(UUID(feature_key))
    request = Request(f"{base.rstrip('/')}/features/{feature_key}",
                      headers={"Authorization": f"Bearer {token}"})
    for _ in range(4):
        try:
            with urlopen(request, timeout=1) as response:
                value = json.load(response)
        except HTTPError as error:
            error.close()
            if error.code not in {404, 503}:
                break
        except (OSError, URLError):
            continue
        except ValueError:
            break
        else:
            if not isinstance(value, dict) or value.get("feature_key") != feature_key or value.get("release_id") != release_id:
                break
            features = value.get("features")
            body = features.get("body") if isinstance(features, dict) else None
            if isinstance(body, str) and body.strip():
                return body
            break
    raise FeatureUnavailable("Requested feature is unavailable")
