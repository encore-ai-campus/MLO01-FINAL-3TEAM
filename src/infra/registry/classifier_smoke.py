"""Offline, temporary random checkpoint for API wiring only. No accuracy claim."""
import json
import os
from pathlib import Path

import torch
from transformers import BertConfig, BertTokenizerFast

import server
from voc_models.voc_multitask_bert import VocMultitaskBert

torch.set_num_threads(1)
domain = "00000000-0000-4000-8000-000000000001"
root = Path(os.environ["MODEL_PATH"])
mapping = Path(os.environ["MODEL_DOMAIN_MAP"])
vocab = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "delivery"]
(root / "vocab.txt").write_text("\n".join(vocab) + "\n")
BertTokenizerFast(vocab_file=str(root / "vocab.txt")).save_pretrained(root)
config = BertConfig(vocab_size=len(vocab), hidden_size=16, num_hidden_layers=1,
                    num_attention_heads=2, intermediate_size=32)
config.voc_task_labels = {"sentiment": {"negative": 0, "neutral": 1, "positive": 2},
                          "commerce": {"delivery": 0}}
config.voc_task_order = list(config.voc_task_labels)
VocMultitaskBert(config).save_pretrained(root)
mapping.write_text(json.dumps({domain: {"task":"commerce", "labels":{"delivery":"delivery"}}}))
predict = server._load_predictor()
assert predict("category", domain, "delivery")["label"] == "delivery"
assert predict("sentiment", domain, "delivery")["label"] in server.SENTIMENT_LABELS
print("Offline category and sentiment inference passed")
