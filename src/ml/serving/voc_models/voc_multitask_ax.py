from torch import nn
from safetensors.torch import load_model, save_model
from transformers import ModernBertModel

from .task_heads import classify_tasks


class VocMultitaskAX(nn.Module):
    """A.X encoder with CLS-pooled task heads."""
    uses_customer_features = False

    def __init__(self, path, config):
        super().__init__()
        if config.architectures != ["VocMultitaskAX"] or getattr(config, "voc_uses_customer_features", False):
            raise ValueError("Unsupported A.X checkpoint")
        config.reference_compile = False
        config._attn_implementation = "sdpa"
        self.config = config
        self.model = ModernBertModel(config)
        self.task_labels = config.voc_task_labels
        self.task_order = tuple(getattr(config, "voc_task_order", self.task_labels))
        if len(self.task_order) != len(self.task_labels) or set(self.task_order) != self.task_labels.keys():
            raise ValueError("A.X task order does not match its classification labels")
        self.max_length = config.voc_max_length
        self.id_to_label = {task: {i: label for label, i in labels.items()} for task, labels in self.task_labels.items()}
        self.heads = nn.ModuleDict({task: nn.Linear(config.hidden_size, len(labels))
                                   for task, labels in self.task_labels.items()})
        load_model(self, str(path / "model.safetensors"), strict=True)

    def forward(self, input_ids, attention_mask, task=None, customer_features=None, token_type_ids=None,
                *, task_ids=None, labels=None):
        hidden = self.model(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state
        return classify_tasks(hidden[:, 0], self.heads, self.task_order, task=task, task_ids=task_ids, labels=labels)

    def save_pretrained(self, path):
        self.config.save_pretrained(path)
        save_model(self, str(path / "model.safetensors"))
