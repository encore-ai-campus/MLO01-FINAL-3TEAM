(() => {
  const panel = document.querySelector("[data-channels]");
  const alert = panel.querySelector("[role=alert]");
  const cards = [...panel.querySelectorAll("[data-id]")];
  const pipeline = panel.querySelector("[data-pipeline]");
  const unavailable = panel.querySelector("[data-unavailable]");
  const count = pipeline.querySelector("[data-active-count]");
  const streams = new Map([...pipeline.querySelectorAll("[data-stream]")].map(el => [el.dataset.stream, el]));
  const saving = new Set();
  let generation = 0;
  let polling = false;

  async function refresh(input) {
    if (!input && (saving.size || polling)) return;
    if (!input) polling = true;
    if (input) saving.add(input);
    let request = ++generation;
    const switches = cards.map(card => card.querySelector("input[type=checkbox]"));
    try {
      if (input) {
        input.disabled = true;
        const body = new FormData(input.form);
        body.set("enabled", String(input.checked));
        body.set("revision", input.closest("[data-id]").dataset.revision);
        const saved = await fetch(input.form.action, {method: "POST", body, signal: AbortSignal.timeout(10000)});
        if (!saved.ok) throw new Error();
        await saved.json();
        request = ++generation;
      }
      const response = await fetch(panel.dataset.channels, {signal: AbortSignal.timeout(10000)});
      if (!response.ok) throw new Error();
      const {channels} = await response.json();
      if (request !== generation) return;
      const byId = new Map(channels.map(row => [String(row.id), row]));
      if (channels.length !== cards.length || cards.some(card => !byId.has(card.dataset.id))) {
        location.reload();
        return;
      }
      const enabled = String(channels.filter(row => row.enabled).length);
      if (count.textContent !== enabled) count.textContent = enabled;
      cards.forEach((card, i) => {
        const row = byId.get(card.dataset.id);
        const stream = streams.get(card.dataset.id);
        stream.dataset.status = row.state;
        stream.querySelector("[data-link-state]").textContent = row.connection_label;
        stream.querySelector("[data-capture-state]").textContent = row.collection_label;
        stream.querySelector("[data-last-success]").textContent = row.success;
        if (switches[i] !== input && saving.has(switches[i])) return;
        switches[i].checked = row.enabled;
        switches[i].disabled = !row.enabled && row.state === "offline";
        card.dataset.revision = row.revision;
        card.dataset.status = row.state;
        card.querySelector("[data-state]").textContent = row.label;
        card.querySelector("[data-success]").textContent = row.success;
      });
      pipeline.hidden = false;
      unavailable.hidden = true;
      alert.hidden = true;
    } catch {
      if (request !== generation) return;
      pipeline.hidden = true;
      unavailable.hidden = false;
      if (input) {
        input.checked = !input.checked;
        input.disabled = false;
      }
      alert.textContent = "채널 설정과 상태를 확인할 수 없습니다. 잠시 후 다시 확인하세요.";
      alert.hidden = false;
    } finally {
      if (!input) polling = false;
      if (input) {
        saving.delete(input);
        if (request !== generation && !saving.size) refresh();
      }
    }
  }

  panel.addEventListener("change", event => refresh(event.target));
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  setInterval(() => { if (!document.hidden) refresh(); }, 3000);
})();
