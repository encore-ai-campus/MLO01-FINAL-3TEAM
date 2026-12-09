import io
import json
import os
from unittest import TestCase
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from .datasets import SCHEMA, checksum, exclude_evaluation, load_snapshot, retrieve_features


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
    @patch("ml.training.offline_features.read_rows")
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
