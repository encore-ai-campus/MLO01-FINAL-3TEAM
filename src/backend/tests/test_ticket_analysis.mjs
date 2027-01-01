import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {runInNewContext} from 'node:vm';

const source = readFileSync(new URL('../apps/assignment/static/assignment/ticket-analysis.js', import.meta.url), 'utf8');

function setup() {
  const field = () => ({
    value: '', dataset: {}, selectedOptions: [{dataset: {}}],
    addEventListener(event, handler) { this[event] = handler; },
    setCustomValidity(message) { this.error = message; },
  });
  const category = field(), team = field(), expected = field(), reason = field(), urgency = field();
  team.dataset.current = 'original';
  const hint = {dataset: {active: '1'}}, submit = {};
  const form = {
    dataset: {resolving: '0'},
    elements: {category_id: category, team_id: team, expected_team: expected, reason, is_urgent: urgency},
    querySelector(key) {
      if (key === '#analysis-team-help') return hint;
      return key.startsWith('button') ? submit : {};
    },
  };
  runInNewContext(source, {document: {querySelector: () => form}});
  function choose(value, route = '') {
    category.value = value;
    category.selectedOptions[0].dataset.team = route;
    category.change();
  }
  return {choose, team, expected, reason, urgency, hint, submit};
}

test('linked category suggests its team, allows keeping the owner, and clears old choices', () => {
  const {choose, team, expected, hint, submit} = setup();
  choose('general', 'support');
  assert.equal(team.value, 'support');
  assert.equal(expected.value, 'support');
  assert.match(submit.textContent, /이관/);
  team.value = '';
  team.change();
  assert.equal(expected.value, 'support');
  assert.match(hint.textContent, /유지/);
  choose('mapped', 'original');
  assert.equal(team.value, '');
  choose('unmapped');
  assert.equal(expected.value, '');
  assert.equal(team.value, '');
  assert.equal(team.disabled, false);
  assert.match(hint.textContent, /연결된 부서가 없습니다/);
});

test('only explicit other clears the team and requires a reason even without urgency', () => {
  const {choose, team, reason, urgency} = setup();
  choose('general', 'support');
  choose('other');
  assert.equal(team.disabled, true);
  assert.equal(team.value, '');
  reason.value = '  ';
  reason.input();
  assert.ok(reason.required && reason.error);
  choose('unmapped');
  assert.equal(reason.required, false);
  assert.equal(reason.error, '');
  assert.equal(team.disabled, false);
  urgency.value = 'yes';
  urgency.change();
  assert.equal(reason.required, true);
});
