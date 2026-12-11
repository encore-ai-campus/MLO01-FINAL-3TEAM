"""Bounded, body-free API telemetry for the private monitoring path."""
from time import perf_counter

from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest

REGISTRY = CollectorRegistry()
OPERATIONS = {
    ("GET", "/livez"): "health",
    ("POST", "/feature-requests"): "create",
    ("GET", "/features/{feature_key}"): "online_read",
    ("POST", "/features/{feature_key}/offline-copy"): "offline_copy",
    ("GET", "/offline-features"): "offline_read",
}
REQUESTS = Counter("voc_feature_store_http_requests_total", "Completed API requests", ("operation", "status"),
                   registry=REGISTRY)
LATENCY = Histogram("voc_feature_store_http_request_duration_seconds", "API request duration",
                    ("operation",), buckets=(.005,.01,.025,.05,.1,.25,.5,1,2,5,10), registry=REGISTRY)


def observe(operation, status, seconds):
    REQUESTS.labels(operation, str(status)).inc()
    LATENCY.labels(operation).observe(seconds)


async def observe_request(request, call_next):
    started = perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        route = getattr(request.scope.get("route"), "path", None)
        operation = OPERATIONS.get((request.method, route))
        if operation:
            observe(operation, status, perf_counter() - started)


def metrics_response():
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
