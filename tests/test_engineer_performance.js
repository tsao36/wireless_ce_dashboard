const { test } = require('node:test');
const assert = require('node:assert/strict');
const metrics = require('../engineer_performance.js');

test('benchmarks exclude missing values, retain zero and handle ties', () => {
  assert.deepEqual(metrics.benchmark(10, [null, undefined, '', 0, 10, 10, 20]), { median: 10, p75: 10, rank: 2, sample: 4 });
  assert.equal(metrics.benchmark(null, []).rank, null);
  assert.equal(metrics.benchmark(null, []).median, null);
});
test('task delivery timing requires both dates and credits cross-year completion', () => {
  const result = metrics.taskMetrics([
    { year: '2025', status: 'done', completed_at: '2026-02-01', original_due: '2026-01-31', kind: 'project' },
    { year: '2026 H2', status: 'done', due: '2026-12-01' },
    { year: '2026', status: 'blocked', due: '2026-12-01' }
  ], 2026, '2026-12-29');
  assert.equal(result.completed, 2);
  assert.equal(result.projects, 1);
  assert.equal(result.on_time_sample, 1);
  assert.equal(result.on_time_rate, 0);
  assert.equal(result.undated_completed, 1);
  assert.equal(result.overdue, 1);
});
test('meeting changes distinguish completed, added, milestone and removed work', () => {
  const result = metrics.changes([
    { id: 'a', title: 'Project', status: 'done', milestones: [{ title: 'Report', done: true }] },
    { id: 'b', title: 'New task', status: 'in_progress' }
  ], { tasks: [{ id: 'a', status: 'in_progress', milestones: [{ title: 'Report', done: false }] }, { id: 'c', title: 'Reassigned task' }] });
  assert.equal(result.completed.length, 1);
  assert.equal(result.added.length, 1);
  assert.equal(result.milestones.length, 1);
  assert.equal(result.removed.length, 1);
  assert.equal(metrics.changes([], null), null);
});
