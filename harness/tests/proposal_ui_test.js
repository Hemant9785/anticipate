/* Execute proposal rendering/editing against a minimal controlled UI. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('harness/ui/app.js', 'utf8');
const fragment = (start, end) => source.slice(source.indexOf(start), source.indexOf(end));
const posts = [], dialogs = [];
let formResult = null;
const context = {
  state: { proposed: [] }, esc: value => String(value),
  openDialog: async options => { dialogs.push(options); return formResult; },
  jsonDialog: async () => formResult,
  busy: async (_, fn) => fn(), post: async (url, data) => { posts.push({url, data}); return {ok: true}; },
  toast() {}, refresh() {}, loadProposedBadge() {},
};
vm.createContext(context);
vm.runInContext(fragment('const FIELDS =', '/* Add/Edit dialog'), context);
vm.runInContext(fragment('const kvList =', 'async function renderLoops'), context);
vm.runInContext(fragment('function proposalDetails(', 'async function renderProposed'), context);
vm.runInContext(fragment('async function proposalAction(', 'actions.prop ='), context);

async function run() {
  const missing = {id: 'p', kind: 'calendar_event', payload: {title: 'Botanical walk', date: '', start_time: '', end_time: ''}};
  const html = context.proposalDetails(missing);
  assert.match(html, /Fill in the date and start time/);
  assert.match(html, /date<\/dt><dd>Not specified/);
  assert.match(html, /start time<\/dt><dd>Not specified/);
  assert.match(html, /end time<\/dt><dd>Not specified \(optional\)/);
  const known = context.proposalDetails({kind: 'calendar_event', payload: {date: '2020-02-29', start_time: '15:35', end_time: '16:40'}});
  assert.ok(known.includes('2020-02-29') && known.includes('15:35') && known.includes('16:40'));
  assert.ok(!known.includes('Not specified') && !known.includes('Fill in'));
  assert.ok(!context.proposalDetails({kind: 'note', payload: {title: 'Plant care'}}).includes('Not specified'));
  context.state.proposed = [missing];
  await context.proposalAction('p', 'accept', {});
  assert.equal(posts.length, 0, 'canceling missing details must not accept');
  const form = dialogs[0].content;
  assert.match(form, /name="date" type="date" value=""[^>]*required/);
  assert.match(form, /name="start_time" type="time" value=""[^>]*required/);
  assert.ok(!form.includes('09:00'), 'proposal editor must not fill the app default time');
  formResult = {title: 'Botanical walk', date: '2020-02-29', start_time: '15:35', end_time: '', location: '', notes: ''};
  await context.proposalAction('p', 'accept', {});
  assert.deepEqual(posts.map(p => p.url), ['/api/proposed/p/edit', '/api/proposed/p/accept']);
  assert.equal(posts[0].data.payload.date, '2020-02-29');
  assert.equal(posts[0].data.payload.start_time, '15:35');
  posts.length = 0;
  await context.proposalAction('p', 'edit', {});
  assert.deepEqual(posts.map(p => p.url), ['/api/proposed/p/edit']);
  posts.length = 0;
  context.state.proposed = [{id: 'note', kind: 'note', payload: {title: 'Seed catalog', obsolete: 'remove'}}];
  formResult = {title: 'Updated seed catalog'};
  await context.proposalAction('note', 'edit', {});
  assert.equal(posts[0].data.payload, formResult, 'non-calendar JSON edits must still replace the payload');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
