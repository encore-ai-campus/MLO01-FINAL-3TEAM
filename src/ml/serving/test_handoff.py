import unittest
from importlib.util import find_spec
from types import SimpleNamespace

from voc_models.tickets import handoff_scores


class HandoffTest(unittest.TestCase):
    @unittest.skipUnless(find_spec("torch"), "requires the local inference runtime")
    def test_complete_input_weighted_by_content(self):
        import torch
        from tokenizers import Tokenizer, models, pre_tokenizers
        from transformers import PreTrainedTokenizerFast

        raw = Tokenizer(models.WordLevel({"[UNK]": 0, "[PAD]": 1, "가": 2, "끝": 3}, unk_token="[UNK]"))
        raw.pre_tokenizer = pre_tokenizers.Whitespace()
        tokenizer = PreTrainedTokenizerFast(tokenizer_object=raw, pad_token="[PAD]", unk_token="[UNK]")
        tokens = []
        batches = []

        def model(input_ids, attention_mask, **kwargs):
            batches.append(len(input_ids))
            self.assertEqual(tuple(kwargs["customer_features"].shape), (len(input_ids), 4))
            logits = []
            for row, mask in zip(input_ids, attention_mask):
                ids = row[mask.bool()].tolist()
                tokens.extend(ids)
                logits.append([0., 8.] if 3 in ids else [8., 0.])
            return SimpleNamespace(logits=torch.tensor(logits))

        model.max_length = 256
        scores = handoff_scores(tokenizer, model, "가 " * 8300 + "끝", "commerce", torch.ones(1, 4))
        self.assertEqual(batches, [4] * 8 + [1])
        self.assertEqual(tokens, [2]*8300 + [3])
        self.assertAlmostEqual(scores.sum().item(), 1., places=5)
        self.assertAlmostEqual(scores[1].item(), (8301 % 256)/8301, delta=.001)
