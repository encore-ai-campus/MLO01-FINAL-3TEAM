"""Dispatch Silver feature revisions and process one leased canary job at a time."""
import argparse
import hashlib
import json
import logging
import os
import signal
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from feature_store import FeatureStore
from rollout import DNS_LABEL, SentimentRollout


SENTIMENTS = {"긍정", "중립", "부정", "매우 부정"}
FIELDS = {"sentiment": ("sentiment", "sentiment_status"), "category": ("category_id", "category_status")}
LEASE_SECONDS = 45
HTTP_TIMEOUT = 10
# A handoff evaluates every window. Cover connect + read and leave time to commit.
HANDOFF_TIMEOUT = 75
HANDOFF_LEASE = 2 * HANDOFF_TIMEOUT + LEASE_SECONDS
MAX_ATTEMPTS = 3
READY = Path("/tmp/worker-ready")


@dataclass(frozen=True)
class Release:
    version: str | None
    url: str
    uses_customer_features: bool = False

    @classmethod
    def load(cls, prefix):
        version = os.environ[prefix + "_MODEL_VERSION"].strip()
        base = os.environ[prefix + "_URL"].rstrip("/")
        parsed = urlsplit(base)
        if (not version or parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError(f"Invalid {prefix} release")
        return cls(version, base, os.environ.get(prefix + "_CUSTOMER_FEATURES") == "1")


@dataclass(frozen=True)
class Config:
    company: UUID
    percent: int
    stable: Release
    canary: Release
    category: Release | None = None
    guard_replays: bool = False
    rollout: SentimentRollout | None = None
    intel_rollout: SentimentRollout | None = None
    intel_percent: int = 0
    feature_store: FeatureStore | None = None

    fixed_klue: bool = False

    @classmethod
    def load(cls):
        percent = int(os.environ.get("SENTIMENT_CANARY_PERCENT", "0"))
        if not 0 <= percent <= 100:
            raise ValueError("Sentiment canary percentage must be 0..100")
        category = Release.load("CATEGORY") if {"CATEGORY_URL", "CATEGORY_MODEL_VERSION"} & os.environ.keys() else None
        rollout = None
        if name := os.getenv("VOC_SENTIMENT_ROLLOUT_NAME"):
            namespace = os.environ["POD_NAMESPACE"]
            if not DNS_LABEL.fullmatch(name) or not DNS_LABEL.fullmatch(namespace):
                raise ValueError("Invalid sentiment Rollout name or namespace")
            rollout = SentimentRollout(
                namespace, name, os.getenv("VOC_SENTIMENT_TRAEFIK_URL", "").rstrip("/"),
                features_configured=bool(os.getenv("FEAST_REGISTRY_URL") and os.getenv("FEAST_REDIS_CONNECTION")),
            )
        intel_percent = int(os.getenv("VOC_INTEL_SENTIMENT_PERCENT", "0"))
        if not 0 <= intel_percent <= 100:
            raise ValueError("Intel pilot percentage must be 0..100")
        intel = None
        if os.getenv("VOC_INTEL_SENTIMENT_ROLLOUT_NAME"):
            if not rollout or not rollout.url:
                raise ValueError("Intel pilot requires the legacy Mac fallback")
            name = os.environ["VOC_INTEL_SENTIMENT_ROLLOUT_NAME"]
            url = os.environ["VOC_INTEL_SENTIMENT_TRAEFIK_URL"].rstrip("/")
            if name != "vip-intel-identity-preview" or url != rollout.url + "/vip-intel-identity-preview":
                raise ValueError("Unexpected Intel pilot destination")
            intel = SentimentRollout(rollout.namespace, name, url,
                                     features_configured=rollout.features_configured)
        if intel_percent and intel is None:
            raise ValueError("Intel pilot requires a configured rollout")
        stable = Release.load("STABLE")
        fixed = os.getenv("VIP_FIXED_KLUE") == "1"
        if fixed and (stable.version != "klue-v1" or stable.uses_customer_features or percent or intel_percent):
            raise ValueError("Fixed sentiment requires KLUE v1 without canary traffic")
        return cls(UUID(os.environ["DEMO_COMPANY_UUID"]), percent, stable, Release.load("CANARY"),
                   category, os.environ.get("VOC_GUARD_REPLAYS") == "1", rollout, intel, intel_percent,
                   FeatureStore.load(), fixed_klue=fixed)

    def sentiment_dispatch_target(self, event_id):
        if self.intel_rollout and bucket(self.company, event_id) < self.intel_percent:
            return self.intel_rollout
        return self.rollout

    def managed_target(self, job):
        # Preserve the route selected when this job was queued. Failed Intel
        # attempts remain visible; subsequent leased attempts use Mac fallback.
        if self.intel_rollout:
            if job["model_url"] == self.intel_rollout.url:
                if self.intel_percent and job["attempt_count"] == 1:
                    return self.intel_rollout
                return self.rollout
            if job["model_url"] != self.rollout.url:
                raise PredictionError("unknown_rollout_endpoint")
        return self.rollout


def bucket(company, event):
    key = f"{company}:{event}".encode("ascii")
    return int.from_bytes(hashlib.sha256(key).digest()[:8], "big") % 100


def scope_key(kind, domain):
    return "sentiment" if kind == "sentiment" else f"category/{domain}"


def is_replay(cn, event):
    return cn.execute("""SELECT 1 FROM voc.bronze_message
        WHERE event_id=%s AND (context_json->>'synthetic'='true' OR origin='synthetic-canary')""", (event,)).fetchone()


def routing_percent(cn, config, scope, configured):
    key = (config.company, scope, config.canary.version)
    cn.execute("""INSERT INTO voc.classification_rollout(company_id,scope_key,candidate_version,stable_version,configured_percent)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT (company_id,scope_key,candidate_version) DO UPDATE
        SET stable_version=excluded.stable_version,configured_percent=excluded.configured_percent
        WHERE (classification_rollout.stable_version,classification_rollout.configured_percent)
              IS DISTINCT FROM (excluded.stable_version,excluded.configured_percent)""", (*key,config.stable.version,configured))
    row = cn.execute("""SELECT tripped_at FROM voc.classification_rollout
        WHERE company_id=%s AND scope_key=%s AND candidate_version=%s FOR SHARE""", key).fetchone()
    return 0 if row["tripped_at"] else configured


def observe_canary(cn, job, scope, failed, config):
    if job["route"] != "canary":
        return
    if not config.guard_replays and is_replay(cn, job["event_id"]):
        return
    key = (job["company_id"], scope, job["model_version"])
    state = cn.execute("""SELECT tripped_at,stable_version,to_regclass('voc.model_review_policy') AS policies FROM voc.classification_rollout
        WHERE company_id=%s AND scope_key=%s AND candidate_version=%s FOR UPDATE""", key).fetchone()
    if not state or state["tripped_at"]:
        return
    if not failed:
        cn.execute("""UPDATE voc.classification_rollout SET failures='{}',first_failure_at=NULL
            WHERE company_id=%s AND scope_key=%s AND candidate_version=%s AND failures<>'{}'""", key)
    else:
        record_failure(cn, key, job["event_id"])
    if state["policies"]:
        enforce_saved_limits(cn, key, state["stable_version"], config.guard_replays)


def record_failure(cn, key, event):
    # Duplicate retries of one VOC cannot trip the circuit. Success starts a new streak.
    cn.execute("""WITH observed AS (
        SELECT clock_timestamp() AS at, failures FROM voc.classification_rollout
        WHERE company_id=%s AND scope_key=%s AND candidate_version=%s
    ), events AS (
        SELECT e.key, e.value::timestamptz AS at FROM observed o,jsonb_each_text(o.failures) e
        WHERE e.value::timestamptz > o.at-interval '30 minutes'
        UNION ALL SELECT %s::text,at FROM observed
    ), distinct_events AS (SELECT key,min(at) AS at FROM events GROUP BY key),
    streak AS (SELECT jsonb_object_agg(key,at) AS events,min(at) AS first,count(*) AS n FROM distinct_events)
    UPDATE voc.classification_rollout SET failures=s.events,first_failure_at=s.first,
        tripped_at=CASE WHEN s.n>=3 THEN clock_timestamp() END,
        reason=CASE WHEN s.n>=3 THEN 'consecutive_failures' END
    FROM streak s WHERE company_id=%s AND scope_key=%s AND candidate_version=%s""", (*key,event,*key))


def enforce_saved_limits(cn, key, stable_version, include_replays):
    company, scope, candidate = key
    policy = cn.execute("""SELECT settings FROM voc.model_review_policy WHERE company_id=%s AND scope_key=%s
        AND settings->>'baseline_served'=%s AND settings->>'candidate_served'=%s""",
        (company,scope,stable_version,candidate)).fetchone()
    if not policy:
        return
    limits = policy["settings"]
    kind, _, domain = scope.partition("/")
    rows = cn.execute("""SELECT a.assigned_route AS route,count(*) AS calls,
        100.0*count(*) FILTER (WHERE a.outcome IN ('failed','expired'))/count(*) AS errors,
        CASE WHEN count(a.http_ms)=count(*) THEN percentile_cont(.95) WITHIN GROUP (ORDER BY a.http_ms) END AS p95,
        bool_or(a.served_version IS NOT NULL AND a.served_version<>a.assigned_version OR
            a.assigned_version<>CASE a.assigned_route WHEN 'canary' THEN %s ELSE %s END) AS mixed
        FROM voc.classification_attempt a JOIN voc.classification_job j USING(request_id)
        JOIN public.ticket t ON t.company_id=j.company_id AND t.source_event_id=j.event_id
        JOIN voc.bronze_message b ON b.event_id=j.event_id
        WHERE j.company_id=%s AND j.analysis_kind=%s AND j.route<>'traefik' AND (%s::uuid IS NULL OR t.domain_id=%s::uuid)
          AND a.started_at>clock_timestamp()-interval '30 minutes' AND a.finished_at IS NOT NULL
          AND (%s OR (b.origin IS DISTINCT FROM 'synthetic-canary' AND b.context_json->>'synthetic' IS DISTINCT FROM 'true'))
        GROUP BY a.assigned_route""", (candidate, stable_version, company, kind, domain or None, domain or None, include_replays)).fetchall()
    lanes = {row["route"]: row for row in rows}
    base, canary = lanes.get("stable"), lanes.get("canary")
    # Existing partial policies inherit the same defaults as the administrator's review.
    minimum = limits.get("min_calls", 100)
    error_limit = limits.get("error_limit", 1)
    if not canary or canary["calls"] < minimum or any(row["mixed"] for row in rows):
        return
    base_ready = base and base["calls"] >= minimum
    if base_ready and base["errors"] > error_limit:
        return
    reason = None
    if canary["errors"] > error_limit:
        reason = "candidate_error_rate"
    elif canary["p95"] is not None:
        absolute = limits.get("absolute_p95")
        if ((absolute is not None and canary["p95"] > absolute) or
                (base_ready and base["p95"] and canary["p95"] > base["p95"] * limits.get("latency_limit", 1.5))):
            reason = "candidate_p95"
    if reason:
        cn.execute("""UPDATE voc.classification_rollout SET tripped_at=clock_timestamp(),reason=%s
            WHERE company_id=%s AND scope_key=%s AND candidate_version=%s AND tripped_at IS NULL""", (reason,*key))


def analysis_message(cn, job):
    if job["analysis_kind"] != "sentiment":
        return None
    return cn.execute("""
        SELECT m.ticket_id,a.sentiment_attempt_base
        FROM voc.ticket_message_analysis a
        JOIN public.ticket_message m ON m.source_event_id=a.event_id AND m.body_version=a.body_version
        WHERE (a.company_id,a.event_id,a.preprocess_version,a.body_version)
            =(%(company_id)s,%(event_id)s,%(preprocess_version)s,%(body_version)s)
          AND (m.sender_type,m.message_type)=('customer','inquiry')
    """, job).fetchone()


def dispatch(cn, config):
    """Hand off an outbox row and mark it published atomically; never evaluate unscoped rows."""
    with cn.transaction():
        row = cn.execute("""
            SELECT company_id,event_id,preprocess_version,body_version,analysis_kind,queued_at
            FROM voc.ticket_analysis_outbox WHERE company_id=%s AND published_at IS NULL
              AND analysis_kind IN ('sentiment','category')
            ORDER BY queued_at,event_id,analysis_kind LIMIT 1 FOR UPDATE SKIP LOCKED
        """, (config.company,)).fetchone()
        if row is None:
            return False
        message = analysis_message(cn, row)
        ticket = cn.execute("""
            SELECT domain_id FROM public.ticket WHERE company_id=%s
            AND ticket_id=coalesce(%s,(SELECT ticket_id FROM public.ticket WHERE source_event_id=%s))
        """, (config.company, message["ticket_id"] if message else None, row["event_id"])).fetchone()
        sentiment = row["analysis_kind"] == "sentiment"
        weighted = sentiment and config.rollout and config.rollout.url
        if not sentiment:
            route, release = "stable", config.category or config.stable
        elif config.fixed_klue:
            # Keep the managed route available for previously queued jobs only.
            route, release = "stable", config.stable
        elif weighted and (config.guard_replays or not is_replay(cn, row["event_id"])):
            selected = config.sentiment_dispatch_target(row["event_id"])
            route, release = "traefik", Release(None, selected.url)
        else:
            percent = routing_percent(cn, config, "sentiment", config.percent) if ticket else 0
            canary = bucket(config.company, row["event_id"]) < percent
            release = config.canary if canary else config.stable
            if not message and canary and release.uses_customer_features and not config.stable.uses_customer_features:
                snapshot = cn.execute("""
                    SELECT 1 FROM voc.feature_snapshot
                    WHERE company_id=%(company_id)s AND silver_event_id=%(event_id)s
                      AND preprocess_version=%(preprocess_version)s AND body_version=%(body_version)s
                """, row).fetchone()
                if snapshot is None:
                    canary, release = False, config.stable
            route = "canary" if canary else "stable"
        feature_release = config.feature_store.release if sentiment and config.feature_store else None
        cn.execute("""
            INSERT INTO voc.classification_job
                (company_id,event_id,preprocess_version,body_version,analysis_kind,queued_at,route,model_version,
                 model_url,uses_customer_features,feature_release,feature_state)
            VALUES (%(company_id)s,%(event_id)s,%(preprocess_version)s,%(body_version)s,%(analysis_kind)s,
                    %(queued_at)s,%(route)s,%(model_version)s,%(model_url)s,%(uses_customer_features)s,
                    %(feature_release)s,%(feature_state)s)
            ON CONFLICT (company_id,event_id,preprocess_version,body_version,analysis_kind) DO NOTHING
        """, {**row, "route": route, "model_version": release.version, "model_url": release.url,
            "uses_customer_features": release.uses_customer_features, "feature_release": feature_release,
            "feature_state": "submit" if feature_release else None})
        cn.execute("""
            UPDATE voc.ticket_analysis_outbox SET published_at=clock_timestamp()
            WHERE company_id=%(company_id)s AND event_id=%(event_id)s AND analysis_kind=%(analysis_kind)s
              AND preprocess_version=%(preprocess_version)s AND body_version=%(body_version)s
        """, row)
        return True


def current_ticket(cn, job):
    # Same lock order as Silver projection (Silver first, then ticket). Locks last
    # only until the claim/result transaction commits, never across network I/O.
    silver = cn.execute("""
        SELECT body_version,message_kind FROM voc.silver_message
        WHERE event_id=%(event_id)s AND schema_version=4 FOR SHARE
    """, job).fetchone()
    if not silver or silver["body_version"] != job["body_version"] or silver["message_kind"] != "customer_inquiry":
        return None
    message = analysis_message(cn, job)
    value, status = map(sql.Identifier, FIELDS[job["analysis_kind"]])
    ticket = cn.execute(sql.SQL("""
        SELECT t.ticket_id,t.domain_id,t.source_event_id,t.agent_state,
               CASE WHEN %(analysis_kind)s='sentiment' AND t.sentiment_base_status IS NOT NULL
                    THEN t.sentiment_base ELSE t.{}::text END AS current_value,
               CASE WHEN %(analysis_kind)s='sentiment' THEN coalesce(t.sentiment_base_status,t.sentiment_status)
                    ELSE t.{} END AS current_status,
               CASE WHEN t.source_event_id=%(event_id)s THEN b.context_json->>'form_title' END AS sentiment_title
        FROM public.ticket t LEFT JOIN voc.bronze_message b ON b.event_id=t.source_event_id
        WHERE t.company_id=%(company_id)s AND t.ticket_id=coalesce(%(message_ticket_id)s,
            (SELECT ticket_id FROM public.ticket WHERE source_event_id=%(event_id)s))
          AND (t.agent_state IS NULL OR t.agent_state='HANDOFF')
          AND (%(analysis_kind)s <> 'category' OR NOT t.is_category_manual)
          AND NOT EXISTS (SELECT FROM voc.model_text_history h WHERE h.company_id=t.company_id
                AND h.event_id=%(event_id)s AND h.body_version=%(body_version)s
                AND h.preprocess_version>%(preprocess_version)s)
        FOR UPDATE OF t
    """).format(value, status), {**job, "message_ticket_id": message["ticket_id"] if message else None}).fetchone()
    if ticket is not None and message is not None:
        ticket.update(message_analysis=True, sentiment_attempt_base=message["sentiment_attempt_base"])
    return ticket


def project(cn, job, ticket, value, status):
    if ticket is None:
        return False
    if job["analysis_kind"] == "sentiment" and value == "매우 부정":
        value = "부정"
    if ticket.get("message_analysis"):
        updated = cn.execute("""
            UPDATE voc.ticket_message_analysis
            SET sentiment_state=%(status)s,sentiment=%(value)s,
                softening_state=CASE WHEN %(value)s='부정' THEN 'pending' END,
                softening_ready_at=clock_timestamp()
            WHERE (company_id,event_id,preprocess_version,body_version)
                =(%(company_id)s,%(event_id)s,%(preprocess_version)s,%(body_version)s)
              AND sentiment_reviewed_at IS NULL
        """, {**job, "status": status, "value": value})
        if not updated.rowcount:
            return False
        if ticket["source_event_id"] == job["event_id"]:
            project_ticket(cn, job, ticket, value, status)
        return status != "failed"
    return project_ticket(cn, job, ticket, value, status)


def project_ticket(cn, job, ticket, value, status):
    sentiment = job["analysis_kind"] == "sentiment"
    # current_ticket already holds the row lock. Read the manual event after acquiring it.
    if sentiment and cn.execute("""
        SELECT 1 FROM public.ticket_event e JOIN public.event_type t USING(event_type_id)
        WHERE e.ticket_id=%s AND t.code='ticket_sentiment_changed'
    """, (ticket["ticket_id"],)).fetchone():
        return False
    marker = cn.execute("""
        SELECT value,status,request_id FROM voc.classification_projection WHERE ticket_id=%s AND analysis_kind=%s
    """, (ticket["ticket_id"], job["analysis_kind"])).fetchone()
    expected = (marker["value"], marker["status"]) if marker else (None, "pending")
    if (ticket["current_value"], ticket["current_status"]) != expected:
        return False
    if status != "running" and (not marker or marker["request_id"] != job["request_id"]):
        return False
    if sentiment and status != "succeeded":
        value = ticket["current_value"]
    field, state = map(sql.Identifier, ("sentiment_base", "sentiment_base_status") if sentiment else FIELDS[job["analysis_kind"]])
    cn.execute(sql.SQL("UPDATE public.ticket SET {}=%s, {}=%s, updated_at=clock_timestamp() WHERE ticket_id=%s")
               .format(field, state), (value, status, ticket["ticket_id"]))
    if sentiment:
        cn.execute("SELECT voc.refresh_ticket_sentiment(%s)", (ticket["ticket_id"],))
    cn.execute("""
        INSERT INTO voc.classification_projection(ticket_id,analysis_kind,request_id,value,status)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT(ticket_id,analysis_kind) DO UPDATE
        SET request_id=excluded.request_id,value=excluded.value,status=excluded.status
    """, (ticket["ticket_id"], job["analysis_kind"], job["request_id"], str(value) if value is not None else None, status))
    # A failed sentiment job records its state without applying a new result.
    return not (sentiment and status == "failed")


def terminate(cn, job, state, *, label=None, applied=False):
    cn.execute("""
        UPDATE voc.classification_job SET state=%s, finished_at=clock_timestamp(), label=%s, applied=%s
        WHERE request_id=%s
    """, (state, label, applied, job["request_id"]))


def pause_withdrawn(cn, job):
    # An already-published outbox row is retained when a role changes. If the
    # same revision is later confirmed again, its original job must resume.
    withdrawn = cn.execute("""
        SELECT 1 FROM voc.silver_message WHERE event_id=%(event_id)s AND schema_version=4
        AND body_version=%(body_version)s AND message_kind<>'customer_inquiry'
    """, job).fetchone()
    if withdrawn:
        cn.execute("UPDATE voc.classification_job SET state='pending',ready_at=now() WHERE request_id=%s",
                   (job["request_id"],))
    return bool(withdrawn)


def claim(cn, config):
    """Return (did_work, job). Expired labels, roles and leases are handled before HTTP."""
    with cn.transaction():
        job = cn.execute("""
            SELECT j.* FROM voc.classification_job j JOIN voc.silver_message s ON s.event_id=j.event_id AND s.schema_version=4
            WHERE j.company_id=%s AND j.state IN ('pending','running') AND j.ready_at<=clock_timestamp()
              AND (j.feature_state IS NULL OR j.feature_state IN ('ready','failed'))
              AND (s.message_kind='customer_inquiry' OR s.body_version<>j.body_version)
              AND (j.route<>'traefik' OR (%s AND NOT EXISTS (
                  SELECT FROM voc.classification_job legacy
                  JOIN voc.silver_message old ON old.event_id=legacy.event_id AND old.schema_version=4
                  WHERE legacy.company_id=j.company_id AND legacy.analysis_kind='sentiment'
                    AND legacy.route<>'traefik' AND legacy.state IN ('pending','running')
                    AND legacy.queued_at<=j.queued_at
                    AND (old.message_kind='customer_inquiry' OR old.body_version<>legacy.body_version)
              )))
            ORDER BY j.ready_at,j.queued_at,j.request_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        """, (config.company, config.rollout is not None)).fetchone()
        if job is None:
            return False, None
        ticket = current_ticket(cn, job)
        scope = scope_key(job["analysis_kind"], ticket["domain_id"]) if ticket else None
        if job["state"] == "running":
            cn.execute("""
                UPDATE voc.classification_attempt SET finished_at=clock_timestamp(),outcome='expired',error_code='lease_expired'
                WHERE request_id=%(request_id)s AND attempt_no=%(attempt_count)s AND finished_at IS NULL
            """, job)
            if scope:
                observe_canary(cn, job, scope, True, config)
        if ticket is None and pause_withdrawn(cn, job):
            return True, None
        if job["attempt_count"] - (ticket or {}).get("sentiment_attempt_base", 0) >= MAX_ATTEMPTS:
            applied = project(cn, job, ticket, None, "failed")
            terminate(cn, job, "failed", applied=applied)
            return True, None
        if not project(cn, job, ticket, None, "running"):
            terminate(cn, job, "skipped")
            return True, None
        release = None
        if job["analysis_kind"] == "category":
            fixed = config.category or config.stable
            if (job["route"], job["model_version"], job["model_url"], job["uses_customer_features"]) != (
                "stable", fixed.version, fixed.url, fixed.uses_customer_features,
            ):
                release = fixed
        elif (
            job["route"] == "stable" and config.rollout is not None and bool(config.rollout.url)
            and job["model_version"] != config.stable.version
        ):
            release = config.stable
        elif job["route"] == "canary":
            guard = cn.execute("""SELECT tripped_at FROM voc.classification_rollout
                WHERE company_id=%s AND scope_key=%s AND candidate_version=%s FOR SHARE""",
                (config.company,scope,job["model_version"])).fetchone()
            if guard and guard["tripped_at"]:
                release = config.stable
        if release:
            # Existing attempts keep their original release.
            cn.execute("""UPDATE voc.classification_attempt SET assigned_route=%(route)s,assigned_version=%(model_version)s
                WHERE request_id=%(request_id)s AND assigned_route IS NULL""",job)
            job.update(route="stable", model_version=release.version, model_url=release.url,
                       uses_customer_features=release.uses_customer_features, feature_snapshot_id=None)
            cn.execute("""UPDATE voc.classification_job SET route=%(route)s,model_version=%(model_version)s,
                model_url=%(model_url)s,uses_customer_features=%(uses_customer_features)s,feature_snapshot_id=NULL
                WHERE request_id=%(request_id)s""", job)
        if job["route"] == "traefik" and job["attempt_count"]:
            previous = cn.execute("""
                SELECT served_version FROM voc.classification_attempt
                WHERE request_id=%(request_id)s AND attempt_no=%(attempt_count)s AND served_route IS NOT NULL
            """, job).fetchone()
            job["retry_version"] = previous["served_version"] if previous else None
        job["handoff_input"] = ticket.get("agent_state") == "HANDOFF"
        lease = HANDOFF_LEASE if job["handoff_input"] else LEASE_SECONDS
        job["attempt_count"] += 1
        cn.execute("""
            UPDATE voc.classification_job SET state='running', attempt_count=%s,
                ready_at=clock_timestamp()+%s*interval '1 second' WHERE request_id=%s
        """, (job["attempt_count"], lease, job["request_id"]))
        cn.execute("""
            INSERT INTO voc.classification_attempt(request_id,attempt_no,assigned_route,assigned_version) VALUES(%s,%s,%s,%s)
        """, (job["request_id"], job["attempt_count"], None if job["route"] == "traefik" else job["route"],
              None if job["route"] == "traefik" else job["model_version"]))
        feature = cn.execute("""
            SELECT model_text FROM voc.model_text_history WHERE company_id=%(company_id)s AND event_id=%(event_id)s
              AND preprocess_version=%(preprocess_version)s AND body_version=%(body_version)s
        """, job).fetchone()
        if job["analysis_kind"] == "category" and job["handoff_input"]:
            feature = cn.execute("""
                SELECT body AS model_text FROM voc.agent_category_input
                WHERE company_id=%(company_id)s AND source_event_id=%(event_id)s
            """, job).fetchone()
        job.update(domain_id=str(ticket["domain_id"]), model_text=feature["model_text"],
                   message_analysis=ticket.get("message_analysis", False),
                   sentiment_title=ticket["sentiment_title"])
        if job["uses_customer_features"] or (
            job["route"] == "traefik" and config.rollout.features_configured
        ):
            job["snapshot"] = cn.execute("""
                SELECT feature_snapshot_id,title,body,unresolved_count,avg_first_reply_7d_ms / 1000 AS avg_first_reply_7d_seconds,available_at
                FROM voc.feature_snapshot
                WHERE company_id=%(company_id)s AND available_at<=clock_timestamp()
                  AND ((%(message_analysis)s AND silver_event_id=%(root_event_id)s)
                       OR (NOT %(message_analysis)s AND (silver_event_id,preprocess_version,body_version)
                          =(%(event_id)s,%(preprocess_version)s,%(body_version)s)))
                ORDER BY available_at,feature_snapshot_id LIMIT 1
            """, {**job, "root_event_id": ticket["source_event_id"]}).fetchone()
            if job["snapshot"] and job["route"] != "traefik":
                cn.execute("""
                    UPDATE voc.classification_job SET feature_snapshot_id=%s WHERE request_id=%s
                """, (job["snapshot"]["feature_snapshot_id"],job["request_id"]))
        return True, job


class PredictionError(Exception):
    def __init__(self, code, served_version=None):
        super().__init__(code)
        self.code = code
        self.served_version = served_version


def billed_cost(headers):
    value = headers.get("X-Inference-Cost-KRW") if headers else None
    if not value:
        return None
    try:
        cost = Decimal(value)
        return cost if cost.is_finite() and 0 <= cost <= 10**12 and cost.as_tuple().exponent >= -12 else None
    except InvalidOperation:
        return None


def record_identity(job, rollout, headers):
    for key in ("served_route", "served_version", "served_replica_set"):
        job.pop(key, None)
    if not headers:
        return
    version = headers.get("X-Voc-Model-Version", "")
    replica_hash = headers.get("X-Voc-Replica-Set", "")
    if DNS_LABEL.fullmatch(version):
        job["served_version"] = version
    if DNS_LABEL.fullmatch(replica_hash):
        job["served_replica_set"] = replica_hash
    # The persisted replica_set is the real inference backend, not the relay.
    # Never retain a previous route on a missing or invalid new identity.
    gateway_hash = headers.get("X-Voc-Proxy-Replica-Set", "")
    backend_cluster = headers.get("X-Voc-Backend-Cluster", "")
    if DNS_LABEL.fullmatch(version) and DNS_LABEL.fullmatch(replica_hash):
        try:
            if gateway_hash or backend_cluster:
                job["served_route"] = rollout.identify_intel(
                    version, replica_hash, gateway_hash, backend_cluster)
            else:
                job["served_route"] = rollout.identify(version, replica_hash)
        except (OSError, HTTPException, ValueError, KeyError):
            logging.warning("Unable to verify model identity request_id=%s", job["request_id"])


def customer_input(snapshot):
    from online_features import read_online

    if not snapshot:
        raise PredictionError("missing_feature_snapshot")
    try:
        online = read_online(snapshot)
    except Exception:
        raise PredictionError("feature_store_error") from None
    return {"model_text": online.pop("body"), "title": online.pop("title"), "customer_features": online}


def predict(job, rollout=None):
    request_id = str(job["request_id"])
    message_analysis = job.get("message_analysis", False)
    title = job.get("sentiment_title") if message_analysis else None
    text = f"{title}\n{job['model_text']}" if title else job["model_text"]
    body = {"request_id": request_id, "analysis_kind": job["analysis_kind"],
            "model_text": text, "domain_id": job["domain_id"]}
    if job.get("handoff_input"):
        body["handoff_input"] = True
    requires_features = job.get("uses_customer_features", False)
    target = None
    stable = None
    if rollout:
        try:
            if job["attempt_count"] > 1:
                target = rollout.retry(job.get("retry_version"))
                if target is None:
                    raise PredictionError("rollout_unavailable")
                requires_features = target.uses_customer_features
            elif rollout.features_configured:
                stable, requires_features = rollout.first_request_features()
        except (OSError, HTTPException, ValueError, KeyError) as exc:
            raise PredictionError("rollout_unavailable") from exc
    if job.get("feature_key"):
        if requires_features:
            raise PredictionError("feature_release_incompatible")
        body.pop("model_text")
        body.update(feature_key=str(job["feature_key"]), feature_release=job["feature_release"])
    elif requires_features:
        try:
            if message_analysis and not job.get("snapshot"):
                body["customer_features"] = {"unresolved_count": None, "avg_first_reply_7d_seconds": None}
            else:
                body.update(customer_input(job.get("snapshot")))
                job["used_feature_snapshot_id"] = job["snapshot"]["feature_snapshot_id"]
            if message_analysis or job.get("handoff_input"):
                body.update(model_text=job["model_text"], title=title)
        except PredictionError:
            if not rollout:
                raise
            if stable is None and target is not None and target.route != "stable":
                try:
                    stable = rollout.retry(None)
                except (OSError, HTTPException, ValueError, KeyError) as exc:
                    raise PredictionError("rollout_unavailable") from exc
            if stable is None or stable.uses_customer_features:
                raise
            target = stable
    url = job["model_url"]
    if target is not None:
        url = target.url
        job.update(assigned_route=target.route, assigned_version=target.version)
    request = Request(url + "/v1/predict", json.dumps(body).encode(), {"Content-Type": "application/json"})
    trace_id = None
    if job.get("event_id"):
        try:
            trace_id = str(UUID(str(job["event_id"])))
            request.add_header("X-VIP-Trace-ID", trace_id)
        except ValueError:
            pass  # Keep legacy jobs without a usable event ID routable.
    started = time.perf_counter()
    headers = None
    try:
        try:
            timeout = HANDOFF_TIMEOUT if job.get("handoff_input") else HTTP_TIMEOUT
            with urlopen(request, timeout=timeout) as response:
                headers = getattr(response, "headers", None)
                raw = response.read(65537)
        finally:
            job["http_ms"] = (time.perf_counter() - started) * 1000
        if len(raw) > 65536:
            raise PredictionError("response_too_large")
        result = json.loads(raw)
    except HTTPError as exc:
        headers = exc.headers
        exc.close()
        raise PredictionError(f"http_{exc.code}") from None
    except (OSError, URLError, HTTPException) as exc:
        raise PredictionError("transport_error") from exc
    except (UnicodeError, ValueError):
        raise PredictionError("invalid_json") from None
    finally:
        job["cost_krw"] = billed_cost(headers)
        if rollout:
            record_identity(job, rollout, headers)
    if not isinstance(result, dict) or result.get("request_id") != request_id or result.get("analysis_kind") != job["analysis_kind"]:
        raise PredictionError("response_mismatch")
    version = result.get("model_version")
    if rollout and not job.get("served_route"):
        raise PredictionError("unverified_model_identity")
    expected_version = job["served_version"] if rollout else job["model_version"]
    if version != expected_version or (target and version != target.version):
        raise PredictionError("model_version_mismatch", version if isinstance(version, str) and len(version) <= 100 else None)
    if "label" not in result:
        raise PredictionError("missing_label", version)
    label = result["label"]
    if job["analysis_kind"] == "sentiment":
        valid = isinstance(label, str) and label in SENTIMENTS
    else:
        valid = label is None or (isinstance(label, str) and bool(label.strip()) and len(label) <= 128)
    if not valid:
        raise PredictionError("invalid_label", version)
    if trace_id:
        logging.info("trace_id=%s stage=classification_worker kind=%s http_ms=%.2f",
                     trace_id, job["analysis_kind"], job["http_ms"])
    return label


def finish(cn, job, label=None, error=None, *, config=None):
    with cn.transaction():
        locked = cn.execute("""
            SELECT state,attempt_count FROM voc.classification_job WHERE request_id=%s FOR UPDATE
        """, (job["request_id"],)).fetchone()
        if locked["state"] != "running" or locked["attempt_count"] != job["attempt_count"]:
            return  # A newer lease owns both the ticket write and its attempt history.
        ticket = current_ticket(cn, job)
        value = label
        if error is None and job["analysis_kind"] == "category" and label is not None:
            mapping = cn.execute("""
                SELECT category_id FROM voc.classification_category_map WHERE domain_id=%s AND label=%s
            """, (job["domain_id"], label)).fetchone()
            if mapping is None:
                error = PredictionError("unmapped_category", job["model_version"])
            else:
                value = mapping["category_id"]
        managed = job["route"] == "traefik"
        served_version = job.get("served_version") if managed else error.served_version if error else job["model_version"]
        cn.execute("""
            UPDATE voc.classification_attempt SET finished_at=clock_timestamp(), outcome=%s, error_code=%s, served_version=%s,
                http_ms=%s,cost_krw=%s,served_replica_set=%s,served_route=%s,
                assigned_route=coalesce(%s,assigned_route),assigned_version=coalesce(%s,assigned_version)
            WHERE request_id=%s AND attempt_no=%s
        """, ("failed" if error else "succeeded", error.code if error else None, served_version,
              job.get("http_ms"), job.get("cost_krw"), job.get("served_replica_set"), job.get("served_route"),
              job.get("assigned_route") or job.get("served_route"),
              job.get("assigned_version") or (served_version if job.get("served_route") else None),
              job["request_id"], job["attempt_count"]))
        if managed and job.get("served_route"):
            cn.execute("UPDATE voc.classification_job SET model_version=%s WHERE request_id=%s",
                       (served_version, job["request_id"]))
        if managed and error is None and job.get("used_feature_snapshot_id"):
            cn.execute("UPDATE voc.classification_job SET feature_snapshot_id=%s WHERE request_id=%s",
                       (job["used_feature_snapshot_id"], job["request_id"]))
        if config and ticket:
            observe_canary(cn, job, scope_key(job["analysis_kind"], ticket["domain_id"]), error is not None, config)
        if ticket is None and pause_withdrawn(cn, job):
            return
        if error is None:
            applied = project(cn, job, ticket, value, "succeeded")
            terminate(cn, job, "succeeded", label=label, applied=applied)
            if job.get("feature_key"):
                cn.execute("UPDATE voc.classification_job SET feature_retry_at=clock_timestamp() WHERE request_id=%s",
                           (job["request_id"],))
        elif ticket is None:
            terminate(cn, job, "skipped")
        elif job.get("feature_state") == "failed" or job["attempt_count"] - ticket.get("sentiment_attempt_base", 0) >= MAX_ATTEMPTS:
            applied = project(cn, job, ticket, None, "failed")
            terminate(cn, job, "failed", applied=applied)
        else:
            cn.execute("""
                UPDATE voc.classification_job SET state='pending', ready_at=clock_timestamp()+%s*interval '1 second'
                WHERE request_id=%s
            """, (2 ** (job["attempt_count"] - ticket.get("sentiment_attempt_base", 0) - 1), job["request_id"]))


def process_one(cn, config):
    queued = dispatch(cn, config)
    feature_activity = False
    if config.feature_store:
        feature_activity = config.feature_store.submit(cn, config.company)
        feature_activity = config.feature_store.copy(cn, config.company) or feature_activity
    claimed, job = claim(cn, config)
    if job is not None:
        try:
            if job.get("feature_state") == "failed":
                raise PredictionError("feature_creation_rejected")
            if job["route"] == "traefik":
                selected = config.managed_target(job)
                if selected is None:
                    raise PredictionError("rollout_unavailable")
                # The persisted model_url remains the original dispatch choice.
                # This attempt's actual identity is recorded by record_identity.
                job["model_url"] = selected.url
                label = predict(job, selected)
            else:
                label = predict(job)
        except PredictionError as exc:
            logging.warning("Inference failed request_id=%s code=%s", job["request_id"], exc.code)
            finish(cn, job, error=exc, config=config)
        else:
            finish(cn, job, label=label, config=config)
    resolved = cn.execute("SELECT voc.resolve_inquiry(%s) AS resolved", (config.company,)).fetchone()["resolved"]
    return queued or feature_activity or claimed or resolved


def idle_seconds():
    """Read once at startup. Preserve the previous interval if unset."""
    ms = int(os.getenv("VOC_CLASSIFICATION_POLL_MS", "500"))
    if not 100 <= ms <= 5000:
        raise ValueError("VOC_CLASSIFICATION_POLL_MS must be between 100 and 5000")
    return ms / 1000


def main():
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["migrate", "verify-schema", "run", "once"])
    action = parser.parse_args().command
    if action == "run":
        READY.unlink(missing_ok=True)
    password_file = os.getenv("PGPASSWORD_FILE")
    credentials = {"password": Path(password_file).read_text().strip()} if password_file else {}
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row, connect_timeout=5, **credentials) as cn:
        if action in {"migrate", "verify-schema"}:
            script = "schema.sql" if action == "migrate" else "verify-schema.sql"
            with cn.transaction():
                cn.execute(Path(__file__).with_name(script).read_text())
            return
        config = Config.load()
        poll = idle_seconds()
        stopping = False

        def drain(signum, frame):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, drain)
        signal.signal(signal.SIGINT, drain)
        while not stopping:
            worked = process_one(cn, config)
            if action == "once":
                return
            if not READY.exists():
                READY.touch()
            if not worked:
                time.sleep(poll)


if __name__ == "__main__":
    main()
