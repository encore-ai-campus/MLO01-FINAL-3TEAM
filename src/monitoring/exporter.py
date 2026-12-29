"""Read collector status, PostgreSQL queue status and Flink REST metadata."""
import json
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

import psycopg

ROOT = Path("/data")
FLINK = "http://jobmanager:8081"
SOURCES = ("gmail", "discord")


def sample(rows, name, value, **labels):
    encoded = ",".join(f"{key}={json.dumps(str(item), ensure_ascii=False)}" for key, item in labels.items())
    rows.append(f"voc_{name}" + ("{" + encoded + "}" if labels else "") + f" {value}")


def capture_metrics(rows):
    for source in SOURCES:
        try:
            info = json.loads((ROOT / "status" / f"{source}.json").read_text())
            observed = datetime.fromisoformat(info["at"])
            if observed.tzinfo is None:
                continue
            ready = int(info["state"] == "ready")
            sample(rows, "collector_status_observed_seconds", observed.timestamp(), channel=source)
            sample(rows, "collector_ready", ready, channel=source)
        except (OSError, KeyError, ValueError, TypeError):
            continue
    try:
        with capture_connection() as cn:
            pending = dict(cn.execute("SELECT channel,pending FROM voc_monitor.capture_backlog"))
            cursors = cn.execute("SELECT channel,source_key,position,phase FROM voc_monitor.capture_checkpoint")
            for channel, source, position, phase in cursors:
                sample(rows, "collector_position", 1, channel=channel, source=source, position=position, phase=phase)
            for source in SOURCES:
                sample(rows, "capture_pending", pending.get(source, 0), channel=source)
    except (OSError, psycopg.Error):
        return


def capture_connection():
    password = Path("/run/secrets/monitor_reader_password").read_text().strip()
    return psycopg.connect(user="voc_monitor_reader", password=password, connect_timeout=2)


def queue_metrics(rows):
    try:
        with capture_connection() as cn:
            for stage, count in cn.execute("SELECT stage,pending FROM voc_monitor.queue_backlog"):
                sample(rows, "queue_pending", count, stage=stage)
    except (OSError, psycopg.Error):
        return False
    return True


def flink_json(path):
    with urlopen(FLINK + path, timeout=2) as response:
        return json.load(response)


def flink_metrics(rows):
    try:
        jobs = flink_json("/jobs/overview")["jobs"]
        jobs = [job for job in jobs if job["name"] == "VoC PostgreSQL queue standardization v4"]
        if not jobs:
            return True
        job = max(jobs, key=lambda item: item["start-time"])
        sample(rows, "flink_job_state", 1, state=job["state"])
        checkpoints = flink_json("/jobs/" + job["jid"] + "/checkpoints")
        for status in ("completed", "failed", "restored"):
            sample(rows, "flink_checkpoints", checkpoints["counts"][status], state=status)
        if completed := checkpoints["latest"].get("completed"):
            stamp = completed.get("latest_ack_timestamp", 0)
            if stamp > 0:
                sample(rows, "flink_last_checkpoint_seconds", stamp / 1000)
                sample(rows, "flink_last_checkpoint_duration_ms", completed["end_to_end_duration"])
        if restored := checkpoints["latest"].get("restored"):
            sample(rows, "flink_last_restore_seconds", restored["restore_timestamp"] / 1000)
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return True


def runtime_metrics(rows):
    from runtime_snapshot import metrics
    try:
        data = json.loads((ROOT / "operations-snapshot.json").read_text())
        for name, value, labels in metrics(data):
            sample(rows, name, value, **labels)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass


def agent_metrics(rows):
    try:
        with capture_connection() as cn:
            for metric, label, value in cn.execute("SELECT metric,label,value FROM voc_monitor.agent_metrics"):
                if value is not None:
                    sample(rows, "agent_" + metric, value, kind=label)
    except (OSError, psycopg.Error):
        return False
    return True


def scrape():
    rows = []
    capture_metrics(rows)
    runtime_metrics(rows)
    sample(rows, "observation_available", int(agent_metrics(rows)), metric="agent")
    sample(rows, "observation_available", int(queue_metrics(rows)), metric="postgres_queue")
    sample(rows, "observation_available", int(flink_metrics(rows)), metric="flink")
    return "\n".join(rows) + "\n"


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        content = scrape().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 9108), MetricsHandler).serve_forever()
