(() => {
  const panel = document.querySelector('[data-pdf-import]');
  const bar = panel.querySelector('progress');
  const offline = panel.querySelector('[data-offline]');
  async function poll() {
    try {
      const response = await fetch(location.href, {
        headers: {Accept: 'application/json'}, cache: 'no-store', signal: AbortSignal.timeout(10000),
      });
      // A new password confirmation may be required after a long import.
      if (response.redirected || [401, 403, 404].includes(response.status)) {
        location.reload();
        return;
      }
      if (!response.ok) throw new Error('Status unavailable');
      const job = await response.json();
      offline.hidden = true;
      panel.querySelector('[data-phase]').textContent = job.label;
      if (job.total_pages) {
        bar.value = job.percent;
        panel.querySelector('[data-count]').textContent =
          `${job.processed_pages} / ${job.total_pages}쪽 · ${job.percent}%`;
      } else {
        bar.removeAttribute('value');
        panel.querySelector('[data-count]').textContent = '';
      }
      if (job.state === 'completed' || job.state === 'failed') {
        location.reload();
        return;
      }
    } catch {
      offline.hidden = false;
    }
    setTimeout(poll, offline.hidden ? 1000 : 4000);
  }
  setTimeout(poll, 750);
})();
