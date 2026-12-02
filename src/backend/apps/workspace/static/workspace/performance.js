const workPerformance = document.querySelector('[data-performance-url]');
if (workPerformance && !workPerformance.closest('[hidden]')) {
  const status = workPerformance.querySelector('[data-performance-status]');
  const chart = workPerformance.querySelector('[data-performance-chart]');
  const axis = workPerformance.querySelector('[data-performance-axis]');
  const today = workPerformance.dataset.today;
  const month = today.slice(0, 7);
  const lastDay = new Date(Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5)), 0)).getUTCDate();
  workPerformance.querySelector('.home-performance-month').textContent = month.replace('-', '.');

  (async () => {
    try {
      const response = await fetch(workPerformance.dataset.performanceUrl);
      if (!response.ok) throw new Error();
      const {counts} = await response.json();
      const labels = [];
      const peak = Math.max(1, ...Object.values(counts));
      for (let day = 1; day <= lastDay; day++) {
        const key = `${month}-${String(day).padStart(2, '0')}`;
        const count = counts[key] ?? 0;
        const bar = document.createElement('span');
        bar.style.height = `${count * 100 / peak}%`;
        bar.classList.toggle('is-today', key === today);
        if (key <= today) {
          bar.title = `${day}일 · ${count}건`;
          labels.push(bar.title);
        }
        chart.append(bar);
      }
      chart.setAttribute('aria-label', `일별 처리 건수. ${labels.join(', ')}`);
      for (const day of [1, 15, lastDay]) {
        const label = document.createElement('span');
        label.textContent = `${day}일`;
        axis.append(label);
      }
      status.textContent = Object.values(counts).some(Boolean) ? '' : '이번 달 처리 기록이 없습니다.';
    } catch {
      status.textContent = '실적을 불러오지 못했습니다.';
    }
  })();
}
