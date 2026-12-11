import { renderLatestDeployment } from "./canary-latest-deployment.mjs?v=3";

const root = document.querySelector("[data-canary-settings]");
const policyForm = root.querySelector("[data-policy-form]");
const modelForm = root.querySelector("[data-model-form]");
const abortButton = modelForm.querySelector("[data-abort-url]");
const appliedPolicy = policyForm.querySelector("[data-applied-policy]");
const appliedPending = policyForm.querySelector("[data-applied-pending]");
const stages = root.querySelector("[data-stages]");
const stageTemplate = root.querySelector("[data-stage-template]");
const addStage = root.querySelector("[data-add-stage]");
const choices = [...modelForm.querySelectorAll('input[name="uri"]')];
const tabs = [...root.querySelectorAll('[role="tab"]')];
const messages = { policy: "", model: "" };
let state = JSON.parse(document.getElementById("canary-snapshot").textContent);
let displayedPolicy;
let policyDirty = false;
let submitting = false;
let refreshing = false;
let requestEpoch = 0;

function selectTab(tab) {
  for (const item of tabs) {
    const selected = item === tab;
    item.setAttribute("aria-selected", selected);
    item.tabIndex = selected ? 0 : -1;
    document.getElementById(item.getAttribute("aria-controls")).hidden = !selected;
  }
}

for (const [index, tab] of tabs.entries()) {
  tab.addEventListener("click", () => selectTab(tab));
  tab.addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    const next = event.key === "Home" ? tabs[0] : event.key === "End" ? tabs.at(-1)
      : tabs[(index + (event.key === "ArrowLeft" ? -1 : 1) + tabs.length) % tabs.length];
    event.preventDefault();
    selectTab(next);
    next.focus();
  });
}
selectTab(tabs.find((tab) => tab.getAttribute("aria-selected") === "true"));

function labelStages() {
  for (const [index, row] of [...stages.children].entries()) {
    const number = index + 1;
    row.querySelector("[data-stage-number]").textContent = number;
    row.querySelector("[data-weight]").setAttribute("aria-label", number + "단계 Canary 비율 (%)");
    row.querySelector("[data-wait]").setAttribute("aria-label", number + "단계 관찰 시간 (초)");
    row.querySelector("[data-checks]").setAttribute("aria-label", number + "단계 검사 횟수");
    const remove = row.querySelector("[data-remove-stage]");
    remove.setAttribute("aria-label", number + "단계 삭제");
    remove.disabled = stages.children.length === 1;
  }
  addStage.disabled = stages.children.length === 99;
}

function stage(weight, wait, checks = 3) {
  const row = stageTemplate.content.firstElementChild.cloneNode(true);
  row.querySelector("[data-weight]").value = weight;
  row.querySelector("[data-wait]").value = wait;
  row.querySelector("[data-checks]").value = checks;
  row.querySelector("[data-remove-stage]").addEventListener("click", () => {
    const next = row.nextElementSibling || row.previousElementSibling;
    row.remove();
    labelStages();
    markPolicyDirty();
    next?.querySelector("[data-weight]").focus();
  });
  return row;
}

function renderPolicy(policy) {
  const signature = JSON.stringify(policy);
  if (signature === displayedPolicy) return;
  stages.replaceChildren(...policy.steps.map(({ weight, waitSeconds, checkCount }) => stage(weight, waitSeconds, checkCount)));
  for (const field of policyForm.querySelectorAll("[data-criterion]")) {
    field.value = policy[field.dataset.criterion];
  }
  displayedPolicy = signature;
  labelStages();
}

function renderAppliedPolicy(policy) {
  if (!appliedPolicy) return;
  appliedPolicy.hidden = !policy;
  appliedPending.hidden = Boolean(policy);
  if (!policy) return;
  appliedPolicy.querySelector("[data-applied-steps]").textContent = policy.steps
    .map(({ weight, waitSeconds, checkCount }) => `${weight}% (${waitSeconds}초 × ${checkCount}회)`).join(" → ");
  for (const field of appliedPolicy.querySelectorAll("[data-applied-value]")) {
    field.textContent = policy[field.dataset.appliedValue];
  }
}

function markPolicyDirty() {
  policyDirty = true;
  messages.policy = "";
  renderProgress(policyForm, state.policy_progress, "");
}

policyForm.addEventListener("input", markPolicyDirty);
for (const field of policyForm.querySelectorAll("[data-decimal-step]")) {
  const adjust = (direction) => {
    const next = Number(((field.valueAsNumber || 0) + direction * 0.1).toPrecision(15));
    const allowsZero = field.dataset.criterion === "httpErrorPercent";
    if (next < 0 || (!allowsZero && next === 0) || (field.max && next > Number(field.max))) return;
    field.value = next;
    markPolicyDirty();
  };
  for (const button of field.parentElement.querySelectorAll("[data-direction]")) {
    button.addEventListener("click", () => adjust(Number(button.dataset.direction)));
  }
  field.addEventListener("keydown", (event) => {
    if (!["ArrowUp", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    adjust(event.key === "ArrowUp" ? 1 : -1);
  });
}
addStage.addEventListener("click", () => {
  const row = stage("", 330);
  stages.append(row);
  labelStages();
  markPolicyDirty();
  row.querySelector("[data-weight]").focus();
});

function readPolicy() {
  const values = {
    steps: [...stages.children].map((row) => ({
      weight: row.querySelector("[data-weight]").valueAsNumber,
      waitSeconds: row.querySelector("[data-wait]").valueAsNumber,
      checkCount: row.querySelector("[data-checks]").valueAsNumber,
    })),
  };
  for (const field of policyForm.querySelectorAll("[data-criterion]")) {
    values[field.dataset.criterion] = field.valueAsNumber;
  }
  return values;
}

function renderProgress(form, progress, error) {
  for (const [index, row] of [...form.querySelectorAll("[data-progress] li")].entries()) {
    const active = index + 1 === progress.step;
    if (active) row.setAttribute("aria-current", "step");
    else row.removeAttribute("aria-current");
    row.toggleAttribute("data-done", index + 1 < progress.step || progress.step === 3);
    row.toggleAttribute("data-failed", active && progress.failed);
  }
  const message = form.querySelector("[data-message]");
  const text = error || progress.message;
  if (message.textContent !== text) message.textContent = text;
  message.toggleAttribute("data-failed", progress.failed || Boolean(error));
}

function render() {
  renderAppliedPolicy(state.applied_policy);
  if (!policyDirty) renderPolicy(state.policy);
  for (const radio of choices) {
    const isStable = radio.value === state.stable_uri;
    const role = isStable ? "Stable" : radio.value === state.canary_uri ? "Canary" : "";
    const badge = radio.parentElement.querySelector("[data-model-role]");
    if (badge) {
      badge.textContent = role;
      badge.dataset.modelRole = role.toLowerCase();
      badge.hidden = !role;
    }
    radio.disabled = radio.dataset.eligible !== "true" || isStable ||
      !state.model_storage_ready || (radio.dataset.features === "true" && !state.feature_store_ready);
  }
  const selected = choices.find((radio) => radio.checked);
  modelForm.querySelector("[data-stable-model]").textContent = state.stable || "—";
  modelForm.querySelector("[data-stable-badge]").hidden = !state.stable;
  modelForm.querySelector("[data-current-model]").textContent = state.canary || "—";
  modelForm.querySelector("[data-selected-model]").textContent = selected?.dataset.label || "—";
  const lock = root.querySelector("[data-lock]");
  const hint = state.lock_message || (choices.length && !state.model_storage_ready ? "모델을 적용하려면 MLflow 모델 로딩 설정이 필요합니다." : "");
  if (lock.textContent !== hint) lock.textContent = hint;
  policyForm.querySelector('button[type="submit"]').disabled = submitting || !state.can_save_policy;
  modelForm.querySelector('button[type="submit"]').disabled = submitting || !state.can_save_model || !selected || selected.disabled;
  abortButton.disabled = submitting || !state.abort_target;
  renderProgress(policyForm, state.policy_progress, messages.policy);
  renderLatestDeployment(modelForm, state.latest_deployment, state.model_progress);
  const message = modelForm.querySelector("[data-message]");
  message.textContent = messages.model;
  message.toggleAttribute("data-failed", Boolean(messages.model));
}

modelForm.addEventListener("change", () => {
  messages.model = "";
  render();
});

async function json(url, options) {
  const response = await fetch(url, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail?.message || "배포 서버에서 요청 결과를 확인할 수 없습니다.");
  return body;
}

async function refresh() {
  if (refreshing || submitting || document.hidden) return;
  refreshing = true;
  const epoch = requestEpoch;
  try {
    const updated = await json(root.dataset.statusUrl);
    if (epoch === requestEpoch) {
      state = updated;
      render();
    }
  } catch (error) {
    if (epoch === requestEpoch) {
      state = { ...state, can_save_policy: false, can_save_model: false, abort_target: null, lock_message: error.message };
      render();
    }
  } finally {
    refreshing = false;
  }
}

async function save(form, kind, data, url = form.action) {
  if (submitting) return;
  submitting = true;
  requestEpoch++;
  messages[kind] = "";
  render();
  try {
    const progress = await json(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": form.elements.csrfmiddlewaretoken.value },
      body: JSON.stringify(data),
    });
    state[kind + "_progress"] = progress;
    if (progress.step < 3) {
      state.can_save_policy = false;
      state.can_save_model = false;
    }
    if (kind === "policy") policyDirty = false;
    if (url === abortButton.dataset.abortUrl) {
      state.abort_target = null;
      if (state.latest_deployment) state.latest_deployment = {
        ...state.latest_deployment, state: "rolling_back", reason: "운영자 배포 중단", recovery: [false, false, false],
      };
    } else if (kind === "model") {
      state.latest_deployment = {state: "syncing", stable: state.stable,
        candidate: choices.find((radio) => radio.value === data.uri)?.dataset.label, stages: []};
    }
  } catch (error) {
    messages[kind] = error.message;
  } finally {
    submitting = false;
    render();
    refresh();
  }
}

policyForm.addEventListener("submit", (event) => {
  event.preventDefault();
  save(policyForm, "policy", readPolicy());
});
modelForm.addEventListener("submit", (event) => {
  event.preventDefault();
  save(modelForm, "model", { uri: choices.find((radio) => radio.checked)?.value });
});
abortButton.addEventListener("click", () => {
  if (!state.abort_target || !window.confirm("이번 배포를 중단하고 기존 Stable로 돌아갈까요?")) return;
  save(modelForm, "model", state.abort_target, abortButton.dataset.abortUrl);
});
const currentChoice = choices.find((radio) => radio.value === state.requested_uri);
if (currentChoice) currentChoice.checked = true;
render();
window.setInterval(refresh, 5000);
