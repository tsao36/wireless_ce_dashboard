(function () {
  'use strict';
  const base = location.protocol === 'file:' ? 'http://127.0.0.1:8010' : '';
  const root = document.querySelector('#review-workspace');
  const statuses = { not_started: 'Not started', in_progress: 'In progress', blocked: 'Blocked', on_hold: 'On hold', done: 'Done' };
  const goalStatuses = { on_track: 'On track', at_risk: 'At risk', achieved: 'Achieved' };
  let password = '', engineer = '', workload = {}, publicTasks = [], state = null, generation = 0, busy = false;
  let editingTask = null, editingGoal = null, dirty = false;
  const drafts = new Map();
  const metrics = window.EngineerPerformance;
  let profile = {}, accessRole = 'manager', accessEngineer = '', annualText = '';
  const isManager = () => state?.role === 'manager';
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
      cache: 'no-store', headers: { Authorization: `Bearer ${password}`, ...(accessRole === 'engineer' ? { 'X-Review-Engineer': accessEngineer } : {}), ...(data ? { 'Content-Type': 'application/json' } : {}) },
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
      message(kind === 'task' ? 'Saved to source Excel workbook.' : 'Saved review records.');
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
    const currentWeight = metrics.number(workload.weighted_loading_value), priorWeight = metrics.number(previous?.workload?.weighted);
    const weightedChange = currentWeight != null && priorWeight != null ? currentWeight - priorWeight : null;
    byId('review-loading-change').textContent = `Weighted loading ${format(currentWeight)}${weightedChange == null ? '' : ` · ${weightedChange >= 0 ? '+' : ''}${weightedChange.toFixed(2)} since ${previous.date}`} · ${currentIssueCount()} active issues for workload context`;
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
    byId('previous-commitments').innerHTML = previous ? `<h3>Previous commitments · ${escape(previous.date)}</h3>${previous.commitment_ids.map(identity => {
      const task = tasks().find(item => item.id === identity), snapshot = previous.tasks.find(item => item.id === identity);
      return `<p>${escape(task?.title || snapshot?.title || 'Removed task')} — ${escape(task ? statuses[task.status] : 'Removed or reassigned')} · Agreed due ${escape(snapshot?.due || 'No agreed date')}${task?.due && task.due !== snapshot?.due ? ` · Current due ${escape(task.due)}` : ''}${task?.completed_at ? ` · Completed ${escape(task.completed_at)}` : ''}</p>`;
    }).join('') || '<div class="review-muted">No linked commitments</div>'}` : '';
    byId('review-history-list').innerHTML = state?.reviews.map(review => `<details class="review-history"><summary>${escape(review.date)} · Next review ${escape(review.next_date || '—')}</summary>${['check_in', 'self_assessment', 'accomplishments', 'discussion', 'support', 'decisions', 'evidence', 'development', ...(isManager() ? ['private_notes'] : [])].filter(key => review[key]).map(key => `<h4>${escape(key.replaceAll('_', ' '))}</h4><p>${escape(review[key])}</p>`).join('')}<h4>Saved task and goal snapshot</h4><div class="review-snapshot">${review.tasks.map(task => `<p>${escape(task.title)} — ${escape(statuses[task.status])} · ${escape(task.due || '—')}</p>`).join('')}${review.goals.map(goal => `<p>${escape(goal.title)} — ${escape(goal.current)} / ${escape(goal.target)}</p>`).join('')}</div></details>`).join('') || `<div class="review-empty">${state ? 'No saved 1:1 reviews.' : 'Locked'}</div>`;
    byId('task-audit-list').innerHTML = state?.history.map(entry => `<details class="review-history"><summary>${escape(entry.at)} · ${escape(entry.after.title)} · ${escape(statuses[entry.after.status])}</summary>${['status', 'due', 'priority', 'next_action', 'blocker', 'evidence'].filter(key => entry.before?.[key] !== entry.after[key]).map(key => `<p>${escape(key)}: ${escape(entry.before?.[key] || '—')} → ${escape(entry.after[key] || '—')}</p>`).join('')}</details>`).join('') || '<div class="review-empty">No task updates.</div>';
  }
  function format(value, suffix = '') {
    return metrics.number(value) == null ? 'Unavailable' : `${Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 })}${suffix}`;
  }
  function key(name) {
    const normalized = String(name || '').trim().toLowerCase().replace(/\s+/g, ' ');
    return ({ 'jack lee': 'jackx lee', 'steven chen': 'steven1 chen', steven: 'steven1 chen', 'henry su': 'henryx su', bingyue: 'bingyue sun', timdaway: 'timdaway lai', kj: 'kj fang', 'zou juan': 'juan zou', brenton: 'brenton wu', wesley: 'wesley kuo', sam: 'sam hsu', 'yu-wei': 'yu-wei chen' })[normalized] || normalized;
  }
  function renderPerformance() {
    const selected = byId('performance-year').value || String(new Date().getFullYear());
    const years = [...new Set([new Date().getFullYear(), ...(profile.yearly || []).map(item => Number(item.selected_year)), ...(state?.reviews || []).map(item => Number(item.date.slice(0, 4)))])].sort((a, b) => b - a);
    byId('performance-year').innerHTML = years.map(year => `<option${String(year) === selected ? ' selected' : ''}>${year}</option>`).join('');
    const year = Number(byId('performance-year').value), currentYear = new Date().getFullYear();
    const annual = (profile.yearly || []).find(item => Number(item.selected_year) === year);
    const member = annual?.engineers?.groups?.find(item => key(item.name) === key(engineer));
    const specialty = profile.specialty;
    const cohort = (profile.loading || []).filter(item => byId('performance-cohort').value === 'team' || (specialty && specialty !== '未分類' && profile.specialties?.[item.name] === specialty));
    const names = new Set(cohort.map(item => key(item.name)));
    const annualPeers = (annual?.engineers?.groups || []).filter(item => names.has(key(item.name)));
    const own = metrics.taskMetrics(state?.annual_tasks || tasks(), year, today());
    const peers = year === state?.year ? (state.task_peers || []) : [];
    const taskPeers = peers.filter(item => !item.name || names.has(key(item.name)));
    const rows = [
      ['Annual weighted issue handling', member?.weighted_loading, annualPeers.map(item => item.weighted_loading), ''],
      ['Current weighted loading', year === currentYear ? workload.weighted_loading_value : null, year === currentYear ? cohort.map(item => item.weighted_loading_value) : [], ''],
      ['Tasks completed', own.completed, taskPeers.map(item => item.completed), ''],
      ['Projects delivered', own.projects, taskPeers.map(item => item.projects), ''],
      ['Task completion', own.completion_rate, taskPeers.map(item => item.completion_rate), '%'],
      ['On-time delivery', own.on_time_rate, taskPeers.map(item => item.on_time_rate), '%'],
    ];
    byId('performance-cards').innerHTML = [['Annual weighted handling', member?.weighted_loading, ''], ['Tasks completed', own.completed, ''], ['On-time delivery', own.on_time_rate, '%'], ['Open / blocked / overdue', `${own.open} / ${own.blocked} / ${own.overdue}`, '']].map(([label, value, suffix]) => `<article class="performance-card">${escape(label)}<strong>${typeof value === 'string' ? escape(value) : format(value, suffix)}</strong></article>`).join('');
    const previous = state?.reviews[0];
    const latestCommitments = (previous?.commitment_ids || []).map(id => tasks().find(task => task.id === id)).filter(Boolean);
    byId('performance-cards').insertAdjacentHTML('beforeend', `<article class="performance-card">Previous meeting commitments<strong>${latestCommitments.filter(task => task.status === 'done').length} / ${previous?.commitment_ids?.length || 0}</strong><span class="review-muted">Completed · missing or reassigned tasks need follow-up</span></article>`);
    byId('performance-comparison').innerHTML = `<table class="review-table"><thead><tr><th>Measure</th><th>Engineer</th><th>Peer median</th><th>75th percentile</th><th>Comparison sample</th></tr></thead><tbody>${rows.map(([label, value, values, suffix]) => { const result = metrics.benchmark(value, values); return `<tr><td>${escape(label)}</td><td>${format(value, suffix)}</td><td>${format(result.median, suffix)}</td><td>${format(result.p75, suffix)}</td><td>${result.sample}${isManager() && result.rank && result.sample ? ` · Rank ${result.rank}` : ''}</td></tr>`; }).join('')}</tbody></table>`;
    byId('performance-coverage').textContent = `Annual weighted handling follows the existing issue population by creation year. Current loading is a snapshot. Neither is a sum of work completed between meetings. Task delivery timing uses ${own.on_time_sample} completed tasks with both completion and original due dates; ${own.undated_completed} completed tasks lack these dates. ${state ? '' : 'Unlock to load complete task history and shared reviews.'}${!isManager() && state ? ' Task benchmarks use the workbook team; names are hidden.' : ''}`;
    byId('performance-peer-details').innerHTML = isManager() ? `<h3>Manager team comparison</h3><table class="review-table"><thead><tr><th>Engineer</th><th>Annual weighted handling</th><th>Current weighted loading</th><th>Tasks completed</th></tr></thead><tbody>${cohort.map(peer => `<tr><td>${escape(peer.name)}</td><td>${format(annualPeers.find(item => key(item.name) === key(peer.name))?.weighted_loading)}</td><td>${format(peer.weighted_loading_value)}</td><td>${format(taskPeers.find(item => key(item.name) === key(peer.name))?.completed)}</td></tr>`).join('')}</tbody></table>` : '';
    const reviews = (state?.reviews || []).filter(item => item.date.startsWith(String(year))).sort((a, b) => a.date.localeCompare(b.date) || a.updated_at.localeCompare(b.updated_at));
    const max = Math.max(1, ...reviews.map(item => metrics.number(item.workload?.weighted) || 0));
    byId('performance-trend').innerHTML = reviews.map(item => `<div class="review-trend-row"><span>${escape(item.date)}</span>${metrics.number(item.workload?.weighted) == null ? '<span>No loading snapshot</span>' : `<progress max="${max}" value="${item.workload.weighted}" aria-label="Weighted loading on ${escape(item.date)}"></progress>`}<span>${format(item.workload?.weighted)}</span></div>`).join('') || '<p class="review-muted">Save 1:1 reviews to build a dated loading trend.</p>';
    byId('performance-quality').innerHTML = `<p>Triage rate ${format(member?.total_ips > 0 ? member.jira_triage_rate * 100 : null, '%')} · Driver fixed rate ${format(member?.total_issue_count > 0 ? member.driver_fixed_rate * 100 : null, '%')} · Good bug ratio ${format(member?.good_bug_denominator > 0 ? member.good_bug_ratio * 100 : null, '%')} (${member?.good_bug_denominator ?? 0} qualifying records)</p><p class="review-muted">Use these as supporting context alongside investigation quality, customer impact and collaboration evidence.</p>`;
    byId('impact-list').innerHTML = (state?.impacts || []).filter(item => item.date.startsWith(String(year))).map(item => `<article class="review-history"><strong>${escape(item.date)} · ${escape(item.category)} · ${escape(item.title)}</strong><p>${escape(item.impact)}</p><p>${safeLink(item.evidence)}</p></article>`).join('') || '<p class="review-muted">No contributions recorded for this year.</p>';
    renderAnnual(year, member, own, reviews);
  }
  function renderMeeting() {
    const previous = state?.reviews[0], delta = metrics.changes(tasks(), previous);
    const preparation = state?.preparations?.[0];
    byId('meeting-preparation').innerHTML = preparation ? `<details class="review-history"><summary>Engineer preparation · ${escape(preparation.date)}</summary>${['check_in', 'self_assessment', 'accomplishments', 'discussion', 'support', 'evidence', 'development'].filter(field => preparation[field]).map(field => `<h4>${escape(field.replaceAll('_', ' '))}</h4><p>${escape(preparation[field])}</p>`).join('')}</details>` : '';
    if (!state) byId('meeting-changes').innerHTML = '<p class="review-muted">Unlock to review changes and commitments.</p>';
    else if (!delta) byId('meeting-changes').innerHTML = '<p>First review. Save a snapshot to establish the baseline.</p>';
    else {
      const weight = metrics.number(workload.weighted_loading_value), prior = metrics.number(previous.workload?.weighted);
      byId('meeting-changes').innerHTML = `<p>Compared with ${escape(previous.date)} · Weighted loading ${format(weight)}${weight == null || prior == null ? '' : ` (${weight - prior >= 0 ? '+' : ''}${(weight - prior).toFixed(2)})`}</p>${[['Tasks completed', delta.completed], ['New tasks', delta.added], ['Milestones achieved', delta.milestones], ['Tasks updated', delta.changed], ['Removed or reassigned tasks', delta.removed]].map(([label, list]) => `<details class="review-history"><summary>${label} · ${list.length}</summary>${list.map(task => `<p>${escape(task.title)}</p>`).join('') || '<p>No changes</p>'}</details>`).join('')}`;
    }
    byId('action-list').innerHTML = (state?.actions || []).map(action => `<article class="review-history"><strong>${escape(action.owner)} · ${escape(action.title)}</strong><p class="${action.due && action.due < today() && action.status !== 'done' ? 'overdue' : ''}">Due ${escape(action.due || '—')} · ${escape(action.status)}</p><p>${escape(action.evidence)}</p><select data-action="${escape(action.id)}" aria-label="Action status"${!state || busy || (!isManager() && action.owner !== 'engineer') ? ' disabled' : ''}>${options({ open: 'Open', blocked: 'Blocked', done: 'Done' }, action.status)}</select></article>`).join('') || '<p class="review-muted">No follow-ups recorded.</p>';
    byId('action-list').querySelectorAll('[data-action]').forEach(select => select.addEventListener('change', async () => {
      const action = state.actions.find(item => item.id === select.dataset.action);
      try { await save('action', { ...action, status: select.value }); } catch (_) { renderMeeting(); }
    }));
  }
  function renderAnnual(year, member, own, reviews) {
    const goals = (state?.goals || []).filter(item => Number(item.year) === year);
    const impacts = (state?.impacts || []).filter(item => item.date.startsWith(String(year)));
    const actions = state?.actions || [];
    const parts = [
      `${engineer} — ${year} performance review`,
      `Annual weighted issue handling: ${format(member?.weighted_loading)}\nTasks completed: ${own.completed}\nProjects delivered: ${own.projects}\nOn-time delivery: ${format(own.on_time_rate, '%')} (${own.on_time_sample} dated completions)\nGoals achieved: ${goals.filter(item => item.status === 'achieved').length} / ${goals.length}\n1:1 reviews: ${reviews.length}\nIPS engagement time: Unavailable until debug-data-ready and Jira promotion timestamps are recorded.`,
      `Goals\n${goals.map(item => `${item.title}: ${item.current || '—'} / ${item.target} — ${item.status}`).join('\n') || 'No goals recorded.'}`,
      `Contributions and impact\n${impacts.map(item => `${item.date} — ${item.title}\n${item.impact}\n${item.evidence}`).join('\n\n') || 'No contributions recorded.'}`,
      `Follow-ups\n${actions.filter(item => [item.completed_at, item.due, item.updated_at].some(value => String(value || '').startsWith(String(year)))).map(item => `${item.owner} — ${item.title} — ${item.status}\nDue ${item.due || '—'} · Completed ${item.completed_at || '—'}\n${item.evidence}`).join('\n\n') || 'No follow-ups recorded for this year.'}`,
      `Quarterly review record\n${[1, 2, 3, 4].map(quarter => { const entries = reviews.filter(item => Math.ceil(Number(item.date.slice(5, 7)) / 3) === quarter); return `Q${quarter} — ${entries.length} reviews\n${entries.map(item => `${item.date}\n${['accomplishments', 'self_assessment', 'evidence', 'development', 'discussion', 'decisions', ...(isManager() ? ['private_notes'] : [])].filter(field => item[field]).map(field => `${field.replaceAll('_', ' ')}: ${item[field]}`).join('\n')}`).join('\n\n')}`; }).join('\n\n')}`,
      'Assessment guidance\nReview the evidence alongside case complexity, task scope, customer mix, time in role and availability. Annual loading follows issue creation year. Imported task completion dates are not inferred. Review snapshots reflect information available at each meeting.'
    ];
    annualText = parts.join('\n\n');
    byId('annual-summary').innerHTML = parts.map(part => `<p>${escape(part)}</p>`).join('');
    byId('annual-export').disabled = !state;
  }
  function render() {
    byId('review-unlock').hidden = Boolean(state);
    byId('review-lock').hidden = !state;
    byId('review-access-state').textContent = state ? (isManager() ? 'Manager view' : 'Personal engineer view') : 'Read-only overview';
    byId('one-on-one-fields').disabled = !state;
    byId('review-save').textContent = isManager() ? 'Save review snapshot' : 'Save engineer preparation';
    byId('private-notes-label').hidden = !isManager();
    byId('engineer-access').hidden = !isManager();
    byId('impact-fields').disabled = !state;
    byId('action-fields').disabled = !state;
    byId('action-owner').querySelector('[value=manager]').disabled = !isManager();
    if (!isManager()) byId('action-owner').value = 'engineer';
    renderTasks(); renderGoals(); renderIssues(); renderReviews(); renderPerformance(); renderMeeting(); setBusy(busy);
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
    for (const key of ['title', 'kind', 'status', 'priority', 'due', 'next_action', 'blocker', 'goal_id', 'evidence', 'scope']) {
      form.elements.namedItem(key).value = task?.[key] || ({ kind: 'task', status: 'not_started', scope: 'standard' }[key] || '');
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
    accessRole = byId('access-role').value; accessEngineer = engineer;
    const button = byId('access-submit'); button.disabled = true;
    await load(); button.disabled = false;
    if (state) { byId('review-access-password').value = ''; byId('review-access-dialog').close(); }
    else { byId('access-message').textContent = byId('review-message').textContent; password = ''; }
  });
  byId('review-lock').addEventListener('click', () => {
    generation++; password = ''; state = null; editingGoal = null; editingTask = null; drafts.clear(); dirty = false;
    byId('one-on-one-form').reset(); byId('task-form').reset(); byId('goal-form').reset(); byId('milestone-list').innerHTML = '';
    byId('impact-form').reset(); byId('action-form').reset(); byId('engineer-access-form').reset();
    restoreDraft(); byId('impact-form').elements.date.value = today();
    accessEngineer = ''; annualText = '';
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
    try { await save(isManager() ? 'review' : 'preparation', reviewDraft()); drafts.delete(engineer); dirty = drafts.size > 0; restoreDraft(); renderReviews(); }
    catch (_) { }
  });
  byId('performance-year').addEventListener('change', renderPerformance);
  byId('performance-cohort').addEventListener('change', renderPerformance);
  byId('impact-form').elements.date.value = today();
  byId('impact-form').addEventListener('submit', async event => {
    event.preventDefault();
    const form = event.currentTarget;
    try { await save('impact', Object.fromEntries(new FormData(form))); form.reset(); form.elements.date.value = today(); }
    catch (_) { }
  });
  byId('action-form').addEventListener('submit', async event => {
    event.preventDefault();
    const form = event.currentTarget;
    try { await save('action', { ...Object.fromEntries(new FormData(form)), status: 'open' }); form.reset(); }
    catch (_) { }
  });
  byId('engineer-access').addEventListener('click', () => { byId('engineer-access-form').reset(); byId('engineer-access-message').textContent = ''; byId('engineer-access-dialog').showModal(); });
  byId('engineer-access-form').addEventListener('submit', async event => {
    event.preventDefault();
    try { await save('access', Object.fromEntries(new FormData(event.currentTarget))); byId('engineer-access-form').reset(); byId('engineer-access-dialog').close(); message('Personal engineer password saved.'); }
    catch (error) { byId('engineer-access-message').textContent = error.message; }
  });
  byId('annual-export').addEventListener('click', () => {
    if (!state) return;
    const url = URL.createObjectURL(new Blob([annualText], { type: 'text/plain;charset=utf-8' }));
    const link = document.createElement('a'); link.href = url; link.download = `${engineer.replace(/[^a-z0-9 -]/gi, '')}-${byId('performance-year').value}-review.txt`; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  document.querySelectorAll('.review-dialog [data-close]').forEach(button => button.addEventListener('click', () => { if (!busy) { button.closest('dialog').close(); dirty = drafts.size > 0; } }));
  document.querySelectorAll('.review-dialog form').forEach(form => form.addEventListener('input', () => { if (form.id !== 'review-access-form') dirty = true; }));
  byId('one-on-one-form').addEventListener('input', () => { drafts.set(engineer, reviewDraft()); dirty = true; });
  document.addEventListener('engineer-profile-change', event => {
    const changed = engineer !== event.detail.name;
    profile = event.detail;
    engineer = event.detail.name; workload = event.detail.workload || {}; publicTasks = event.detail.tasks || [];
    if (changed && accessRole === 'engineer' && key(accessEngineer) !== key(engineer)) { password = ''; drafts.clear(); byId('one-on-one-form').reset(); }
    if (changed) { generation++; state = null; restoreDraft(); render(); if (password) load(); }
    else { renderIssues(); renderPerformance(); renderMeeting(); if (!state) renderTasks(); else byId('task-count').textContent = state.tasks.length; }
  });
  window.addEventListener('beforeunload', event => { if (dirty || busy) { event.preventDefault(); event.returnValue = ''; } });
  restoreDraft(); render();
}());
