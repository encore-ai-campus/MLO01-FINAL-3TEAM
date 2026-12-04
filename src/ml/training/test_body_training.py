from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from .model import batches, checkpoint_label_routes, examples


class BodyTrainingTests(TestCase):
    def test_body_batches_only_tokenize_the_inquiry_body(self):
        row = {"body": "배송이 늦어요", "title": "제목", "unresolved_count": -1}
        model = SimpleNamespace(uses_customer_features=False, max_length=128, task_order=("sentiment",))
        tokenizer = Mock(return_value={})

        inputs, tasks, labels = next(batches([(row, "sentiment", 0)], tokenizer, model, 1, [0]))

        tokenizer.assert_called_once_with(
            [row["body"]], max_length=128, truncation=True, padding=True, return_tensors="pt",
        )
        self.assertNotIn("customer_features", inputs)
        self.assertEqual((tasks, labels), (["sentiment"], [0]))

    def test_body_training_uses_existing_label_ids_and_requires_labeled_body_text(self):
        config = {"domain": {"task": "commerce", "categories": {"category": "delivery"}}}
        mapping = {"domain": ("commerce", {"delivery_delay": "delivery", "other": None}, 0)}
        routes = checkpoint_label_routes(config, mapping)
        row = {
            "domain_uuid": "domain", "body": "배송이 늦어요", "category_uuid": "category",
            "sentiment_label_uuid": "gold-s", "sentiment_value": "부정", "category_label_uuid": "gold-c",
        }
        labels = {"commerce": {"other": 0, "delivery_delay": 1}, "sentiment": {"negative": 0}}

        items = examples([row], routes, labels, {"부정": "negative"}, body_only=True)
        self.assertEqual([(task, value) for _, task, value in items], [("sentiment", 0), ("commerce", 1)])
        with self.assertRaisesRegex(ValueError, "requires a body"):
            examples([row | {"body": ""}], routes, labels, {"부정": "negative"}, body_only=True)
        mapping["domain"][1]["other"] = "delivery"
        with self.assertRaisesRegex(ValueError, "one starting model label"):
            checkpoint_label_routes(config, mapping)
