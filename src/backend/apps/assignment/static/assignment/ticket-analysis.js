(() => {
  const form = document.querySelector('.ticket-analysis-form');
  if (!form) return;
  const {category_id: category, team_id: team, expected_team: expected, reason, is_urgent: urgency} = form.elements;
  const help = form.querySelector('#analysis-team-help');
  const label = form.querySelector('#analysis-reason-label');
  const submit = form.querySelector('button[type="submit"]');
  const resolving = form.dataset.resolving === '1';
  const active = help.dataset.active === '1';
  const current = team.dataset.current;
  const other = () => category.value === 'other';
  function updateReason() {
    reason.required = other() || Boolean(urgency?.value);
    label.textContent = other() ? '기타 문의로 보내는 사유 (필수)' :
      reason.required ? '변경·검수 사유 (필수)' : '변경 사유 (선택)';
    reason.setCustomValidity(reason.required && !reason.value.trim() ? '사유를 입력하세요.' : '');
  }
  function updateHint() {
    const manual = category.value && !expected.value;
    const next = team.selectedOptions[0]?.textContent;
    let message = '';
    submit.textContent = '변경 사항 저장';
    if (other()) {
      message = '기존 담당자와 부서를 해제하고 관리자 검토를 기다립니다. 자동 배정하지 않습니다.';
      submit.textContent = '기타 문의로 보내기';
    } else if (team.value) {
      message = (team.value === expected.value ? '카테고리에 연결된 부서입니다. ' : '이 티켓에만 적용합니다. ') +
        (active ? next + ' 대기열로 옮겨 자동 배정을 시도합니다.' : '기존 상담사 배정을 해제합니다.');
      if (active) submit.textContent = '저장하고 부서로 이관';
    } else if (resolving) {
      message = '재분류할 카테고리와 담당 부서를 선택하세요.';
    } else {
      message = (manual ? '이 카테고리에 연결된 부서가 없습니다. ' : '') +
        '현재 배정을 유지합니다. 다른 부서를 선택하면 기존 상담사 배정이 해제됩니다.';
    }
    help.textContent = message;
  }
  function updateCategory() {
    expected.value = category.selectedOptions[0]?.dataset.team || '';
    team.disabled = other();
    team.value = expected.value === current ? '' : expected.value;
    updateHint();
    updateReason();
  }
  category.addEventListener('change', updateCategory);
  team.addEventListener('change', updateHint);
  urgency?.addEventListener('change', updateReason);
  reason.addEventListener('input', updateReason);
  updateCategory();
})();
