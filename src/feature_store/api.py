"""HTTP API for one active feature release."""

from contextlib import asynccontextmanager
from hmac import compare_digest
import json
import os
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
import psycopg
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
import redis

from store import FEATURE_FIELDS, database, feature, json_message, online_key, online_store, release_id


class Creation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    event_id: UUID
    body_version: int = Field(gt=0)
    release_id: str = Field(min_length=1, max_length=64)
    as_of_at: AwareDatetime
    model_text: str = Field(min_length=1)

    @field_validator("model_text")
    @classmethod
    def nonblank(cls, text):
        if not text.strip():
            raise ValueError("Body must contain text")
        return text


class FeatureReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    body_version: int = Field(gt=0)
    release_id: str = Field(min_length=1, max_length=64)
    as_of_at: AwareDatetime


class OfflineQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feature_keys: list[UUID] = Field(default_factory=list, max_length=250)
    items: list[FeatureReference] = Field(default_factory=list, max_length=250)

    @model_validator(mode="after")
    def valid_batch(self):
        if not 1 <= len(self.feature_keys) + len(self.items) <= 250:
            raise ValueError("Supply between 1 and 250 feature references")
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
    application.state.online = online_store()
    try:
        yield
    finally:
        application.state.online.close()


app = FastAPI(title="VoC Feature Store", lifespan=lifespan)
auth = [Depends(authorize)]


@app.exception_handler(psycopg.OperationalError)
@app.exception_handler(redis.exceptions.RedisError)
def storage_unavailable(_request, _error):
    return JSONResponse({"detail": "Feature storage temporarily unavailable"}, status_code=503)


@app.get("/livez")
def live():
    return {"status": "alive"}


@app.post("/feature-requests", dependencies=auth)
def create(payload: Creation, request: Request):
    values = payload.model_dump()
    with database() as connection:
        if payload.release_id == release_id():
            connection.execute(
                """INSERT INTO feature_store.request
                    (request_id,event_id,body_version,release_id,as_of_at,model_text)
                    VALUES (%(request_id)s,%(event_id)s,%(body_version)s,%(release_id)s,%(as_of_at)s,%(model_text)s)
                    ON CONFLICT (request_id) DO NOTHING""", values,
            )
        row = connection.execute(
            "SELECT event_id,body_version,release_id,as_of_at,model_text FROM feature_store.request WHERE request_id=%s",
            (payload.request_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(409, "Release is not active")
        if any(row[name] != values[name] for name in FEATURE_FIELDS):
            raise HTTPException(409, "Request ID already belongs to different input")
        # Keep the request ID bound to this input even if Online storage is unavailable.
        connection.commit()
        value = json_message(feature(row, payload.request_id))
        if not request.app.state.online.set(online_key(payload.request_id), value):
            raise HTTPException(503, "Online feature could not be stored")
        connection.execute(
            "UPDATE feature_store.request SET ready_at=clock_timestamp() WHERE request_id=%s AND ready_at IS NULL",
            (payload.request_id,),
        )
    key = str(payload.request_id)
    return {"request_id": key, "feature_key": key}


@app.get("/features/{feature_key}", dependencies=auth)
def read_online(feature_key: UUID, request: Request):
    value = request.app.state.online.get(online_key(feature_key))
    if value is None:
        raise HTTPException(404, "Online feature not found")
    return json.loads(value)


@app.post("/features/{feature_key}/offline-copy", dependencies=auth)
def copy_offline(feature_key: UUID):
    with database() as connection:
        copied = connection.execute(
            """INSERT INTO feature_store.offline_feature (feature_key,event_id,body_version,release_id,as_of_at,model_text)
                SELECT request_id,event_id,body_version,release_id,as_of_at,model_text
                FROM feature_store.request WHERE request_id=%s AND ready_at IS NOT NULL
                ON CONFLICT (feature_key) DO NOTHING""", (feature_key,),
        )
        if not copied.rowcount and not connection.execute(
            "SELECT 1 FROM feature_store.offline_feature WHERE feature_key=%s", (feature_key,),
        ).fetchone():
            raise HTTPException(404, "Ready feature not found")
    return {"feature_key": str(feature_key)}


@app.post("/offline-features/query", dependencies=auth)
def query_offline(payload: OfflineQuery):
    with database() as connection:
        rows = connection.execute(
            "SELECT * FROM feature_store.offline_feature WHERE feature_key=ANY(%s::uuid[])",
            (payload.feature_keys,),
        ).fetchall()
        by_key = {row["feature_key"]: row for row in rows}
        results = [feature(by_key[key], key) if key in by_key else None for key in payload.feature_keys]
        if payload.items:
            # Match the requested identity and apply the time cutoff independently to each row.
            rows = connection.execute(
                """SELECT f.* FROM unnest(%s::uuid[],%s::integer[],%s::text[],%s::timestamptz[])
                    WITH ORDINALITY AS o(event_id,body_version,release_id,as_of_at,position)
                LEFT JOIN LATERAL (
                    SELECT * FROM feature_store.offline_feature
                    WHERE event_id=o.event_id AND body_version=o.body_version
                      AND release_id=o.release_id AND as_of_at<=o.as_of_at
                    ORDER BY as_of_at DESC,feature_key LIMIT 1
                ) AS f ON true ORDER BY o.position""",
                ([item.event_id for item in payload.items], [item.body_version for item in payload.items],
                 [item.release_id for item in payload.items], [item.as_of_at for item in payload.items]),
            ).fetchall()
            results.extend(feature(row, row["feature_key"]) if row["feature_key"] else None for row in rows)
    return {"items": results}
