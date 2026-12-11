from datetime import datetime
import io
import json
import os
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from .datasets import SCHEMA, checksum, exclude_evaluation, finalize_dataset, load_snapshot, retrieve_features
from .offline_features import read_rows


class DatasetSafetyTests(TestCase):
    def test_same_conversation_or_duplicate_text_is_excluded_from_training(self):
        evaluation = [{"source_conversation": "thread-1", "text_sha256": "text-1"}]
        same_thread = {"source_conversation": "thread-1", "text_sha256": "rewritten"}
        copied_text = {"source_conversation": "thread-2", "text_sha256": "text-1"}
        independent = {"source_conversation": "thread-3", "text_sha256": "text-3"}
        self.assertEqual(exclude_evaluation([same_thread, copied_text, independent], evaluation), [independent])

    def test_other_message_from_an_evaluation_ticket_is_excluded(self):
        evaluation = [{"ticket_uuid": "ticket-1", "source_conversation": "mail", "text_sha256": "first"}]
        other_message = {"ticket_uuid": "ticket-1", "source_conversation": None, "text_sha256": "follow-up"}
        self.assertEqual(exclude_evaluation([other_message], evaluation), [])

    @patch.dict(os.environ, {"FEATURE_STORE_URL": "http://features.test"})
    @patch("ml.training.datasets.read_rows")
    def test_training_uses_archived_body_and_records_feature_key(self, read):
        row = dict.fromkeys(SCHEMA.names)
        row.update(feature_uuid="snapshot", body="earlier body", calculation_sources="{}", offline_feature_key="stored")
        original_reference = row["offline_feature_key"]
        read.return_value = {
            "snapshot": {"feature_key": "stored", "release_id": "body-v1", "as_of_at": "2026-12-09T10:00:00Z",
                         "features": {"body": "archived body"}},
        }
        retrieve_features([row])
        self.assertEqual(row["body"], "archived body")
        self.assertEqual(row["text_sha256"], checksum(b"archived body"))
        self.assertEqual(json.loads(row["calculation_sources"])["feature_store"]["feature_key"], original_reference)
        self.assertEqual(pa.Table.from_pylist([row], schema=SCHEMA).to_pylist(), [row])

    @patch.dict(os.environ, {"FEATURE_STORE_URL": "http://features.test", "FEATURE_STORE_TOKEN": "test-token",
                             "FEATURE_STORE_RELEASE_ID": "body-v1"})
    @patch("ml.training.offline_features.urlopen")
    def test_offline_lookup_splits_get_batches_and_encodes_the_historical_cutoff(self, open_url):
        as_of_at = datetime.fromisoformat("2026-12-10T10:30:00.123456+09:00")
        rows = [{"feature_uuid": i, "silver_event_id": str(UUID(int=i)), "body_version": 1, "received_at": as_of_at}
                for i in range(1, 27)]
        for row in rows[:25]:
            row["offline_feature_key"] = row["silver_event_id"]
        saved = [{"feature_key": row["offline_feature_key"], "event_id": row["silver_event_id"], "body_version": 1,
                  "release_id": "body-v1", "features": {"body": "saved"}} for row in rows[:25]]
        open_url.side_effect = [io.BytesIO(json.dumps({"items": saved}).encode()), io.BytesIO(b'{"items":[null]}')]

        self.assertEqual(read_rows(rows), {row["feature_uuid"]: value for row, value in zip(rows[:25], saved)})
        first, second = [call.args[0] for call in open_url.call_args_list]
        for request in (first, second):
            self.assertEqual(request.get_method(), "GET")
            self.assertIsNone(request.data)
            self.assertEqual(urlsplit(request.full_url).path, "/offline-features")
        self.assertEqual(parse_qs(urlsplit(first.full_url).query),
                         {"feature_key": [row["offline_feature_key"] for row in rows[:25]]})
        self.assertEqual(parse_qs(urlsplit(second.full_url).query),
                         {"event_id": [rows[-1]["silver_event_id"]], "body_version": ["1"],
                          "as_of_at": [as_of_at.isoformat()], "release_id": ["body-v1"]})

    @patch.dict(os.environ, {"FEATURE_STORE_STRICT_BODY_V1": "1", "FEATURE_STORE_URL": "http://features.test",
                             "FEATURE_STORE_TOKEN": "test-token", "FEATURE_STORE_RELEASE_ID": "body-v1"})
    @patch("ml.training.datasets._save_dataset")
    @patch("ml.training.datasets.store", side_effect=AssertionError("Feast fallback was invoked"))
    @patch("ml.training.offline_features.urlopen")
    def test_strict_body_v1_rejects_unavailable_features_before_saving(self, open_url, feast, save):
        received_at = datetime.fromisoformat("2026-12-10T10:30:00.123456+09:00")
        row = {"feature_uuid": "snapshot", "silver_event_id": str(UUID(int=1)), "body_version": 1,
               "received_at": received_at, "as_of_at": received_at, "calculation_sources": "{}"}
        open_url.return_value = io.BytesIO(b'{"items":[null]}')
        with patch.dict(os.environ, {"FEATURE_STORE_URL": ""}):
            with self.assertRaisesRegex(ValueError, "Feature Store URL"):
                finalize_dataset(None, "tenant", "train", [row])
        with self.assertRaisesRegex(ValueError, "recorded feature key"):
            finalize_dataset(None, "tenant", "train", [row])
        open_url.assert_not_called()

        keyed = {**row, "offline_feature_key": str(UUID(int=2))}
        with self.assertRaisesRegex(ValueError, "recorded feature"):
            finalize_dataset(None, "tenant", "train", [keyed])

        open_url.side_effect = HTTPError("http://features.test/offline-features", 503, "Unavailable", {}, None)
        with self.assertRaises(HTTPError) as error:
            finalize_dataset(None, "tenant", "train", [keyed])
        self.assertEqual(error.exception.code, 503)
        feast.assert_not_called()
        save.assert_not_called()

    @patch.dict(os.environ, {"FEATURE_STORE_STRICT_BODY_V1": "1", "FEATURE_STORE_URL": "http://features.test",
                             "FEATURE_STORE_TOKEN": "test-token", "FEATURE_STORE_RELEASE_ID": "body-v1"})
    @patch("ml.training.datasets.store", side_effect=AssertionError("Feast fallback was invoked"))
    @patch("ml.training.offline_features.urlopen")
    def test_strict_body_v1_checks_feature_provenance_and_uses_only_the_recorded_key(self, open_url, feast):
        received_at = datetime.fromisoformat("2026-12-10T10:30:00.123456+09:00")
        key = str(UUID(int=2))
        row = {"feature_uuid": "snapshot", "silver_event_id": str(UUID(int=1)), "body_version": 1,
               "received_at": received_at, "offline_feature_key": key, "calculation_sources": "{}"}
        archived = {"feature_key": key, "event_id": row["silver_event_id"], "body_version": 1, "release_id": "body-v1",
                    "as_of_at": "2026-12-10T01:30:00.123456+00:00", "features": {"body": "archived"}}
        for field, wrong in (("event_id", str(UUID(int=3))), ("body_version", 2), ("release_id", "other"),
                             ("feature_key", str(UUID(int=4))), ("as_of_at", "2026-12-10T01:30:00.123457Z")):
            with self.subTest(field=field):
                open_url.return_value = io.BytesIO(json.dumps({"items": [archived | {field: wrong}]}).encode())
                with self.assertRaises(ValueError):
                    retrieve_features([row.copy()])

        open_url.return_value = io.BytesIO(json.dumps({"items": [archived]}).encode())
        retrieve_features([row])
        self.assertEqual(row["body"], "archived")
        self.assertEqual(json.loads(row["calculation_sources"])["feature_store"]["feature_key"], key)
        for call in open_url.call_args_list:
            self.assertEqual(parse_qs(urlsplit(call.args[0].full_url).query), {"feature_key": [key]})
        feast.assert_not_called()

    @patch.dict(os.environ, {"FEATURE_STORE_STRICT_BODY_V1": "1"})
    def test_strict_preparation_cannot_select_a_prebuilt_training_dataset(self):
        from .workflow import prepare

        args = SimpleNamespace(base_model_uri="models:/baseline/1", model_name="candidate",
                               label_cutoff=None, train_dataset="train-v1")
        connection = Mock()
        with self.assertRaisesRegex(ValueError, "Gold labels with recorded feature keys"):
            prepare(connection, args)
        connection.execute.assert_not_called()

    @patch("ml.training.datasets.s3")
    @patch("ml.training.datasets.read_object")
    def test_snapshot_accepts_expected_file_and_rejects_corruption_or_wrong_count(self, read, client):
        output = io.BytesIO()
        table = pa.Table.from_pylist([{"feature_uuid": "example"}], schema=SCHEMA)
        pq.write_table(table, output)
        contents = output.getvalue()
        dataset = {"snapshot_ref": "s3://training/data.parquet", "sha256": checksum(contents), "row_count": 1}
        read.return_value = contents
        self.assertEqual(load_snapshot(dataset), table.to_pylist())
        read.assert_called_with(client.return_value, {"Bucket": "training", "Key": "data.parquet"})
        with self.assertRaisesRegex(ValueError, "schema or row count mismatch"):
            load_snapshot({**dataset, "row_count": 2})
        read.return_value = contents + b"extra bytes"
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            load_snapshot(dataset)
