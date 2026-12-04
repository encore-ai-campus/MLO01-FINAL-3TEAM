import torch
from torch.nn import functional as F
from transformers.modeling_outputs import SequenceClassifierOutput


def classify_tasks(encoded, heads, task_order, *, task, task_ids, labels, loss_weights=None):
    if (task is None) == (task_ids is None):
        raise ValueError("배치의 작업 이름 또는 행별 작업 번호를 지정해야 합니다.")
    if task is not None:
        if task not in heads:
            raise ValueError(f"지원하지 않는 분류 작업입니다. {task}")
        logits = heads[task](encoded)
    else:
        if task_ids.shape != (len(encoded),) or task_ids.dtype != torch.long:
            raise ValueError("작업 번호는 입력 행마다 정수 한 개가 필요합니다.")
        max_labels = max(head.out_features for head in heads.values())
        outputs = []
        for name in task_order:
            scores = heads[name](encoded)
            outputs.append(F.pad(scores, (0, max_labels - scores.shape[-1]), value=torch.finfo(scores.dtype).min))
        selection = task_ids.reshape(1, -1, 1).expand(1, -1, max_labels)
        logits = torch.stack(outputs).gather(0, selection).squeeze(0)

    loss = None
    if labels is not None:
        losses = F.cross_entropy(logits, labels, reduction="none")
        if loss_weights is not None:
            if loss_weights.shape != losses.shape:
                raise ValueError("손실 가중치는 입력 행마다 하나씩 필요합니다.")
            losses = losses * loss_weights
        loss = losses.mean()
    return SequenceClassifierOutput(loss=loss, logits=logits)
