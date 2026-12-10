/* Execute the real sendChat against controlled streams and a minimal DOM. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('harness/ui/app.js', 'utf8');
const sendSource = source.slice(source.indexOf('async function sendChat('), source.indexOf('function renderConfirmation('));
const streams = [], messages = [], shown = [];
const elements = new Map();
function element() {
  return { disabled: false, value: '', innerHTML: '', querySelector: () => null,
    classList: { add() {}, remove() {}, contains: () => true } };
}
function stream() {
  const items = []; let wake;
  return {
    push(event) { items.push({ value: Buffer.from('data: ' + JSON.stringify(event) + '\n\n'), done: false }); wake?.(); },
    close() { items.push({ done: true }); wake?.(); },
    fail() { items.push(new Error('lost stream')); wake?.(); },
    async read() {
      while (!items.length) await new Promise(resolve => { wake = resolve; });
      const item = items.shift(); if (item instanceof Error) throw item; return item;
    },
  };
}
const context = {
  state: { busy: false, session: 's', chatTurn: 0 }, TextDecoder,
  $: selector => { if (!elements.has(selector)) elements.set(selector, element()); return elements.get(selector); },
  addMessage: () => { const node = element(); messages.push(node); return node; },
  clearSuggestion() { shown.length = 0; }, showSuggestion: value => shown.push(value),
  setSuggestionPending() {}, working: () => 'working', traceBtn: () => '', renderMd: value => value,
  showTrace() {}, renderConfirmation() {}, esc: value => value, scrollChat() {}, refresh() {},
  loadProposedBadge() {}, pollNotifications() {},
  fetch: async () => { const reader = stream(); streams.push(reader); return { ok: true, body: { getReader: () => reader } }; },
};
vm.runInNewContext(sendSource, context);
const flush = () => new Promise(resolve => setImmediate(resolve));
async function run() {
  const old = context.sendChat('Old'); await flush();
  streams[0].push({ type: 'final', answer: 'Old reply', trace: [] }); await flush();
  assert.equal(context.state.busy, false);
  assert.equal(context.$('#chat-send').disabled, false);
  const newer = context.sendChat('New'); await flush();
  assert.equal(streams.length, 2, 'input must accept a new turn before old done');
  streams[0].push({ type: 'suggestion', suggestion: { id: 'stale' } });
  streams[0].close(); await old;
  assert.equal(shown.length, 0);
  assert.equal(context.state.busy, true, 'old cleanup must not release newer input');
  assert.equal(context.$('#chat-send').disabled, true);
  streams[1].push({ type: 'final', answer: 'New reply', trace: [] }); await flush();
  assert.equal(context.state.busy, false);
  streams[1].push({ type: 'suggestion', suggestion: { id: 'current' } }); await flush();
  assert.equal(shown[0].id, 'current', 'late suggestion must display after final');
  streams[1].fail(); await newer;
  assert.equal(messages[3].innerHTML, 'New reply', 'stream failure after final must preserve reply');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
