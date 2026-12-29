(function () {
  'use strict';
  const base = location.protocol === 'file:' ? 'http://127.0.0.1:8010' : '';
  const root = document.querySelector('#review-workspace');
  const statuses = { not_started: 'Not started', in_progress: 'In progress', blocked: 'Blocked', on_hold: 'On hold', done: 'Done' };
  const goalStatuses = { on_track: 'On track', at_risk: 'At risk', achieved: 'Achieved' };
  let password = '', engineer = '', workload = {}, publicTasks = [], state = null, generation = 0, busy = false;
  let editingTask = null, editingGoal = null, dirty = false;
  const drafts = new Map();
  const byId = id => document.getElementById(id);
  const escape = value => String(value ?? '').replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
  const today = () => new Date().toLocaleDateString('en-CA');
  const options = (values, selected) => Object.entries(values).map(([value, label]) => `<option value="${escape(value)}"${value === selected ? ' selected' : ''}>${escape(label)}</option>`).join('');
  const tasks = () => state?.tasks || publicTasks.map((task, index) => ({ ...task, id: `public-${index}`, owner: engineer, status: statuses[task.status] ? task.status : /^(complete|done|y)$/i.test(task.status) ? 'done' : 'in_progress', milestones: [] }));
  const safeLink = value => {
    try { const url = new URL(value); if (['http:', 'https:'].includes(url.protocol)) return `<a href="${escape(url.href)}" target="_blank" rel="noopener noreferrer">${escape(value)}</a>`; } catch (_) { }
    return escape(value);
  };
  function message(value, error = false) {
    byId('review-message').textContent = value;
    byId('review-message').classList.toggle('error', error);
  }
  function setBusy(value) {
    busy = value;
    root.querySelectorAll('[data-write]').forEach(control => { control.disabled = value || !state || (control.dataset.write === 'excel' && !state.writeback_available); });
    root.querySelectorAll('[data-status]').forEach(control => { control.disabled = value || !state?.writeback_available; });
    byId('task-save').disabled = value || !state?.writeback_available;
    byId('goal-save').disabled = value || !state;
    byId('review-save').disabled = value || !state;
  }
  async function request(path, data) {
    const response = await fetch(`${base}/api/engineer-review${path}`, {
      cache: 'no-store', headers: { Authorization: `Bearer ${password}`, ...(data ? { 'Content-Type': 'application/json' } : {}) },
      ...(data ? { method: 'POST', body: JSON.stringify(data) } : {}),
    });
    const payload = await response.json().catch(() => ({ message: 'Review API unavailable. Restart the dashboard service with the updated code.' }));
    if (!response.ok) {
      const error = new Error(payload.message || `HTTP ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return payload;
  }
  async function load() {
    if (!password || !engineer) return;
    const expected = ++generation, name = engineer;
    setBusy(true); message('Loading review records...');
    try {
      const result = await request(`?engineer=${encodeURIComponent(name)}`);
      if (expected !== generation || name !== engineer || !password) return;
      state = result; render();
      message(result.writeback_available ? `Connected to ${result.source}` : 'Source workbook unavailable. Excel editing is disabled.', !result.writeback_available);
    } catch (error) {
      if (expected !== generation) return;
      if (error.status === 401) { password = ''; state = null; render(); }
      message(error.message, true);
    } finally { if (expected === generation) setBusy(false); }
  }
  async function save(kind, record) {
    if (busy) throw new Error('Another save is still running.');
    const name = engineer, expected = generation;
    setBusy(true); message('Saving...');
    try {
      const result = await request(`/${kind}`, { engineer: name, revision: state?.revision, record });
      if (name !== engineer || expected !== generation || !password) throw new Error('Engineer changed during save. Reload to verify.');
      state = result; render();
      message(kind === 'task' ? 'Saved to source Excel workbook.' : 'Saved to protected review records.');
      if (kind === 'task') publicTasks = result.tasks.map(task => ({ title: task.title, status: task.status, kind: task.kind, priority: task.priority, due: task.due, next_action: task.next_action, blocker: task.blocker }));
      return result;
    } catch (error) {
      message(error.message, true);
      throw error;
    } finally { setBusy(false); }
  }
  function renderTasks() {
    const filter = byId('task-filter').value, search = byId('task-search').value.toLowerCase();
    const visible = tasks().filter(task => (filter === 'all' || (filter === 'open' ? task.status !== 'done' : task.status === filter)) && `${task.title} ${task.next_action || ''}`.toLowerCase().includes(search));
    byId('task-table-body').innerHTML = visible.map(task => {
      const milestones = task.milestones || [], done = milestones.filter(item => item.done).length;
      const goal = state?.goals.find(item => item.id === task.goal_id);
      return `<tr><td><button class="task-open" data-task="${escape(task.id)}"${state ? '' : ' disabled'}>${escape(task.title)}</button><small>${escape(task.kind || 'task')} · ${escape(task.priority || '—')}${goal ? ` · ${escape(goal.title)}` : ''}</small>${task.blocker ? `<small class="overdue">${escape(task.blocker)}</small>` : ''}</td>
        <td><select aria-label="Status: ${escape(task.title)}" data-status="${escape(task.id)}"${state?.writeback_available && !busy ? '' : ' disabled'}>${options(statuses, task.status)}</select></td>
        <td>${milestones.length ? `<progress value="${done}" max="${milestones.length}"></progress><small>${done}/${milestones.length}</small>` : '<span class="review-muted">—</span>'}</td>
        <td class="${task.due && task.due < today() && task.status !== 'done' ? 'overdue' : ''}">${escape(task.due || '—')}</td><td>${escape(task.next_action || '—')}</td></tr>`;
    }).join('') || '<tr><td colspan="5" class="review-empty">No matching tasks.</td></tr>';
    byId('task-total').textContent = `${tasks().filter(task => task.status !== 'done').length} open · ${tasks().filter(task => task.status === 'blocked').length} blocked · ${tasks().filter(task => task.due && task.due < today() && task.status !== 'done').length} overdue`;
    byId('task-count').textContent = tasks().length;
    byId('task-table-body').querySelectorAll('[data-task]').forEach(button => button.addEventListener('click', () => openTask(tasks().find(task => task.id === button.dataset.task))));
    byId('task-table-body').querySelectorAll('[data-status]').forEach(select => select.addEventListener('change', async () => {
      const task = tasks().find(item => item.id === select.dataset.status), status = select.value;
      if (status === 'blocked' && !task.blocker) { openTask({ ...task, status }); renderTasks(); return; }
      try { await save('task', { ...task, status }); } catch (_) { renderTasks(); }
    }));
  }
  function renderGoals() {
    byId('goal-list').innerHTML = state?.goals.map(goal => `<article class="review-goal"><div class="review-section-head"><h3>${escape(goal.title)}</h3><button data-goal="${escape(goal.id)}">Edit goal</button></div><div>${escape(goalStatuses[goal.status])} · ${escape(goal.year)} · ${escape(goal.due || 'No target date')}</div><p>${escape(goal.metric)}: <strong>${escape(goal.current || '—')}</strong> / ${escape(goal.target)}</p>${goal.evidence ? `<p>${safeLink(goal.evidence)}</p>` : ''}<div class="review-muted">${tasks().filter(task => task.goal_id === goal.id).map(task => `${task.title} (${statuses[task.status]})`).map(escape).join(' · ') || 'No linked tasks'}</div></article>`).join('') || `<div class="review-empty">${state ? 'No yearly goals.' : 'Locked'}</div>`;
    byId('goal-list').querySelectorAll('[data-goal]').forEach(button => button.addEventListener('click', () => openGoal(state.goals.find(goal => goal.id === button.dataset.goal))));
  }
  function currentIssueCount() {
    return Number(workload.active_uips ?? Math.max(0, Number(workload.uips || 0) - Number(workload.stale_ips || 0) - Number(workload.close_pending || 0))) + Number(workload.active_hsd ?? Math.max(0, Number(workload.uhsd || 0) - Number(workload.stale_hsd || 0))) + Number(workload.jira || 0);
  }
  function renderIssues() {
    const previous = state?.reviews[0];
    const change = previous ? currentIssueCount() - Number(previous.workload.issue_count || 0) : null;
    const weightedChange = previous ? Number(workload.weighted_loading_value || 0) - Number(previous.workload.weighted || 0) : null;
    byId('review-loading-change').textContent = previous ? `${currentIssueCount()} active issues · ${change >= 0 ? '+' : ''}${change} since ${previous.date} · Weighted load ${workload.weighted_loading || workload.weighted_loading_value || '—'} (${weightedChange >= 0 ? '+' : ''}${weightedChange.toFixed(2)})` : `${currentIssueCount()} active issues · Weighted load ${workload.weighted_loading || workload.weighted_loading_value || '—'}`;
    const issues = workload.issue_details || [];
    byId('review-issues').innerHTML = issues.map((issue, index) => {
      const title = issue.title || issue.ips_title || issue.jira_title || issue.issue_title || issue.summary || issue.issue_key || `Issue ${index + 1}`;
      const identity = issue.issue_key || issue.ips_case_number || issue.jira_id || issue.case_number || '';
      return `<details class="review-issue"><summary>${escape(identity)} ${escape(title)}</summary><dl>${Object.entries(issue).filter(([, value]) => value != null && typeof value !== 'object').map(([key, value]) => `<dt>${escape(key.replaceAll('_', ' '))}</dt><dd>${safeLink(String(value))}</dd>`).join('')}</dl></details>`;
    }).join('') || '<div class="review-empty">No issue details available.</div>';
  }
  function reviewDraft() {
    const form = byId('one-on-one-form');
    return Object.fromEntries([...new FormData(form)].filter(([key]) => key !== 'commitment_ids').concat([['commitment_ids', [...byId('review-commitments').selectedOptions].map(option => option.value)]]));
  }
  function restoreDraft() {
    const form = byId('one-on-one-form'), draft = drafts.get(engineer);
    form.reset();
    form.elements.date.value = today();
    const next = new Date(); next.setDate(next.getDate() + 14);
    form.elements.next_date.value = next.toLocaleDateString('en-CA');
    if (draft) for (const [key, value] of Object.entries(draft)) if (key !== 'commitment_ids' && form.elements.namedItem(key)) form.elements.namedItem(key).value = value;
  }
  function renderReviews() {
    const selected = [...byId('review-commitments').selectedOptions].map(option => option.value);
    const commitmentIds = drafts.get(engineer)?.commitment_ids || selected;
    byId('review-commitments').innerHTML = tasks().map(task => `<option value="${escape(task.id)}"${commitmentIds.includes(task.id) ? ' selected' : ''}>${escape(task.title)} · ${escape(task.owner || engineer)} · ${escape(task.due || 'No due date')}</option>`).join('');
    const previous = state?.reviews[0];
    byId('previous-commitments').innerHTML = previous ? `<h3>Previous commitments · ${escape(previous.date)}</h3>${previous.commitment_ids.map(identity => { const task = tasks().find(item => item.id === identity); const snapshot = previous.tasks.find(item => item.id === identity); return `<p>${escape(task?.title || snapshot?.title || 'Removed task')} — ${escape(task ? statuses[task.status] : 'Removed from workbook')}${task?.due ? ` · ${escape(task.due)}` : ''}</p>`; }).join('') || '<div class="review-muted">No linked commitments</div>'}` : '';
    byId('review-history-list').innerHTML = state?.reviews.map(review => `<details class="review-history"><summary>${escape(review.date)} · Next review ${escape(review.next_date || '—')}</summary>${['accomplishments', 'discussion', 'support', 'decisions', 'evidence'].filter(key => review[key]).map(key => `<h4>${escape(key)}</h4><p>${escape(review[key])}</p>`).join('')}<h4>Saved task and goal snapshot</h4><div class="review-snapshot">${review.tasks.map(task => `<p>${escape(task.title)} — ${escape(statuses[task.status])} · ${escape(task.due || '—')}</p>`).join('')}${review.goals.map(goal => `<p>${escape(goal.title)} — ${escape(goal.current)} / ${escape(goal.target)}</p>`).join('')}</div></details>`).join('') || `<div class="review-empty">${state ? 'No saved 1:1 reviews.' : 'Locked'}</div>`;
    byId('task-audit-list').innerHTML = state?.history.map(entry => `<details class="review-history"><summary>${escape(entry.at)} · ${escape(entry.after.title)} · ${escape(statuses[entry.after.status])}</summary>${['status', 'due', 'priority', 'next_action', 'blocker', 'evidence'].filter(key => entry.before?.[key] !== entry.after[key]).map(key => `<p>${escape(key)}: ${escape(entry.before?.[key] || '—')} → ${escape(entry.after[key] || '—')}</p>`).join('')}</details>`).join('') || '<div class="review-empty">No task updates.</div>';
  }
  function render() {
    byId('review-unlock').hidden = Boolean(state);
    byId('review-lock').hidden = !state;
    byId('review-access-state').textContent = state ? 'Review manager' : 'Locked';
    byId('one-on-one-fields').disabled = !state;
    renderTasks(); renderGoals(); renderIssues(); renderReviews(); setBusy(busy);
    byId('add-task').disabled = busy || !state?.writeback_available;
  }
  function milestoneRow(item = { title: '', done: false }) {
    const row = document.createElement('div'); row.className = 'review-milestone';
    row.innerHTML = `<input type="checkbox" aria-label="Milestone complete"${item.done ? ' checked' : ''}><input type="text" aria-label="Milestone title" required maxlength="200" value="${escape(item.title)}"><button type="button" aria-label="Remove milestone">Remove</button>`;
    row.querySelector('button').addEventListener('click', () => { row.remove(); dirty = true; });
    byId('milestone-list').append(row);
  }
  function openTask(task = null) {
    if (!state) return;
    editingTask = task; const form = byId('task-form'); form.reset();
    byId('task-dialog-title').textContent = task ? 'Task / Project' : 'New task / project';
    byId('task-goal').innerHTML = '<option value="">No linked goal</option>' + state.goals.map(goal => `<option value="${escape(goal.id)}">${escape(goal.title)}</option>`).join('');
    for (const key of ['title', 'kind', 'status', 'priority', 'due', 'next_action', 'blocker', 'goal_id', 'evidence']) {
      form.elements.namedItem(key).value = task?.[key] || ({ kind: 'task', status: 'not_started' }[key] || '');
    }
    byId('milestone-list').innerHTML = '';
    (task?.milestones || []).forEach(milestoneRow);
    byId('task-dialog-message').textContent = '';
    dirty = false; byId('task-dialog').showModal();
  }
  function openGoal(goal = null) {
    editingGoal = goal; const form = byId('goal-form'); form.reset();
    for (const key of ['title', 'metric', 'target', 'current', 'due', 'evidence', 'status']) form.elements.namedItem(key).value = goal?.[key] || (key === 'status' ? 'on_track' : '');
    byId('goal-dialog-message').textContent = ''; dirty = false; byId('goal-dialog').showModal();
  }
  const tabs = [...root.querySelectorAll('[data-review-tab]')];
  tabs.forEach(tab => { tab.tabIndex = tab.getAttribute('aria-selected') === 'true' ? 0 : -1; });
  tabs.forEach(tab => tab.addEventListener('click', () => {
    tabs.forEach(item => { item.setAttribute('aria-selected', String(item === tab)); item.tabIndex = item === tab ? 0 : -1; });
    root.querySelectorAll('[data-review-panel]').forEach(panel => { panel.hidden = panel.id !== tab.dataset.reviewTab; });
  }));
  tabs.forEach((tab, index) => tab.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const target = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
    tabs[target].click(); tabs[target].focus();
  }));
  byId('review-unlock').addEventListener('click', () => { byId('review-access-form').reset(); byId('access-message').textContent = ''; byId('review-access-dialog').showModal(); });
  byId('review-access-form').addEventListener('submit', async event => {
    event.preventDefault(); password = byId('review-access-password').value;
    const button = byId('access-submit'); button.disabled = true;
    await load(); button.disabled = false;
    if (state) { byId('review-access-password').value = ''; byId('review-access-dialog').close(); }
    else { byId('access-message').textContent = byId('review-message').textContent; password = ''; }
  });
  byId('review-lock').addEventListener('click', () => {
    generation++; password = ''; state = null; editingGoal = null; editingTask = null; drafts.clear(); dirty = false;
    byId('one-on-one-form').reset(); byId('task-form').reset(); byId('goal-form').reset(); byId('milestone-list').innerHTML = '';
    render(); message('Locked');
  });
  byId('review-reload').addEventListener('click', load);
  byId('task-reload').addEventListener('click', async () => {
    await load();
    const latest = state?.tasks.find(task => task.id === editingTask?.id);
    byId('task-dialog-message').textContent = latest ? `Current Excel: ${statuses[latest.status]} · Due ${latest.due || '—'} · Next action: ${latest.next_action || '—'} · Blocker: ${latest.blocker || '—'}. Your form has not been replaced; reconcile before saving.` : 'Task is no longer available. Close and reload.';
  });
  byId('goal-reload').addEventListener('click', async () => {
    await load();
    const latest = state?.goals.find(goal => goal.id === editingGoal?.id);
    if (latest) editingGoal = { ...editingGoal, version: latest.version };
    byId('goal-dialog-message').textContent = latest ? `Current goal: ${latest.current || '—'} / ${latest.target} · ${goalStatuses[latest.status]}. Your form has not been replaced; reconcile before saving.` : 'Goal is no longer available. Close and reload.';
  });
  byId('task-search').addEventListener('input', renderTasks);
  byId('task-filter').addEventListener('change', renderTasks);
  byId('add-task').addEventListener('click', () => openTask());
  byId('add-goal').addEventListener('click', () => openGoal());
  byId('add-milestone').addEventListener('click', () => { milestoneRow(); dirty = true; });
  byId('task-form').addEventListener('submit', async event => {
    event.preventDefault(); const record = Object.fromEntries(new FormData(event.currentTarget));
    record.id = editingTask?.id || '';
    record.milestones = [...byId('milestone-list').children].map(row => ({ title: row.querySelector('[type=text]').value, done: row.querySelector('[type=checkbox]').checked }));
    try { await save('task', record); dirty = drafts.size > 0; byId('task-dialog').close(); }
    catch (error) { byId('task-dialog-message').textContent = error.message; }
  });
  byId('goal-form').addEventListener('submit', async event => {
    event.preventDefault(); const record = { ...editingGoal, ...Object.fromEntries(new FormData(event.currentTarget)) };
    try { await save('goal', record); dirty = drafts.size > 0; byId('goal-dialog').close(); }
    catch (error) { byId('goal-dialog-message').textContent = error.message; }
  });
  byId('one-on-one-form').addEventListener('submit', async event => {
    event.preventDefault();
    try { await save('review', reviewDraft()); drafts.delete(engineer); dirty = drafts.size > 0; restoreDraft(); renderReviews(); }
    catch (_) { }
  });
  document.querySelectorAll('.review-dialog [data-close]').forEach(button => button.addEventListener('click', () => { if (!busy) { button.closest('dialog').close(); dirty = drafts.size > 0; } }));
  document.querySelectorAll('.review-dialog form').forEach(form => form.addEventListener('input', () => { if (form.id !== 'review-access-form') dirty = true; }));
  byId('one-on-one-form').addEventListener('input', () => { drafts.set(engineer, reviewDraft()); dirty = true; });
  document.addEventListener('engineer-profile-change', event => {
    const changed = engineer !== event.detail.name;
    engineer = event.detail.name; workload = event.detail.workload || {}; publicTasks = event.detail.tasks || [];
    if (changed) { generation++; state = null; restoreDraft(); render(); if (password) load(); }
    else { renderIssues(); if (!state) renderTasks(); else byId('task-count').textContent = state.tasks.length; }
  });
  window.addEventListener('beforeunload', event => { if (dirty || busy) { event.preventDefault(); event.returnValue = ''; } });
  restoreDraft(); render();
}());