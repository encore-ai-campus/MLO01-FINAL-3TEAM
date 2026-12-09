"""Connect the classification job and the Feature Store without changing its inference routing."""

import json
from os import environ, getenv
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class FeatureStore:
    def __init__(self, url, token, release):
        self.url = url.rstrip("/")
        self.token = token
        self.release = release

    @classmethod
    def load(cls):
        url = getenv("FEATURE_STORE_URL")
        if not url:
            return None
        token = environ["FEATURE_STORE_TOKEN"]
        if not token:
            raise ValueError("FEATURE_STORE_TOKEN is empty")
        return cls(url, token, getenv("FEATURE_STORE_RELEASE_ID", "body-v1"))

    def post(self, path, payload=None):
        request = Request(self.url + path, method="POST", data=json.dumps(payload).encode() if payload else None,
                          headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        with urlopen(request, timeout=2) as response:
            return json.load(response)

    def submit(self, connection, company):
        with connection.transaction():
            job = connection.execute("""
                SELECT j.request_id,j.event_id,j.body_version,j.feature_release,s.received_at,h.model_text,
                       CASE WHEN EXISTS(
                           SELECT 1 FROM public.ticket_message m
                           JOIN voc.ticket_message_analysis a ON a.company_id=j.company_id AND a.event_id=m.source_event_id
                               AND a.body_version=m.body_version AND a.preprocess_version=j.preprocess_version
                           JOIN public.ticket t ON t.ticket_id=m.ticket_id AND t.source_event_id=j.event_id
                           WHERE m.source_event_id=j.event_id AND m.body_version=j.body_version
                             AND (m.sender_type,m.message_type)=('customer','inquiry')
                       ) THEN b.context_json->>'form_title' END AS title
                FROM voc.classification_job j
                JOIN voc.model_text_history h USING(company_id,event_id,preprocess_version,body_version)
                JOIN voc.silver_message s ON s.event_id=j.event_id AND s.schema_version=4
                JOIN voc.bronze_message b ON b.event_id=j.event_id
                WHERE j.company_id=%s AND j.state='pending' AND j.feature_state IN ('submit','waiting')
                  AND j.feature_retry_at<=clock_timestamp()
                ORDER BY j.feature_retry_at,j.queued_at LIMIT 1 FOR UPDATE OF j SKIP LOCKED
            """, (company,)).fetchone()
            if not job:
                return False
            key = str(job["request_id"])
            text = f"{job['title']}\n{job['model_text']}" if job["title"] else job["model_text"]
            data = {"request_id": key, "event_id": str(job["event_id"]), "body_version": job["body_version"],
                    "release_id": job["feature_release"], "as_of_at": job["received_at"].isoformat(), "model_text": text}
            status = "submit"
            feature_key = None
            try:
                response = self.post("/feature-requests", data)
            except HTTPError as error:
                error.close()
                if error.code in {400, 409, 422}:
                    status = "failed"
            except (OSError, ValueError):
                pass
            else:
                if isinstance(response, dict) and response.get("request_id") == response.get("feature_key") == key:
                    status = "ready"
                    feature_key = job["request_id"]
            connection.execute("""UPDATE voc.classification_job
                SET feature_state=%s,feature_key=%s,feature_retry_at=clock_timestamp()+interval '2 seconds'
                WHERE request_id=%s""", (status, feature_key, job["request_id"]))
            return True

    def copy(self, connection, company):
        with connection.transaction():
            job = connection.execute("""SELECT request_id,feature_key FROM voc.classification_job
                WHERE company_id=%s AND state='succeeded' AND feature_key IS NOT NULL
                  AND feature_copied_at IS NULL AND feature_retry_at<=clock_timestamp()
                ORDER BY feature_retry_at,finished_at LIMIT 1 FOR UPDATE SKIP LOCKED""", (company,)).fetchone()
            if not job:
                return False
            key = str(job["feature_key"])
            try:
                response = self.post(f"/features/{key}/offline-copy")
            except HTTPError as error:
                error.close()
                response = None
            except (OSError, ValueError):
                response = None
            if isinstance(response, dict) and response.get("feature_key") == key:
                connection.execute("UPDATE voc.classification_job SET feature_copied_at=clock_timestamp() WHERE request_id=%s",
                                   (job["request_id"],))
            else:
                connection.execute("""UPDATE voc.classification_job SET feature_retry_at=clock_timestamp()+interval '2 seconds'
                    WHERE request_id=%s""", (job["request_id"],))
            return True
