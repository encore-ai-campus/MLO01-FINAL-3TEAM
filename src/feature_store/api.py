"""HTTP API for one active feature release."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from hmac import compare_digest
import os
from typing import Annotated
from uuid import UUID

from cassandra import DriverException
from cassandra.cluster import NoHostAvailable
from cassandra.connection import ConnectionException
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
import psycopg
from pydantic import AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from metrics import observe_request, metrics_response
from store import FEATURE_FIELDS, OnlineStore, database, feature, release_id, scylla_session


OFFLINE_BATCH_SIZE = 25
BodyVersion = Annotated[int, Field(gt=0, le=2_147_483_647)]


def storage_text(value: str) -> str:
    if not value.strip() or "\x00" in value:
        raise ValueError("Text must be nonblank and contain no NUL character")
    return value


def iso_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise ValueError("Use an ISO 8601 datetime with a timezone")
    return datetime.fromisoformat(value)


def utc_datetime(value: datetime) -> datetime:
    try:
        return value.astimezone(timezone.utc)
    except OverflowError as error:
        raise ValueError("Datetime is out of range in UTC") from error


ReleaseId = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(storage_text)]
FeatureTime = Annotated[AwareDatetime, BeforeValidator(iso_datetime), AfterValidator(utc_datetime)]


class Creation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    event_id: UUID
    body_version: Annotated[BodyVersion, Field(strict=True)]
    release_id: ReleaseId
    as_of_at: FeatureTime
    model_text: Annotated[str, Field(min_length=1), AfterValidator(storage_text)]


def build_feature_values(payload: Creation):
    # The body-v1 calculation keeps the text supplied by the operating service.
    return payload.model_dump(exclude={"request_id"})


class OfflineQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feature_key: list[UUID] = Field(default_factory=list, max_length=OFFLINE_BATCH_SIZE)
    event_id: list[UUID] = Field(default_factory=list, max_length=OFFLINE_BATCH_SIZE)
    body_version: list[BodyVersion] = Field(default_factory=list, max_length=OFFLINE_BATCH_SIZE)
    as_of_at: list[FeatureTime] = Field(default_factory=list, max_length=OFFLINE_BATCH_SIZE)
    release_id: list[ReleaseId] = Field(default_factory=list, max_length=1)

    @model_validator(mode="after")
    def valid_batch(self):
        events = self.event_id
        if not 1 <= len(self.feature_key) + len(events) <= OFFLINE_BATCH_SIZE:
            raise ValueError(f"Supply between 1 and {OFFLINE_BATCH_SIZE} feature references")
        if len(events) != len(self.body_version) or len(events) != len(self.as_of_at) or bool(events) != bool(self.release_id):
            raise ValueError("Each event needs a body version and a cutoff, and events share one release")
        return self


def authorize(request: Request, authorization: str = Header(default="")):
    if not compare_digest(authorization.encode(), request.app.state.authorization):
        raise HTTPException(401, "Missing or invalid service credential")


@asynccontextmanager
async def lifespan(application):
    token = os.environ["FEATURE_STORE_TOKEN"]
    if not token:
        raise ValueError("FEATURE_STORE_TOKEN is empty")
    application.state.authorization = f"Bearer {token}".encode()
    with scylla_session() as session:
        application.state.online = OnlineStore(session)
        yield


app = FastAPI(title="VoC Feature Store", lifespan=lifespan)
app.middleware("http")(observe_request)
auth = [Depends(authorize)]


@app.exception_handler(psycopg.OperationalError)
@app.exception_handler(DriverException)
@app.exception_handler(NoHostAvailable)
@app.exception_handler(ConnectionException)
def storage_unavailable(_request, _error):
    return JSONResponse({"detail": "Feature storage temporarily unavailable"}, status_code=503)


@app.get("/metrics", include_in_schema=False)
def metrics():
    return metrics_response()


@app.get("/livez")
def live():
    return {"status": "alive"}


@app.post("/feature-requests", dependencies=auth)
def create(payload: Creation, request: Request):
    key = payload.request_id
    online = request.app.state.online
    values = build_feature_values(payload)
    if payload.release_id == release_id():
        row = online.register(key, values)
    else:
        row = online.get(key)
        if row is None:
            raise HTTPException(409, "Release is not active")
    if any(row[name] != values[name] for name in FEATURE_FIELDS):
        raise HTTPException(409, "Request ID already belongs to different input")
    key = str(key)
    return {"request_id": key, "feature_key": key}


@app.get("/features/{feature_key}", dependencies=auth)
def read_online(feature_key: UUID, request: Request):
    row = request.app.state.online.get(feature_key)
    if row is None:
        raise HTTPException(404, "Online feature not found")
    return feature(row, feature_key)


@app.post("/features/{feature_key}/offline-copy", dependencies=auth)
def copy_offline(feature_key: UUID, request: Request):
    with database() as connection:
        if connection.execute(
            "SELECT 1 FROM feature_store.offline_feature WHERE feature_key=%s", (feature_key,),
        ).fetchone():
            return {"feature_key": str(feature_key)}
        row = request.app.state.online.get(feature_key)
        if row is None:
            raise HTTPException(404, "Online feature not found")
        connection.execute(
            """INSERT INTO feature_store.offline_feature (feature_key,event_id,body_version,release_id,as_of_at,model_text)
                VALUES (%(feature_key)s,%(event_id)s,%(body_version)s,%(release_id)s,%(as_of_at)s,%(model_text)s)
                ON CONFLICT (feature_key) DO NOTHING""", {**row, "feature_key": feature_key},
        )
    return {"feature_key": str(feature_key)}


@app.get("/offline-features", dependencies=auth)
def query_offline(payload: Annotated[OfflineQuery, Query()]):
    keys = payload.feature_key
    with database() as connection:
        results = []
        if keys:
            rows = connection.execute(
                "SELECT * FROM feature_store.offline_feature WHERE feature_key=ANY(%s::uuid[])", (keys,),
            ).fetchall()
            by_key = {row["feature_key"]: row for row in rows}
            results = [feature(by_key[key], key) if key in by_key else None for key in keys]
        if payload.event_id:
            # Match the requested identity and apply the time cutoff independently to each row.
            rows = connection.execute(
                """SELECT f.* FROM unnest(%s::uuid[],%s::integer[],%s::timestamptz[])
                    WITH ORDINALITY AS o(event_id,body_version,as_of_at,position)
                LEFT JOIN LATERAL (
                    SELECT * FROM feature_store.offline_feature
                    WHERE event_id=o.event_id AND body_version=o.body_version
                      AND release_id=%s AND as_of_at<=o.as_of_at
                    ORDER BY as_of_at DESC,feature_key LIMIT 1
                ) AS f ON true ORDER BY o.position""",
                (payload.event_id, payload.body_version, payload.as_of_at, payload.release_id[0]),
            ).fetchall()
            results.extend(feature(row, row["feature_key"]) if row["feature_key"] else None for row in rows)
    return {"items": results}
