import asyncio
from concurrent.futures import Future
from threading import Lock
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from importlib import import_module
import logging
import os
from time import perf_counter
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from gpu_route import InferenceTrace
from feature_input import FeatureUnavailable, read_body
from resource_metrics import ContainerResources

LOGGER = logging.getLogger(__name__)
KINDS = {"sentiment", "category"}
SENTIMENT_LABELS = {"긍정", "중립", "부정", "매우 부정"}


class CustomerFeatures(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    unresolved_count: int | None = Field(ge=0)
    avg_first_reply_7d_seconds: float | None = Field(ge=0, allow_inf_nan=False)


class PredictRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    request_id: str
    analysis_kind: Literal["sentiment", "category"]
    domain_id: str
    model_text: str | None = None
    handoff_input: bool = False
    feature_key: str | None = None
    feature_release: str | None = None
    title: str | None = None
    customer_features: CustomerFeatures | None = None

    @field_validator("request_id", "domain_id")
    @classmethod
    def validate_uuid(cls, value: str) -> str:
        UUID(value)
        return value

    @field_validator("model_text")
    @classmethod
    def validate_text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("model_text must contain a non-whitespace character")
        return value

    @model_validator(mode="after")
    def validate_feature_input(self):
        if self.feature_key is None:
            if self.model_text is None or self.feature_release is not None:
                raise ValueError("Prediction requires a model input")
            return self
        if (UUID(self.feature_key) != UUID(self.request_id) or not self.feature_release or self.model_text is not None
                or self.analysis_kind != "sentiment" or self.customer_features is not None):
            raise ValueError("Invalid keyed sentiment feature")
        return self


class PredictResponse(BaseModel):
    request_id: str
    analysis_kind: Literal["sentiment", "category"]
    model_version: str
    label: str | None
    score: float | None = None


def _load_predictor():
    value = os.environ.get("MODEL_BACKEND", "voc_models.tickets:load")
    module_name, separator, attribute = value.partition(":")
    if not separator or not module_name or not attribute:
        raise ValueError("MODEL_BACKEND must have the form module:loader")
    predict = getattr(import_module(module_name), attribute)()
    if not callable(predict):
        raise TypeError("The backend loader must return a predictor")
    return predict


def _validated_prediction(kind, result):
    if not isinstance(result, Mapping) or "label" not in result:
        raise TypeError("The predictor must return a mapping containing label")
    label = result["label"]
    if kind == "sentiment":
        if not isinstance(label, str) or label not in SENTIMENT_LABELS:
            raise ValueError("Invalid sentiment label")
    elif label is not None and (not isinstance(label, str) or not label.strip()):
        raise ValueError("Invalid category label")

    prediction = {"label": label}
    score = result.get("score")
    if score is not None:
        if type(score) not in (int, float) or not 0 <= score <= 1:
            raise ValueError("Prediction score must be a finite number from 0 to 1")
        prediction["score"] = score
    return prediction


class HandoffCalls:
    """Share a running call on this replica. Do not cache completed ticket data."""

    def __init__(self):
        self.lock = Lock()
        self.pending = {}

    def run(self, key, compute):
        with self.lock:
            future = self.pending.get(key)
            owner = future is None
            if owner:
                self.pending[key] = future = Future()
        if not owner:
            return future.result()
        try:
            result = compute()
            future.set_result(result)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self.lock:
                del self.pending[key]


def create_app() -> FastAPI:
    calls = HandoffCalls()
    registry = CollectorRegistry()
    if revision := os.getenv("MODEL_REPLICA_SET"):
        registry.register(ContainerResources(revision))
    category_route = Histogram(
        "voc_category_route_seconds", "Gemma warmup or routing latency before CPU fallback",
        ("operation", "reason"), registry=registry,
    )
    ready = Gauge("voc_model_ready", "Whether model loading completed", registry=registry)
    load_duration = Gauge("voc_model_load_seconds", "Last model load duration", registry=registry)
    count = Counter(
        "voc_model_predictions_total", "Prediction outcomes", ("analysis_kind", "outcome"), registry=registry
    )
    latency = Histogram(
        "voc_model_prediction_seconds", "Predictor execution duration in seconds",
        ("analysis_kind",), registry=registry,
    )
    analysis_latency = Histogram(
        "voc_model_canary_prediction_seconds", "First sentiment prediction duration in seconds",
        ("model_version", "replica_set"), registry=registry,
    )
    analysis_count = Counter(
        "voc_model_canary_predictions_total", "First sentiment prediction outcomes",
        ("model_version", "replica_set", "outcome"), registry=registry,
    )

    async def initialize(app):
        started = perf_counter()
        try:
            version = os.environ.get("MODEL_VERSION", "")
            if not version.strip():
                raise ValueError("MODEL_VERSION must be set")
            app.state.model_version = version
            app.state.replica_set = os.getenv("MODEL_REPLICA_SET", "")
            if app.state.replica_set:
                analysis_latency.labels(version, app.state.replica_set)
                for outcome in ("success", "error"):
                    analysis_count.labels(version, app.state.replica_set, outcome)
            kinds = {part.strip() for part in os.environ.get("MODEL_ANALYSIS_KINDS", "sentiment,category").split(",")}
            if not kinds or not kinds <= KINDS:
                raise ValueError("MODEL_ANALYSIS_KINDS must contain sentiment and/or category")
            predict = await asyncio.to_thread(_load_predictor)
        except Exception:
            LOGGER.exception("Unable to load the VoC model")
        else:
            if "category" in kinds and getattr(predict, "supports_warmup", False) is True:
                predict.start(category_route)
            app.state.kinds = kinds
            app.state.predict = predict
            ready.set(1)
        finally:
            load_duration.set(perf_counter() - started)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.predict = None
        ready.set(0)
        task = asyncio.create_task(initialize(app))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            if getattr(app.state.predict, "supports_warmup", False) is True:
                app.state.predict.close()
            app.state.predict = None
            ready.set(0)

    app = FastAPI(title="VoC Model API", lifespan=lifespan)
    app.state.predict = None
    app.state.replica_set = ""

    @app.middleware("http")
    async def model_identity(request, call_next):
        response = await call_next(request)
        if request.url.path == "/v1/predict" and app.state.replica_set:
            response.headers["X-Voc-Model-Version"] = app.state.model_version
            response.headers["X-Voc-Replica-Set"] = app.state.replica_set
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _exception: RequestValidationError):
        return JSONResponse({"detail": "Invalid prediction request"}, status_code=422)

    @app.get("/livez")
    def live():
        return {"status": "alive"}

    @app.get("/readyz")
    def is_ready(request: Request):
        if request.app.state.predict is None:
            return JSONResponse({"status": "not_ready"}, status_code=503)
        return {"status": "ready"}

    @app.get("/metrics")
    def metrics():
        return Response(generate_latest(registry), headers={"Content-Type": CONTENT_TYPE_LATEST})

    @app.post("/v1/predict", response_model=PredictResponse, response_model_exclude_unset=True)
    def predict(payload: PredictRequest, request: Request):
        if payload.handoff_input:
            # Include the complete validated payload (kind, domain, revision input,
            # features and request id), not just the shared event trace id.
            return calls.run(payload.model_dump_json(), lambda: infer(payload, request))
        return infer(payload, request)

    def infer(payload: PredictRequest, request: Request):
        state = request.app.state
        kind = payload.analysis_kind
        analysis = (kind == "sentiment" and state.replica_set
                    and request.headers.get("X-Voc-Analysis") == "first-sentiment")
        if state.predict is None:
            count.labels(kind, "not_ready").inc()
            raise HTTPException(status_code=503, detail="Model not ready")
        if kind not in state.kinds:
            count.labels(kind, "unsupported").inc()
            raise HTTPException(status_code=422, detail="Analysis kind is disabled")
        model_text = payload.model_text
        if payload.feature_key is not None:
            if payload.feature_release != os.getenv("FEATURE_STORE_RELEASE_ID", "body-v1"):
                raise HTTPException(status_code=422, detail="Feature release is incompatible")
            try:
                model_text = read_body(payload.feature_key, payload.feature_release)
            except FeatureUnavailable:
                count.labels(kind, "error").inc()
                raise HTTPException(status_code=503, detail="Feature is unavailable") from None
        trace = InferenceTrace(request.headers.get("X-VIP-Trace-ID"))
        options = {}
        if getattr(state.predict, "requires_customer_features", False):
            if payload.customer_features is None:
                count.labels(kind, "unsupported").inc()
                raise HTTPException(status_code=422, detail="Customer features are required")
            options = {"title": payload.title, "customer_features": payload.customer_features.model_dump()}
        if payload.handoff_input:
            options["handoff_input"] = True
        try:
            started = perf_counter()
            try:
                result = None
                if kind == "sentiment" and not options and os.getenv("VIP_GPU_ENABLED") == "1":
                    from gpu_route import attempt
                    metadata = {"trace_ids": trace.ids} if trace.ids else {}
                    result = attempt(kind, state.model_version, [model_text], **metadata)
                    if result is not None:
                        trace.backend = "aws_gpu"
                if result is None:
                    if kind == "category" and trace.ids:
                        if getattr(state.predict, "supports_trace", False) is True:
                            options["trace"] = trace
                        elif os.getenv("VIP_CATEGORY_ENABLED") == "1":
                            # An older mounted Gemma route cannot confirm the backend.
                            trace = InferenceTrace(None)
                    result = state.predict(kind, payload.domain_id, model_text, **options)
            finally:
                elapsed = perf_counter() - started
                latency.labels(kind).observe(elapsed)
                if analysis:
                    analysis_latency.labels(state.model_version, state.replica_set).observe(elapsed)
            prediction = _validated_prediction(kind, result)
        except Exception:
            count.labels(kind, "error").inc()
            if analysis:
                analysis_count.labels(state.model_version, state.replica_set, "error").inc()
            # The backend exception may contain customer data.
            LOGGER.error("VoC prediction failed for analysis kind %s", kind)
            raise HTTPException(status_code=500, detail="Prediction failed") from None
        trace.success(logging.getLogger("uvicorn.error"), kind)
        count.labels(kind, "held" if prediction["label"] is None else "success").inc()
        if analysis:
            analysis_count.labels(state.model_version, state.replica_set, "success").inc()
        return {
            "request_id": payload.request_id,
            "analysis_kind": kind,
            "model_version": state.model_version,
            **prediction,
        }

    return app


app = create_app()
