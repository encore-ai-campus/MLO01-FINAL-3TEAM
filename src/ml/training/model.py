import json
import math
import tempfile
from pathlib import Path

import mlflow
import torch
from huggingface_hub import ModelCard, snapshot_download
from sklearn.metrics import f1_score
from transformers import AutoConfig, AutoTokenizer, BertModel

from .progress import NO_PROGRESS

from voc_models.features import MODEL_FIELDS, PREPROCESS_VERSION, join_text, numeric_vector
from voc_models.tickets import DOMAIN_TASKS, SENTIMENT_CODES, read_domain_map
from voc_models.voc_multitask_ax import VocMultitaskAX
from voc_models.voc_multitask_bert import VocMultitaskBert

BASE_SOURCE = "klue/bert-base"
BASE_REVISION = "77c8b3d707df785034b4e50f2da5d37be5f0f546"
BASE_FILES = (
    "config.json", "model.safetensors", "special_tokens_map.json",
    "tokenizer.json", "tokenizer_config.json", "vocab.txt", "README.md",
)


def register_base(name):
    client = mlflow.MlflowClient()
    for version in client.search_model_versions(f"name = '{name}'"):
        if version.tags.get("source_revision") == BASE_REVISION:
            client.set_model_version_tag(name, version.version, "voc_training_input", "encoder")
            return version.version
    folder = snapshot_download(BASE_SOURCE, revision=BASE_REVISION, allow_patterns=list(BASE_FILES))
    model, details = BertModel.from_pretrained(
        folder, local_files_only=True, use_safetensors=True, output_loading_info=True,
    )
    if details["missing_keys"] or details["mismatched_keys"]:
        raise ValueError("Base encoder has incomplete weights")
    tokenizer = AutoTokenizer.from_pretrained(folder, local_files_only=True)
    mlflow.set_experiment("voc-pretrained-models")
    with mlflow.start_run(tags={"source_model": BASE_SOURCE, "source_revision": BASE_REVISION}):
        logged = mlflow.transformers.log_model(
            {"model": model, "tokenizer": tokenizer},
            name="encoder", task="feature-extraction", save_pretrained=True,
            model_card=ModelCard.load(Path(folder) / "README.md"),
            pip_requirements=["mlflow==3.6.0", "torch==2.9.1", "transformers==4.57.3"],
        )
        version = mlflow.register_model(logged.model_uri, name, tags={
            "voc_training_input": "encoder", "source_revision": BASE_REVISION,
        })
        return version.version


def label_maps(config):
    task_labels = {"sentiment": {code: index for index, code in enumerate(SENTIMENT_CODES)}}
    reverse_sentiment = {value: code for code, value in SENTIMENT_CODES.items()}
    grouped = {}
    if not config:
        raise ValueError("At least one domain mapping is required")
    for entry in config.values():
        task, categories = entry["task"], entry["categories"]
        if (task not in DOMAIN_TASKS or not categories or
                any(not isinstance(code, str) or not code.strip() for code in categories.values()) or
                len(set(categories.values())) != len(categories)):
            raise ValueError("Each domain requires a category UUID to business code mapping")
        grouped.setdefault(task, set()).update(categories.values())
    for task, labels in sorted(grouped.items()):
        task_labels[task] = {label: index for index, label in enumerate(sorted(labels))}
    domain_map = {}
    for domain, entry in config.items():
        task = entry["task"]
        codes = set(entry["categories"].values())
        domain_map[domain] = {
            "task": task, "labels": {name: name if name in codes else None for name in task_labels[task]},
        }
    return task_labels, reverse_sentiment, domain_map


def checkpoint_label_routes(config, checkpoint_domains):
    routes = {}
    for domain, route in config.items():
        task, labels, _ = checkpoint_domains.get(domain, (None, {}, 0))
        if task != route["task"]:
            raise ValueError("The starting model requires a matching domain map")
        by_category = {}
        for label, category in labels.items():
            by_category.setdefault(category, []).append(label)
        categories = {}
        for category_id, code in route["categories"].items():
            matches = by_category.get(code, ())
            if len(matches) != 1:
                raise ValueError("Each Gold category must identify one starting model label")
            categories[category_id] = matches[0]
        routes[domain] = {"task": task, "categories": categories}
    return routes


def examples(rows, config, task_labels, reverse_sentiment, *, body_only=False):
    result = []
    for row in rows:
        domain = row["domain_uuid"]
        route = config.get(domain)
        if route is None:
            raise ValueError("Missing an approved label map for a dataset domain")
        if (body_only and (row["sentiment_label_uuid"] or row["category_label_uuid"])
                and not (row["body"] or "").strip()):
            raise ValueError("Body-only training requires a body for each labeled ticket")
        if row["sentiment_label_uuid"]:
            code = reverse_sentiment[row["sentiment_value"]]
            result.append((row, "sentiment", task_labels["sentiment"][code]))
        if row["category_label_uuid"]:
            task = route["task"]
            code = route["categories"][row["category_uuid"]]
            result.append((row, task, task_labels[task][code]))
    if not any(task == "sentiment" for _, task, _ in result) or not any(
        task != "sentiment" for _, task, _ in result
    ):
        raise ValueError("Dataset needs at least one label for each prediction kind")
    return result


def batches(items, tokenizer, model, batch_size, indices):
    for start in range(0, len(indices), batch_size):
        batch = [items[index] for index in indices[start:start + batch_size]]
        tags = [task for _, task, _ in batch]
        texts = [join_text(row["title"], row["body"]) if model.uses_customer_features else row["body"]
                 for row, _, _ in batch]
        inputs = tokenizer(texts, max_length=model.max_length, truncation=True, padding=True, return_tensors="pt")
        labels = [label for _, _, label in batch]
        inputs["task_ids"] = torch.tensor([model.task_order.index(task) for task in tags])
        if model.uses_customer_features:
            inputs["customer_features"] = torch.tensor([numeric_vector(row) for row, _, _ in batch], dtype=torch.float32)
        yield inputs, tags, labels


def evaluate(model, tokenizer, items, batch_size, review_counts=None, checkpoint_domains=None):
    expected = {"sentiment": [], "category": []}
    predicted = {"sentiment": [], "category": []}
    model.eval()
    offset = 0
    label_names = {task: {index: code for code, index in labels.items()}
                   for task, labels in model.task_labels.items()}
    with torch.inference_mode():
        for inputs, tasks, labels in batches(items, tokenizer, model, batch_size, list(range(len(items)))):
            predictions = model(**inputs).logits.argmax(dim=-1).tolist()
            for position, (task, actual, prediction) in enumerate(zip(tasks, labels, predictions)):
                kind = "sentiment" if task == "sentiment" else "category"
                row = items[offset + position][0]
                prefix = "" if task == "sentiment" else row["domain_uuid"]
                gold_code, predicted_code = label_names[task][actual], label_names[task][prediction]
                if checkpoint_domains is not None and kind == "category":
                    _, category_codes, _ = checkpoint_domains[prefix]
                    gold_code, predicted_code = category_codes[gold_code], category_codes[predicted_code]
                expected[kind].append(f"{prefix}:{gold_code!r}")
                predicted[kind].append(f"{prefix}:{predicted_code!r}")
                if review_counts is not None:
                    domain = review_counts.setdefault(str(row["domain_uuid"]), {})
                    counts = domain.setdefault(kind, {})
                    gold = counts.setdefault(gold_code, {"n": 0, "tp": 0, "predicted": 0})
                    gold["n"] += 1
                    gold["tp"] += int(gold_code == predicted_code)
                    if predicted_code is not None:
                        counts.setdefault(predicted_code, {"n": 0, "tp": 0, "predicted": 0})["predicted"] += 1
            offset += len(labels)
    return {
        f"{kind}_macro_f1": float(f1_score(expected[kind], predicted[kind], average="macro", zero_division=0))
        for kind in expected
    }


def training_input_schema(body_only):
    if body_only:
        return {"features": ["body"], "preprocess_version": "body-v1"}
    return {"features": list(MODEL_FIELDS), "preprocess_version": PREPROCESS_VERSION}


def load_starting_model(base_uri, company, task_labels):
    name, version = base_uri.removeprefix("models:/").rsplit("/", 1)
    entry = mlflow.MlflowClient().get_model_version(name, version)
    kind = entry.tags.get("voc_training_input")
    if entry.status != "READY":
        raise ValueError("The Registry model version must be ready")
    if kind == "multitask" and entry.tags.get("company_uuid") == company:
        body_only = entry.tags.get("input_features") == "body"
        with tempfile.TemporaryDirectory() as folder:
            artifact = Path(mlflow.artifacts.download_artifacts(artifact_uri=base_uri, dst_path=folder)).resolve()
            flavor = mlflow.models.Model.load(artifact).flavors["python_function"]
            relative = Path(flavor["artifacts"]["checkpoint"]["path"])
            checkpoint = (artifact / relative).resolve()
            if relative.is_absolute() or checkpoint == artifact or not checkpoint.is_relative_to(artifact):
                raise ValueError("Checkpoint must be a subdirectory of the MLflow model artifact")
            inputs = json.loads((checkpoint / "input_features.json").read_text(encoding="utf-8"))
            if inputs != training_input_schema(body_only):
                raise ValueError("The starting model requires a different feature schema")
            config = AutoConfig.from_pretrained(checkpoint, local_files_only=True)
            if body_only and (
                getattr(config, "voc_uses_customer_features", False)
                or (config.model_type, config.architectures) not in (
                    ("bert", ["VocMultitaskBert"]), ("modernbert", ["VocMultitaskAX"]),
                )
            ):
                raise ValueError("The starting model must support body-only training")
            if body_only and config.model_type == "modernbert":
                model = VocMultitaskAX(checkpoint, config)
            else:
                model, details = VocMultitaskBert.from_pretrained(
                    checkpoint, config=config, local_files_only=True, use_safetensors=True, output_loading_info=True,
                )
                if details["missing_keys"] or details["mismatched_keys"]:
                    raise ValueError("The starting model does not contain all trained weights")
            if not body_only and (not model.uses_customer_features or model.task_labels != task_labels):
                raise ValueError("The starting model requires the same features and label mapping")
            if set(model.task_labels["sentiment"]) != set(SENTIMENT_CODES):
                raise ValueError("The starting model requires the existing three sentiment labels")
            tokenizer = AutoTokenizer.from_pretrained(checkpoint, local_files_only=True)
            domains = read_domain_map(checkpoint / "domains.json", model.task_labels) if body_only else None
        return model, tokenizer, domains
    if kind != "encoder" or entry.tags.get("source_revision") != BASE_REVISION:
        raise ValueError("The Registry version is not an approved starting model for this company")
    with tempfile.TemporaryDirectory() as folder:
        components = mlflow.transformers.load_model(base_uri, dst_path=folder, return_type="components")
        components["model"].save_pretrained(folder, safe_serialization=True)
        model = VocMultitaskBert.from_base_pretrained(folder, task_labels, uses_customer_features=True)
    return model, components["tokenizer"], None


def fit(base_uri, company, train_rows, evaluation_rows, config, output, *, epochs, batch_size, learning_rate, max_steps,
        progress=NO_PROGRESS, review_counts=None):
    if epochs < 1 or batch_size < 1 or not math.isfinite(learning_rate) or learning_rate <= 0 or max_steps < 0:
        raise ValueError("Invalid training parameters")
    torch.manual_seed(42)
    task_labels, reverse_sentiment, domain_map = label_maps(config)
    with progress.stage("model_load"):
        model, tokenizer, checkpoint_domains = load_starting_model(base_uri, company, task_labels)
        body_only = not model.uses_customer_features
        if not body_only and any("feature_store" in json.loads(row.get("calculation_sources") or "{}")
                                 for row in (*train_rows, *evaluation_rows)):
            raise ValueError("The current Feature Store release requires a body-only model")
        if body_only:
            config = checkpoint_label_routes(config, checkpoint_domains)
            task_labels = model.task_labels
            domain_map = {domain: {"task": task, "labels": labels, "min_score": score}
                          for domain, (task, labels, score) in checkpoint_domains.items()}
        train = examples(train_rows, config, task_labels, reverse_sentiment, body_only=body_only)
        validation = examples(evaluation_rows, config, task_labels, reverse_sentiment, body_only=body_only)

    with progress.stage("training"):
        optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate)
        steps = 0
        model.train()
        for _ in range(epochs):
            for inputs, _, labels in batches(train, tokenizer, model, batch_size, torch.randperm(len(train)).tolist()):
                optimizer.zero_grad(set_to_none=True)
                loss = model(**inputs, labels=torch.tensor(labels)).loss
                if not torch.isfinite(loss):
                    raise RuntimeError("Training loss is not finite")
                loss.backward()
                optimizer.step()
                steps += 1
                if max_steps and steps >= max_steps:
                    break
            if max_steps and steps >= max_steps:
                break
        del optimizer
    with progress.stage("evaluation"):
        metrics = evaluate(model, tokenizer, validation, batch_size, review_counts, checkpoint_domains)
    model.save_pretrained(output)
    tokenizer.save_pretrained(output)
    (output / "domains.json").write_text(json.dumps(domain_map, ensure_ascii=False), encoding="utf-8")
    (output / "input_features.json").write_text(json.dumps(training_input_schema(body_only)), encoding="utf-8")
    return metrics
