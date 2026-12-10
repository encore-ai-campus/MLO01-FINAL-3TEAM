"""Storage for the Feature Store API."""

from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path

from cassandra import ConsistencyLevel
from cassandra.auth import PlainTextAuthProvider
from cassandra.cluster import Cluster, EXEC_PROFILE_DEFAULT, ExecutionProfile
from cassandra.query import dict_factory
import psycopg
from psycopg.rows import dict_row
from psycopg.sql import Identifier, SQL


FEATURE_FIELDS = ("event_id", "body_version", "release_id", "as_of_at", "model_text")


def database():
    credentials = {}
    if path := os.getenv("FEATURE_STORE_DB_PASSWORD_FILE"):
        credentials["password"] = Path(path).read_text().strip()
    return psycopg.connect(os.environ["FEATURE_STORE_DATABASE_URL"], row_factory=dict_row,
                           connect_timeout=3, **credentials)


@contextmanager
def scylla_session():
    hosts = [host.strip() for host in os.environ["FEATURE_STORE_SCYLLA_HOSTS"].split(",") if host.strip()]
    if not hosts:
        raise ValueError("FEATURE_STORE_SCYLLA_HOSTS is empty")
    username = os.getenv("FEATURE_STORE_SCYLLA_USERNAME")
    password = os.getenv("FEATURE_STORE_SCYLLA_PASSWORD")
    if bool(username) != bool(password):
        raise ValueError("ScyllaDB needs both a username and a password when authentication is used")
    auth = PlainTextAuthProvider(username=username, password=password) if username else None
    profile = ExecutionProfile(row_factory=dict_factory, request_timeout=1.5,
                               consistency_level=ConsistencyLevel.QUORUM)
    with Cluster(hosts, port=int(os.getenv("FEATURE_STORE_SCYLLA_PORT", "9042")),
                 auth_provider=auth, connect_timeout=3, control_connection_timeout=3,
                 execution_profiles={EXEC_PROFILE_DEFAULT: profile}) as cluster:
        yield cluster.connect("feature_store")


class OnlineStore:
    def __init__(self, session):
        self.session = session
        self.select = session.prepare("""SELECT event_id,body_version,release_id,as_of_at,model_text
                                      FROM online_feature WHERE feature_key=?""")
        self.insert = session.prepare("""INSERT INTO online_feature
                                      (feature_key,event_id,body_version,release_id,as_of_at,model_text)
                                      VALUES (?,?,?,?,?,?) IF NOT EXISTS""")
        self.insert.serial_consistency_level = ConsistencyLevel.SERIAL

    def get(self, key):
        row = self.session.execute(self.select, (key,)).one()
        if row is not None:
            row["as_of_at"] = datetime.fromisoformat(row["as_of_at"])
        return row

    def register(self, key, values):
        # Store the ISO value to retain the microseconds used by PostgreSQL's offline cutoff.
        at = values["as_of_at"].astimezone(timezone.utc).isoformat()
        result = self.session.execute(
            self.insert, (key, values["event_id"], values["body_version"], values["release_id"], at, values["model_text"]),
        ).one()
        if result["[applied]"]:
            return values
        result["as_of_at"] = datetime.fromisoformat(result["as_of_at"])
        return result


def release_id():
    return os.environ.get("FEATURE_STORE_RELEASE_ID", "body-v1")


def feature(row, key):
    return {
        "feature_key": str(key),
        "event_id": str(row["event_id"]),
        "body_version": row["body_version"],
        "release_id": row["release_id"],
        "as_of_at": row["as_of_at"].isoformat(),
        "features": {"body": row["model_text"]},
    }


def migrate():
    with scylla_session() as session, database() as connection:
        session.execute(Path(__file__).with_name("schema.cql").read_text(), timeout=30)
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('voc-feature-store-schema'))")
        connection.execute(Path(__file__).with_name("schema.sql").read_text())
        legacy_references = connection.execute("""SELECT conname FROM pg_constraint
            WHERE conrelid='feature_store.offline_feature'::regclass
              AND contype='f' AND confrelid=to_regclass('feature_store.request')""").fetchall()
        if legacy_references:
            online = OnlineStore(session)
            # The old API bound the ID before Online storage. Finish saving those inputs too.
            with connection.cursor(name="legacy_feature_requests") as cursor:
                cursor.execute("""SELECT request_id,event_id,body_version,release_id,as_of_at,model_text
                                  FROM feature_store.request ORDER BY request_id""")
                for row in cursor:
                    saved = online.register(row["request_id"], row)
                    if any(saved[field] != row[field] for field in FEATURE_FIELDS):
                        raise ValueError(f"ScyllaDB feature conflicts with legacy request {row['request_id']}")
            for reference in legacy_references:
                connection.execute(SQL("ALTER TABLE feature_store.offline_feature DROP CONSTRAINT {}")
                                   .format(Identifier(reference["conname"])))


if __name__ == "__main__":
    migrate()
