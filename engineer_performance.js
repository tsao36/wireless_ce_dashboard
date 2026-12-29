(function (root) {
  'use strict';
  const number = value => value == null || value === '' || !Number.isFinite(Number(value)) ? null : Number(value);
  function median(values) {
    const sorted = values.map(number).filter(value => value != null).sort((a, b) => a - b);
    if (!sorted.length) return null;
    const middle = Math.floor(sorted.length / 2);
    return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
  }
  function benchmark(value, values) {
    const valid = values.map(number).filter(item => item != null).sort((a, b) => a - b);
    return { median: median(valid), p75: valid.length ? valid[Math.ceil(valid.length * .75) - 1] : null,
      rank: number(value) == null ? null : valid.filter(item => item > value).length + 1, sample: valid.length };
  }
  function taskMetrics(tasks, year, today) {
    const annual = tasks.filter(task => !task.year || new RegExp(`(^|\\D)${year}(\\D|$)`).test(task.year) || String(task.completed_at || '').startsWith(String(year)));
    const done = annual.filter(task => task.status === 'done');
    const dated = done.filter(task => task.completed_at && task.original_due);
    return { assigned: annual.length, completed: done.length, projects: done.filter(task => task.kind === 'project').length,
      completion_rate: annual.length ? done.length / annual.length * 100 : null,
      on_time_rate: dated.length ? dated.filter(task => task.completed_at.slice(0, 10) <= task.original_due).length / dated.length * 100 : null,
      on_time_sample: dated.length, undated_completed: done.length - dated.length,
      open: tasks.filter(task => task.status !== 'done').length,
      blocked: tasks.filter(task => task.status === 'blocked').length,
      overdue: tasks.filter(task => task.status !== 'done' && task.due && task.due < today).length };
  }
  function changes(tasks, previous) {
    if (!previous) return null;
    const old = new Map((previous.tasks || []).map(task => [task.id, task]));
    const completed = [], added = [], milestones = [], changed = [];
    for (const task of tasks) {
      const before = old.get(task.id);
      if (!before) added.push(task);
      if (task.status === 'done' && ((before && before.status !== 'done') || (!before && task.completed_at && task.completed_at.slice(0, 10) >= previous.date))) completed.push(task);
      if (before && ['status', 'due', 'blocker', 'next_action'].some(key => task[key] !== before[key])) changed.push(task);
      const prior = new Map((before?.milestones || []).map(item => [item.title, item.done]));
      for (const item of task.milestones || []) if (item.done && !prior.get(item.title)) milestones.push({ title: `${task.title} — ${item.title}` });
    }
    return { completed, added, milestones, changed,
      removed: (previous.tasks || []).filter(task => !tasks.some(current => current.id === task.id)) };
  }
  const api = { number, median, benchmark, taskMetrics, changes };
  root.EngineerPerformance = api;
  if (typeof module !== 'undefined') module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
