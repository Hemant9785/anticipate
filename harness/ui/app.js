/* ProAct phone harness UI (vanilla JS, no build step). Sections:
   1 helpers  2 dates  3 dialogs  4 phone apps  5 messages  6 agent tabs  7 settings/data  8 chat  9 clock/notifications  10 init */
'use strict';

/* ================= 1. helpers ================= */
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const APPS = { messages: 'Messages', calendar: 'Calendar', notes: 'Notes', alarms: 'Alarms', reminders: 'Reminders' };
const state = {
  tab: 'messages', items: {}, sig: {}, settings: null, settingsLoading: null,
  session: localStorage.proactSession || (localStorage.proactSession = crypto.randomUUID()),
  busy: false, chatTurn: 0, renderSeq: 0, phoneOffset: 0,
  thread: null, mode: 'contact', drafts: {}, sys: {}, pendingMsgs: {}, read: JSON.parse(localStorage.proactRead || '{}'),
  mem: null, lastClock: 0,
  suggestion: null, suggestionPreview: null, suggestionTimer: null, suggestionPending: false, mutedSeq: 0,
};

function esc(s = '') { return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }

async function api(url, opts = {}) {
  const r = await fetch(url, { ...opts, headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) } });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw Error((typeof d.detail === 'string' ? d.detail : d.error) || r.statusText);
  return d;
}
const post = (url, body = {}) => api(url, { method: 'POST', body: JSON.stringify(body) });
const put = (url, body = {}) => api(url, { method: 'PUT', body: JSON.stringify(body) });
const del = url => api(url, { method: 'DELETE' });

function toast(msg, kind = '') {
  const t = document.createElement('div');
  t.className = 'toast ' + kind; t.textContent = msg;
  $('#toasts').append(t);
  setTimeout(() => t.remove(), kind === 'error' ? 6500 : 3500);
}
const fail = e => toast(e.message || String(e), 'error');

/* Disable a button and show a spinner while an async action runs. */
async function busy(btn, fn) {
  if (btn && btn.disabled) return;
  if (btn) { btn.disabled = true; btn.classList.add('spin'); }
  try { return await fn(); } catch (e) { fail(e); } finally { if (btn) { btn.disabled = false; btn.classList.remove('spin'); } }
}

const skeleton = () => '<div class="skel" aria-busy="true" aria-label="Loading"><i></i><i></i><i></i><i></i></div>';
const emptyState = (icon, title, text, btn = '') => `<div class="empty"><span class="big" aria-hidden="true">${icon}</span><strong>${esc(title)}</strong>${esc(text)}${btn ? '<div style="margin-top:12px">' + btn + '</div>' : ''}</div>`;
const jsonView = (obj, label = 'JSON') => `<details class="json-view"><summary>${esc(label)}</summary><pre>${esc(JSON.stringify(obj, null, 2))}</pre></details>`;
const chip = (t, kind = '') => `<span class="chip ${kind}">${esc(t)}</span>`;
const initial = s => esc((s || '?').trim()[0]?.toUpperCase() || '?');
const sameSig = (key, val) => { const s = JSON.stringify(val); if (state.sig[key] === s) return true; state.sig[key] = s; return false; };

/* Accepted suggestions enter the normal chat path after review. */
const capabilityName = id => String(id).split('_').join(' ');

function positionSuggestion() {
  const box = $('#capability-suggestion'); if (!box || box.classList.contains('hidden')) return;
  const viewport = window.visualViewport;
  const top = viewport?.offsetTop || 0, height = viewport?.height || innerHeight;
  const edge = top + height, width = viewport?.width || innerWidth;
  const pane = $('.chat-pane')?.getBoundingClientRect();
  const left = (viewport?.offsetLeft || 0) + 12;
  const chipWidth = Math.max(0, Math.min(360, width - 24, (pane?.width || width) - 24));
  let lowerEdge = edge - 18;
  // Lift above the composer, including when the stacked mobile page is scrolled.
  const composer = $('#chat-form')?.getBoundingClientRect();
  if (composer && composer.bottom > top && composer.top < edge) lowerEdge = Math.min(lowerEdge, composer.top - 12);
  const toasts = $('#toasts');
  const notice = toasts?.getBoundingClientRect();
  if (toasts?.childElementCount && notice && notice.left < left + chipWidth && notice.right > left) lowerEdge = Math.min(lowerEdge, notice.top - 12);
  const available = lowerEdge - top - 12;
  box.style.left = left + 'px'; box.style.width = chipWidth + 'px';
  box.style.bottom = Math.max(18, innerHeight - lowerEdge) + 'px';
  box.style.maxHeight = Math.max(0, available) + 'px';
  // There may be no free space while scrolling past the composer or opening a keyboard.
  box.classList.toggle('suggestion-obscured', available < 80);
}

function clearSuggestion(id) {
  if (id !== undefined && state.suggestion?.id !== id) return;
  clearTimeout(state.suggestionTimer); state.suggestionTimer = null;
  state.suggestion = null; state.suggestionPreview = null; state.suggestionPending = false;
  const box = $('#capability-suggestion'); if (!box) return;
  const hadFocus = box.contains(document.activeElement);
  box.classList.add('hidden'); box.classList.remove('suggestion-obscured'); box.removeAttribute('aria-busy'); box.innerHTML = '';
  if (hadFocus) $('#chat-input')?.focus({ preventScroll: true });
}

function showSuggestion(suggestion) {
  if (!suggestion || typeof suggestion.id !== 'string' || !suggestion.id || typeof suggestion.title !== 'string') return;
  clearSuggestion();
  const box = $('#capability-suggestion'); if (!box) return;
  state.suggestion = { ...suggestion };
  const names = Array.isArray(suggestion.capability_names) ? suggestion.capability_names.filter(name => typeof name === 'string') : [];
  box.innerHTML = `<button type="button" class="suggestion-close" data-suggestion-close aria-label="Close suggestion">&#215;</button><h3>${esc(suggestion.title)}</h3><p>Because: ${esc(suggestion.reason)}</p><div class="suggestion-tags">${names.map(name => chip(name)).join('')}</div><div class="suggestion-actions"><button type="button" class="primary" data-suggestion-accept>Accept</button><button type="button" class="btn" data-suggestion-feedback="like" aria-label="Like suggestion"><span aria-hidden="true">&#128077;</span> Like</button><button type="button" class="btn" data-suggestion-feedback="dislike" aria-label="Dislike and mute this suggestion"><span aria-hidden="true">&#128078;</span> Dislike</button></div>`;
  box.classList.remove('hidden'); positionSuggestion();
}

async function suggestionRequest(url, opts) {
  const result = await api(url, { ...opts, signal: AbortSignal.timeout(10000) });
  if (result?.ok !== true) throw Error(result?.error || 'Suggestion service unavailable');
  return result;
}

function setSuggestionPending(pending) {
  state.suggestionPending = pending;
  const box = $('#capability-suggestion'); if (!box) return;
  box.setAttribute('aria-busy', String(pending));
  box.querySelectorAll('button:not([data-suggestion-close])').forEach(b => b.disabled = pending || (b.hasAttribute('data-suggestion-send') && state.busy));
}

async function acceptSuggestion() {
  const suggestion = state.suggestion, box = $('#capability-suggestion');
  if (!suggestion || !box || state.suggestionPending || state.suggestionPreview) return;
  setSuggestionPending(true);
  try {
    const result = await suggestionRequest(`/api/suggestions/${encodeURIComponent(suggestion.id)}/accept`, { method: 'POST', body: JSON.stringify({ suggestion }) });
    if (typeof result.message !== 'string' || typeof result.executable !== 'boolean') throw Error('Invalid suggestion response');
    if (state.suggestion !== suggestion) return;
    const hadFocus = box.contains(document.activeElement);
    state.suggestionPreview = { message: result.message, executable: result.executable };
    box.querySelector('.suggestion-actions')?.remove();
    const panel = document.createElement('div'); panel.className = 'suggestion-preview';
    panel.innerHTML = `<label for="suggestion-message">Review and edit the message</label><textarea id="suggestion-message" rows="6"></textarea>${result.executable ? '' : '<p id="suggestion-note">Not set up yet, copy this to use elsewhere.</p>'}<div class="suggestion-actions"><button type="button" class="primary" ${result.executable ? 'data-suggestion-send' : 'data-suggestion-copy'}>${result.executable ? 'Send to assistant' : 'Copy'}</button></div>`;
    const input = panel.querySelector('textarea'); input.value = result.message;
    if (!result.executable) input.setAttribute('aria-describedby', 'suggestion-note');
    box.append(panel);
    if (hadFocus) input.focus({ preventScroll: true });
    positionSuggestion();
  } catch (e) { toast('Could not accept suggestion: ' + (e.message || e), 'error'); }
  finally { if (state.suggestion === suggestion) setSuggestionPending(false); }
}

async function useSuggestion(copy = false) {
  const suggestion = state.suggestion, preview = state.suggestionPreview;
  const input = $('#suggestion-message');
  if (!suggestion || !preview || !input || state.suggestionPending) return;
  const text = input.value.trim();
  if (!text) { toast('Enter a message first', 'error'); input.focus(); return; }
  if (!copy) {
    if (!preview.executable || state.busy) return;
    sendChat(text);
    return;
  }
  setSuggestionPending(true);
  try {
    if (!navigator.clipboard?.writeText) throw Error('Clipboard unavailable; select and copy the message');
    await navigator.clipboard.writeText(text);
    toast('Message copied', 'success');
  } catch (e) { toast('Could not copy suggestion: ' + (e.message || e), 'error'); }
  finally { if (state.suggestion === suggestion) setSuggestionPending(false); }
}

async function sendSuggestionFeedback(value) {
  const suggestion = state.suggestion, box = $('#capability-suggestion');
  if (!suggestion || !box || state.suggestionPending || !['like', 'dislike'].includes(value)) return;
  setSuggestionPending(true);
  try {
    await suggestionRequest(`/api/suggestions/${encodeURIComponent(suggestion.id)}/feedback`, { method: 'POST', body: JSON.stringify({ value, suggestion }) });
    if (state.suggestion === suggestion) {
      const hadFocus = box.contains(document.activeElement);
      box.innerHTML = `<button type="button" class="suggestion-close" data-suggestion-close aria-label="Close suggestion">&#215;</button><p class="suggestion-thanks">${value === 'dislike' ? 'Got it, I will not suggest this again' : 'Thanks for the feedback!'}</p>`;
      if (hadFocus) box.querySelector('[data-suggestion-close]')?.focus({ preventScroll: true });
      positionSuggestion();
      state.suggestionTimer = setTimeout(() => { if (state.suggestion === suggestion) clearSuggestion(); }, 2200);
    }
    if (value === 'dislike' && state.tab === 'settings') loadMutedSuggestions();
  } catch (e) { toast('Could not save suggestion feedback: ' + (e.message || e), 'error'); }
  finally {
    if (state.suggestion === suggestion) {
      setSuggestionPending(false);
    }
  }
}

$('#capability-suggestion')?.addEventListener('click', e => {
  if (e.target.closest('[data-suggestion-close]')) { clearSuggestion(); return; }
  if (e.target.closest('[data-suggestion-accept]')) acceptSuggestion();
  if (e.target.closest('[data-suggestion-send]')) useSuggestion();
  if (e.target.closest('[data-suggestion-copy]')) useSuggestion(true);
  const button = e.target.closest('[data-suggestion-feedback]');
  if (button) sendSuggestionFeedback(button.dataset.suggestionFeedback);
});
$('#capability-suggestion')?.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); clearSuggestion(); } });
window.addEventListener('resize', positionSuggestion);
window.addEventListener('scroll', positionSuggestion, true);
window.visualViewport?.addEventListener('resize', positionSuggestion);
window.visualViewport?.addEventListener('scroll', positionSuggestion);
if (typeof ResizeObserver !== 'undefined') {
  const observer = new ResizeObserver(positionSuggestion);
  ['#chat-form', '#toasts', '.chat-pane'].forEach(selector => { const node = $(selector); if (node) observer.observe(node); });
}
window.__demoSuggestion = (partial = {}) => {
  const suggestion = { id: crypto.randomUUID().replace(/-/g, ''), key: 'calendar_manager+scheduled_tasks', title: 'Would you like a daily schedule briefing?', reason: 'You keep checking your upcoming calendar events.', capabilities: ['calendar_manager', 'scheduled_tasks'], capability_names: ['Calendar manager', 'Scheduled tasks'], agent_prompt: 'Prepare a specification for a daily briefing of my upcoming calendar events. Ask me what time and which days I want it, and explain what needs to be set up.', source: 'topic', topic: 'Daily schedule', ...partial };
  showSuggestion(suggestion); return suggestion;
};

/* ================= 2. dates ================= */
const nowPhone = () => new Date(Date.now() + state.phoneOffset);
const pad = n => String(n).padStart(2, '0');
function parseTs(s) {
  if (!s) return null;
  if (s instanceof Date) return s;
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
  const d = m ? new Date(+m[1], +m[2] - 1, +m[3]) : new Date(s);
  return isNaN(d) ? null : d;
}
function isoLocal(d) { // ISO string with the local UTC offset, seconds precision
  const off = -d.getTimezoneOffset(), a = Math.abs(off);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}${off >= 0 ? '+' : '-'}${pad(Math.floor(a / 60))}:${pad(a % 60)}`;
}
const toInput = d => d ? `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}` : '';
const isoDate = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
function dayDiff(d) { const a = nowPhone(); a.setHours(0, 0, 0, 0); const b = new Date(d); b.setHours(0, 0, 0, 0); return Math.round((b - a) / 864e5); }
function fmtDay(d) {
  const n = dayDiff(d);
  if (n === 0) return 'Today'; if (n === 1) return 'Tomorrow'; if (n === -1) return 'Yesterday';
  const o = { weekday: 'short', month: 'short', day: 'numeric' };
  if (d.getFullYear() !== nowPhone().getFullYear()) o.year = 'numeric';
  return d.toLocaleDateString([], o);
}
const fmtTime = d => d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
function fmtDateTime(s) { const d = parseTs(s); return d ? `${fmtDay(d)} ${fmtTime(d)}` : (s || ''); }
function fmtHM(hm) { if (!hm) return ''; const [h, m] = hm.split(':').map(Number); const d = new Date(2000, 0, 1, h, m); return fmtTime(d); }
function relDays(n) { return n === 0 ? 'today' : n === 1 ? 'tomorrow' : n === -1 ? 'yesterday' : n > 0 ? `in ${n} days` : `${-n} days ago`; }
function fmtDuration(sec) { sec = Math.max(0, sec | 0); const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60); return h ? `${h}h ${m}m` : m ? `${m}m` : `${sec}s`; }

/* ================= 3. dialogs ================= */
function openDialog({ title, message = '', content = '', submit = 'OK', danger = false, onSubmit = null, focusCancel = false }) {
  return new Promise(resolve => {
    const d = $('#dlg');
    d.innerHTML = `<form class="dlg-in"><h3>${esc(title)}</h3>${message ? `<p>${esc(message)}</p>` : ''}${content}<div class="actions"><button type="button" class="secondary" data-x>Cancel</button><button class="primary ${danger ? 'danger' : ''}" data-ok>${esc(submit)}</button></div></form>`;
    const f = d.querySelector('form'); let done = false;
    const finish = v => { if (done) return; done = true; if (d.open) d.close(); resolve(v); };
    f.onsubmit = async e => {
      e.preventDefault();
      if (!onSubmit) return finish(Object.fromEntries(new FormData(f)));
      const ok = f.querySelector('[data-ok]'); ok.disabled = true; ok.classList.add('spin');
      try { await onSubmit(new FormData(f), f); finish(true); } catch (err) { fail(err); ok.disabled = false; ok.classList.remove('spin'); }
    };
    f.querySelector('[data-x]').onclick = () => finish(null);
    d.onclose = () => finish(null);
    d.onclick = e => { if (e.target === d) finish(null); };
    d.showModal();
    if (focusCancel) f.querySelector('[data-x]').focus();
  });
}
const confirmDialog = (title, message, submit = 'Confirm', danger = true) => openDialog({ title, message, submit, danger, focusCancel: danger }).then(Boolean);

async function jsonDialog(title, obj) {
  const r = await openDialog({ title, submit: 'Save', content: `<div class="form-grid"><label class="wide">JSON<textarea name="json" rows="12" spellcheck="false" style="font:12px var(--mono)">${esc(JSON.stringify(obj, null, 2))}</textarea></label></div>` });
  if (!r) return null;
  try { return JSON.parse(r.json); } catch { toast('That is not valid JSON', 'error'); return null; }
}

/* Form field definitions per app: k key, l label, t input type, o select options, req, wide, ph placeholder, def default */
const FIELDS = {
  messages: [
    { k: 'contact', l: 'Contact', req: 1, ph: 'e.g. Rohan' },
    { k: 'direction', l: 'Direction', t: 'select', o: [['incoming', 'Incoming (from contact)'], ['outgoing', 'Outgoing (from you)']] },
    { k: 'body', l: 'Message', t: 'textarea', req: 1, wide: 1 },
    { k: 'timestamp', l: 'Sent at', t: 'datetime-local', wide: 1 },
  ],
  calendar: [
    { k: 'title', l: 'Title', req: 1, wide: 1, ph: 'e.g. Lunch with Priya' },
    { k: 'date', l: 'Date', t: 'date', req: 1 }, { k: 'start_time', l: 'Starts', t: 'time', req: 1, def: '09:00' },
    { k: 'location', l: 'Location', ph: 'Optional' }, { k: 'end_time', l: 'Ends', t: 'time' },
    { k: 'notes', l: 'Notes', t: 'textarea', wide: 1 },
  ],
  notes: [{ k: 'title', l: 'Title', req: 1, wide: 1 }, { k: 'body', l: 'Note', t: 'textarea', wide: 1 }],
  alarms: [
    { k: 'time', l: 'Time', t: 'time', req: 1, def: '07:00' }, { k: 'repeat', l: 'Repeat', t: 'select', o: [['never', 'Never'], ['daily', 'Every day'], ['weekdays', 'Weekdays'], ['weekends', 'Weekends']] },
    { k: 'label', l: 'Label', wide: 1, ph: 'e.g. Morning run' }, { k: 'enabled', l: 'Alarm is on', t: 'checkbox', def: true, wide: 1 },
  ],
  reminders: [
    { k: 'text', l: 'Remind me to…', req: 1, wide: 1, ph: 'e.g. Call Mom' },
    { k: 'due_datetime', l: 'When', t: 'datetime-local', req: 1, wide: 1 },
    { k: 'status', l: 'Status', t: 'select', o: [['open', 'Open'], ['done', 'Done']] },
  ],
};
const NEW_TITLES = { messages: 'New message', calendar: 'New event', notes: 'New note', alarms: 'New alarm', reminders: 'New reminder' };
const EDIT_TITLES = { messages: 'Edit message', calendar: 'Edit event', notes: 'Edit note', alarms: 'Edit alarm', reminders: 'Edit reminder' };

function fieldHtml(f, item) {
  let v = item[f.k] ?? f.def ?? '';
  if (f.t === 'datetime-local') v = toInput(parseTs(v) || (f.k === 'due_datetime' && !item.id ? new Date(nowPhone().getTime() + 3600e3) : null));
  const lbl = esc(f.l) + (f.req ? ' <span class="req">*</span>' : '');
  const cls = f.wide ? 'wide' : '';
  if (f.t === 'checkbox') return `<label class="toggle ${cls}"><input type="checkbox" name="${f.k}" ${v ? 'checked' : ''}> ${lbl}</label>`;
  if (f.t === 'textarea') return `<label class="${cls}">${lbl}<textarea name="${f.k}" ${f.req ? 'required' : ''}>${esc(v)}</textarea></label>`;
  if (f.t === 'select') return `<label class="${cls}">${lbl}<select name="${f.k}">${f.o.map(([val, name]) => `<option value="${val}" ${(v || f.o[0][0]) === val ? 'selected' : ''}>${esc(name)}</option>`).join('')}</select></label>`;
  return `<label class="${cls}">${lbl}<input name="${f.k}" type="${f.t || 'text'}" value="${esc(v)}" ${f.ph ? `placeholder="${esc(f.ph)}"` : ''} ${f.req ? 'required' : ''}></label>`;
}

/* Add/Edit dialog for any app item. `preset` pre-fills a new item. */
async function editItem(app, item = null, preset = {}) {
  const base = item || { ...(app === 'calendar' ? { date: isoDate(nowPhone()) } : {}), ...preset };
  const ok = await openDialog({
    title: item ? EDIT_TITLES[app] : NEW_TITLES[app], submit: item ? 'Save changes' : 'Add',
    content: `<div class="form-grid">${FIELDS[app].map(f => fieldHtml(f, base)).join('')}</div>`,
    onSubmit: async fd => {
      const data = {};
      for (const f of FIELDS[app]) data[f.k] = f.t === 'checkbox' ? fd.has(f.k) : (fd.get(f.k) ?? '');
      if (app === 'messages' && data.timestamp) data.timestamp = isoLocal(new Date(data.timestamp));
      if (app === 'messages' && !data.timestamp) data.timestamp = isoLocal(nowPhone());
      if (app === 'alarms' && !data.label) data.label = 'Alarm';
      if (app === 'notes' && !data.body) data.body = '';
      if (item) await put(`/api/apps/${app}/${item.id}`, data); else {
        const r = await post(`/api/apps/${app}`, data);
        if (app === 'messages' && data.direction === 'incoming') noteWatcher(r.item, r);
      }
      toast(item ? 'Saved' : 'Added', 'success');
    },
  });
  if (ok) refresh();
}

/* ================= 4. tabs + phone apps ================= */
const stale = seq => seq !== state.renderSeq;
function setTab(tab) {
  state.tab = tab; state.sig = {};
  $$('#tabs [data-tab]').forEach(b => { const a = b.dataset.tab === tab; b.classList.toggle('active', a); b.setAttribute('aria-selected', a); b.tabIndex = a ? 0 : -1; });
  renderTab();
}
function refresh() { state.sig = {}; return renderTab(); }          // forced redraw
const softRefresh = () => renderTab();                              // redraws only if data changed

$('#tabs').addEventListener('click', e => { const b = e.target.closest('[data-tab]'); if (b) setTab(b.dataset.tab); });
$('#tabs').addEventListener('keydown', e => {
  if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
  const tabs = $$('#tabs [data-tab]'), i = tabs.findIndex(b => b.dataset.tab === state.tab);
  const n = tabs[(i + (e.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
  n.focus(); setTab(n.dataset.tab); e.preventDefault();
});

async function loadApp(app) { const d = await api('/api/apps/' + app); state.items[app] = d.items || []; return state.items[app]; }

async function renderTab() {
  const tab = state.tab, seq = ++state.renderSeq, p = $('#panel');
  const flush = tab === 'messages' && state.thread;
  p.classList.toggle('flush', !!flush);
  try {
    if (APPS[tab]) await renderApp(tab, p, seq);
    else await ({ settings: renderSettings, memory: renderMemory, idle: renderIdle, 'open-loops': renderLoops, proposed: renderProposed })[tab](p, seq);
  } catch (e) {
    if (!stale(seq)) p.innerHTML = `<div class="warning">Could not load this tab: ${esc(e.message)} <button class="btn" data-act="retry">Retry</button></div>`;
  }
}

async function renderApp(tab, p, seq) {
  const draw = items => {
    if (stale(seq) || sameSig(tab, items)) return;
    p.classList.remove('flush');
    ({ messages: drawMessages, calendar: drawCalendar, notes: drawNotes, alarms: drawAlarms, reminders: drawReminders })[tab](p, items);
  };
  if (state.items[tab]) draw(state.items[tab]); else p.innerHTML = skeleton();
  const items = await loadApp(tab);
  draw(items);
}

function title(tab, addLabel, count) {
  return `<div class="panel-title"><h2>${APPS[tab]}${count ? ` <span class="muted small">${count}</span>` : ''}</h2><div class="actions">${count ? `<button class="btn danger" data-act="delete-all" data-app="${tab}">Delete all</button>` : ''}<button class="primary" data-act="add" data-app="${tab}">${addLabel}</button></div></div>`;
}

/* ---- calendar ---- */
function drawCalendar(p, items) {
  const sorted = [...items].sort((a, b) => ((a.date || '') + (a.start_time || '')).localeCompare((b.date || '') + (b.start_time || '')));
  const groups = new Map();
  for (const x of sorted) { if (!groups.has(x.date)) groups.set(x.date, []); groups.get(x.date).push(x); }
  const group = ([date, list]) => {
    const d = parseTs(date), n = d ? dayDiff(d) : 0;
    return `<section class="day-group ${n < 0 ? 'past' : ''}"><div class="day-head"><b>${d ? esc(d.toLocaleDateString([], { weekday: 'long', month: 'short', day: 'numeric' })) : esc(date || 'No date')}</b><span>${esc(relDays(n))}</span></div>${list.map(x => `<article class="event"><div class="when">${esc(fmtHM(x.start_time))}${x.end_time ? ' – ' + esc(fmtHM(x.end_time)) : ''}</div><div class="what"><h3>${esc(x.title)}</h3>${x.location || x.notes ? `<p>${esc([x.location, x.notes].filter(Boolean).join(' · '))}</p>` : ''}</div><div class="row-actions"><button data-act="edit" data-app="calendar" data-id="${esc(x.id)}">Edit</button><button class="danger" data-act="delete" data-app="calendar" data-id="${esc(x.id)}">Delete</button></div></article>`).join('')}</section>`;
  };
  const all = [...groups];
  const past = all.filter(([d]) => parseTs(d) && dayDiff(parseTs(d)) < 0), upcoming = all.filter(e => !past.includes(e));
  p.innerHTML = `<div class="fade-in">${title('calendar', '+ New event', items.length)}${items.length ? upcoming.map(group).join('') + (past.length ? `<details class="mem-block"><summary>Earlier events <span class="muted small">${past.reduce((n, g) => n + g[1].length, 0)}</span></summary><div class="mem-body">${past.map(group).join('')}</div></details>` : '') : emptyState('&#128197;', 'No events yet', 'Your calendar is empty — add an event to get started.')}</div>`;
}

/* ---- notes ---- */
function drawNotes(p, items) {
  p.innerHTML = `<div class="fade-in">${title('notes', '+ New note', items.length)}${items.length ? `<div class="notes-grid">${items.map(x => `<article class="note"><h3>${esc(x.title)}</h3><p>${esc(x.body || '')}</p><div class="row-actions"><button data-act="edit" data-app="notes" data-id="${esc(x.id)}">Edit</button><button class="danger" data-act="delete" data-app="notes" data-id="${esc(x.id)}">Delete</button></div></article>`).join('')}</div>` : emptyState('&#128221;', 'No notes yet', 'Add one to jot something down.')}</div>`;
}

/* ---- alarms ---- */
const REPEAT = { never: 'Once', daily: 'Every day', weekdays: 'Weekdays', weekends: 'Weekends' };
function drawAlarms(p, items) {
  const sorted = [...items].sort((a, b) => (a.time || '').localeCompare(b.time || ''));
  p.innerHTML = `<div class="fade-in">${title('alarms', '+ New alarm', items.length)}${items.length ? sorted.map(x => `<div class="alarm ${x.enabled ? '' : 'off'}"><div class="time">${esc(fmtHM(x.time))}</div><div class="meta"><b>${esc(x.label || 'Alarm')}</b>${esc(REPEAT[x.repeat] || x.repeat || 'Once')}</div><div class="row-actions"><button data-act="edit" data-app="alarms" data-id="${esc(x.id)}">Edit</button><button class="danger" data-act="delete" data-app="alarms" data-id="${esc(x.id)}">Delete</button></div><button class="switch" role="switch" aria-checked="${!!x.enabled}" aria-label="${esc(x.label || 'Alarm')} ${x.enabled ? 'on' : 'off'}" data-act="toggle" data-app="alarms" data-id="${esc(x.id)}"></button></div>`).join('') : emptyState('&#9200;', 'No alarms yet', 'Add an alarm to wake up on time.')}</div>`;
}

/* ---- reminders ---- */
function drawReminders(p, items) {
  const now = nowPhone(), byDue = (a, b) => (a.due_datetime || '').localeCompare(b.due_datetime || '');
  const isLate = x => x.status !== 'done' && parseTs(x.due_datetime) && parseTs(x.due_datetime) < now;
  const open = items.filter(x => x.status !== 'done').sort(byDue), done = items.filter(x => x.status === 'done').sort(byDue);
  const row = x => { const d = parseTs(x.due_datetime), late = isLate(x), isDone = x.status === 'done';
    return `<div class="rem ${isDone ? 'done' : ''}"><button class="check" role="checkbox" aria-checked="${isDone}" aria-label="Mark ${esc(x.text)} ${isDone ? 'open' : 'done'}" data-act="toggle" data-app="reminders" data-id="${esc(x.id)}">${isDone ? '&#10003;' : ''}</button><div class="txt"><b>${esc(x.text)}</b><div class="due ${late ? 'overdue' : ''}">${late ? 'Overdue · ' : ''}${esc(d ? fmtDateTime(x.due_datetime) : x.due_datetime || 'No due date')}</div></div><div class="row-actions"><button data-act="edit" data-app="reminders" data-id="${esc(x.id)}">Edit</button><button class="danger" data-act="delete" data-app="reminders" data-id="${esc(x.id)}">Delete</button></div></div>`; };
  const late = open.filter(isLate), soon = open.filter(x => !isLate(x));
  p.innerHTML = `<div class="fade-in">${title('reminders', '+ New reminder', items.length)}${items.length ? (late.length ? `<div class="sub-title" style="color:var(--bad)">Overdue</div>${late.map(row).join('')}` : '') + (soon.length ? `<div class="sub-title">Upcoming</div>${soon.map(row).join('')}` : '') + (done.length ? `<div class="sub-title">Completed</div>${done.map(row).join('')}` : '') : emptyState('&#9989;', 'No reminders yet', 'Add a reminder so nothing slips.')}</div>`;
}

/* generic panel actions (add / edit / delete / toggle / delete-all / retry) */
const actions = {
  retry: () => refresh(),
  add: b => editItem(b.dataset.app),
  edit: b => editItem(b.dataset.app, state.items[b.dataset.app].find(x => x.id === b.dataset.id)),
  async delete(b) {
    if (!await confirmDialog('Delete this item?', 'This cannot be undone.', 'Delete')) return;
    await busy(b, async () => { await del(`/api/apps/${b.dataset.app}/${b.dataset.id}`); toast('Deleted', 'success'); await refresh(); });
  },
  async 'delete-all'(b) {
    const app = b.dataset.app;
    if (!await confirmDialog(`Delete all ${APPS[app].toLowerCase()}?`, `Every item in ${APPS[app]} will be removed. This cannot be undone.`, 'Delete all')) return;
    await busy(b, async () => { await del('/api/apps/' + app); if (app === 'messages') state.thread = null; toast(APPS[app] + ' cleared', 'success'); await refresh(); });
  },
  async toggle(b) {
    const app = b.dataset.app, item = state.items[app].find(x => x.id === b.dataset.id); if (!item) return;
    const upd = app === 'alarms' ? { ...item, enabled: !item.enabled } : { ...item, status: item.status === 'done' ? 'open' : 'done' };
    await busy(b, async () => { await put(`/api/apps/${app}/${item.id}`, upd); await refresh(); });
  },
};

/* ================= 5. messages (threaded chats) ================= */
function groupThreads(items) {
  const m = new Map();
  for (const x of items) { const k = x.contact || 'Unknown'; if (!m.has(k)) m.set(k, []); m.get(k).push(x); }
  for (const l of m.values()) l.sort((a, b) => (parseTs(a.timestamp) || 0) - (parseTs(b.timestamp) || 0));
  return m;
}
const lastTs = list => list.length ? list[list.length - 1].timestamp : '';
function isUnread(list) { const l = list[list.length - 1]; return !!l && l.direction === 'incoming' && (state.read[l.contact] || '') < (l.timestamp || ''); }
function markRead(contact, list) { if (!list.length) return; state.read[contact] = lastTs(list); localStorage.proactRead = JSON.stringify(state.read); }

function drawMessages(p, items) {
  if (state.thread) return drawThread(p, items);
  const threads = [...groupThreads(items)].sort((a, b) => (parseTs(lastTs(b[1])) || 0) - (parseTs(lastTs(a[1])) || 0));
  p.innerHTML = `<div class="fade-in"><div class="panel-title"><h2>Messages ${threads.length ? `<span class="muted small">${threads.length} chats</span>` : ''}</h2><div class="actions">${items.length ? '<button class="btn danger" data-act="delete-all" data-app="messages">Delete all</button>' : ''}<button class="primary" data-act="new-convo">+ New conversation</button></div></div>${threads.length ? `<div class="list">${threads.map(([c, list]) => { const l = list[list.length - 1], un = isUnread(list);
    return `<button class="contact-row" data-act="open-thread" data-contact="${esc(c)}"><span class="avatar">${initial(c)}</span><span class="contact-main"><span class="contact-top"><b>${esc(c)}</b><span>${esc(fmtDateTime(l.timestamp))}</span></span><div class="preview ${un ? 'unread' : ''}">${l.direction === 'outgoing' ? 'You: ' : ''}${esc(l.body)}</div></span>${un ? '<i class="dot" role="img" aria-label="Unread"></i>' : ''}</button>`; }).join('')}</div>` : emptyState('&#128172;', 'No conversations yet', 'Start a conversation to role-play a contact.', '<button class="primary" data-act="new-convo">+ New conversation</button>')}</div>`;
}

function bubbleHtml(x, contact) {
  const out = x.direction === 'outgoing', fromAgent = out && x.source === 'agent';
  const sys = (state.sys[x.id] || []).map(s => `<div class="sysline ${s.kind || ''}">${esc(s.text)}${s.goto ? `<button data-act="goto" data-tab="${s.goto}">View</button>` : ''}</div>`).join('');
  return `<div class="bubble-row ${out ? 'out' : 'in'}" data-id="${esc(x.id)}"><div class="bubble">${esc(x.body)}</div><div class="bubble-meta"><span>${esc(fmtDateTime(x.timestamp))}</span>${out ? `<span>· ${fromAgent ? 'Assistant' : 'You'}</span>` : ''}${fromAgent ? `<button data-act="quick-reply" title="Answer as ${esc(contact)}">Reply as ${esc(contact)}</button>` : ''}<button class="more" data-act="bubble-menu" data-id="${esc(x.id)}" aria-haspopup="menu" aria-label="Message options">&#8943;</button></div></div>${sys}`;
}
function threadBody(list, contact) {
  let html = '', lastDay = '';
  for (const x of list) {
    const d = parseTs(x.timestamp), day = d ? fmtDay(d) : '';
    if (day && day !== lastDay) { html += `<div class="day-sep">${esc(day)}</div>`; lastDay = day; }
    html += bubbleHtml(x, contact);
  }
  for (const m of state.pendingMsgs[contact] || []) html += `<div class="bubble-row ${m.direction === 'outgoing' ? 'out' : 'in'}"><div class="bubble" style="opacity:.7">${esc(m.body)}</div></div>` + (m.status ? `<div class="sysline pending">${esc(m.status)}</div>` : '');
  if (!list.length && !(state.pendingMsgs[contact] || []).length) html = emptyState('&#128172;', 'No messages yet', 'Say something below.');
  return html;
}

function drawThread(p, items) {
  const contact = state.thread, list = (groupThreads(items).get(contact) || []);
  markRead(contact, list);
  const box = p.querySelector('#thread');
  if (box && p.dataset.view === 'thread:' + contact) { // keep composer + draft; only update bubbles
    const near = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
    box.innerHTML = threadBody(list, contact);
    if (near) box.scrollTop = box.scrollHeight;
    return;
  }
  p.dataset.view = 'thread:' + contact;
  p.classList.add('flush');
  p.innerHTML = `<div class="thread-wrap fade-in"><div class="thread-head"><button class="btn" data-act="back" aria-label="Back to all chats">&#8249; Chats</button><span class="avatar">${initial(contact)}</span><h2>${esc(contact)}</h2><button class="btn" data-act="thread-menu" aria-haspopup="menu" aria-label="Conversation options">&#8943;</button></div><div class="thread" id="thread" tabindex="0" aria-label="Conversation with ${esc(contact)}">${threadBody(list, contact)}</div><form class="compose-box" id="compose"><div class="seg" role="group" aria-label="Who is speaking"><button type="button" data-mode="contact" aria-pressed="${state.mode === 'contact'}">Reply as ${esc(contact)}</button><button type="button" data-mode="asha" aria-pressed="${state.mode === 'asha'}">Send as yourself</button></div><div class="compose-row"><textarea id="compose-input" rows="2" aria-label="Message"></textarea><button class="primary" id="compose-send">Send</button></div><div class="compose-hint" id="compose-hint"></div></form></div>`;
  const ta = $('#compose-input'); ta.value = state.drafts[contact] || '';
  syncCompose();
  const th = $('#thread'); th.scrollTop = th.scrollHeight;
}
function syncCompose() {
  const c = state.thread; if (!c || !$('#compose')) return;
  $$('#compose [data-mode]').forEach(b => b.setAttribute('aria-pressed', b.dataset.mode === state.mode));
  const ta = $('#compose-input');
  ta.placeholder = state.mode === 'contact' ? `Type what ${c} replies…` : `Type a message to ${c} as yourself…`;
  $('#compose-hint').textContent = state.mode === 'contact' ? `Delivered as an incoming message from ${c}. The agent's reply watcher will check it against open loops.` : `Sent as a plain outgoing message from you. No open loop is created.`;
}

/* Build the inline "Agent noticed" lines from the response of send-incoming-message. */
function watcherLines(contact, r) {
  const notes = r.watcher || [], lines = [];
  const outcomes = (r.classifications || []).map(c => c?.outcome).filter(Boolean);
  const cls = notes.filter(n => n.type === 'reply_classification');
  if (outcomes.length) {
    const sum = (r.proposed || []).map(a => a.summary).filter(Boolean);
    lines.push({ text: `Agent noticed: classified as ${outcomes.join(', ')} → ${r.proposed.length} proposal${r.proposed.length > 1 ? 's' : ''} created${sum.length ? ' (' + sum.join(' / ') + ')' : ''}`, goto: 'proposed' });
  } else if (cls.length) {
    lines.push({ text: 'Agent noticed: ' + (/classified as (\w+)/.exec(cls[0].text)?.[0] || 'reply classified') + ' → no action needed' });
  } else lines.push({ text: `No open loop was waiting on ${contact}, so the agent took no action.`, kind: '' });
  return lines;
}
function noteWatcher(item, r) { if (item && r) state.sys[item.id] = watcherLines(item.contact, r); }

async function submitCompose() {
  const contact = state.thread, ta = $('#compose-input'), body = ta.value.trim();
  if (!contact || !body || state.sending) return;
  const btn = $('#compose-send'), mode = state.mode;
  state.sending = true; btn.disabled = true; btn.classList.add('spin'); ta.value = ''; state.drafts[contact] = '';
  const pend = { direction: mode === 'contact' ? 'incoming' : 'outgoing', body, status: mode === 'contact' ? 'Agent is checking the reply…' : '' };
  (state.pendingMsgs[contact] ||= []).push(pend); drawThread($('#panel'), state.items.messages || []);
  const th = $('#thread'); if (th) th.scrollTop = th.scrollHeight;
  try {
    if (mode === 'contact') {
      const r = await post('/api/phone/send-incoming-message', { contact, body });
      noteWatcher(r.item, r);
      toast('Reply delivered', 'success');
    } else {
      await post('/api/apps/messages', { contact, body, direction: 'outgoing', timestamp: isoLocal(nowPhone()), source: 'asha_ui' });
    }
  } catch (e) { fail(e); ta.value = body; state.drafts[contact] = body; }
  finally {
    state.pendingMsgs[contact] = (state.pendingMsgs[contact] || []).filter(m => m !== pend);
    state.sending = false; const b2 = $('#compose-send'); if (b2) { b2.disabled = false; b2.classList.remove('spin'); }
    await loadApp('messages').catch(() => {}); state.sig = {};
    if (state.tab === 'messages') drawThread($('#panel'), state.items.messages || []);
    const t2 = $('#thread'); if (t2) t2.scrollTop = t2.scrollHeight; $('#compose-input')?.focus();
    pollNotifications();
  }
}

function closeMenu() { $('#ctx-menu')?.remove(); }
function showMenu(anchor, entries) {
  closeMenu();
  const m = document.createElement('div'); m.id = 'ctx-menu'; m.className = 'menu'; m.setAttribute('role', 'menu');
  m.innerHTML = entries.map(([id, label, cls]) => `<button role="menuitem" data-m="${id}" class="${cls || ''}">${esc(label)}</button>`).join('');
  document.body.append(m);
  const r = anchor.getBoundingClientRect();
  m.style.position = 'fixed'; m.style.top = Math.min(r.bottom + 4, innerHeight - m.offsetHeight - 8) + 'px'; m.style.left = Math.max(8, Math.min(r.left - 60, innerWidth - m.offsetWidth - 8)) + 'px';
  m.querySelector('button').focus();
  return new Promise(res => { m.onclick = e => { const b = e.target.closest('[data-m]'); if (b) { closeMenu(); res(b.dataset.m); } }; m._res = res; });
}
document.addEventListener('click', e => { if (!e.target.closest('#ctx-menu') && !e.target.closest('[data-act="bubble-menu"],[data-act="thread-menu"]')) closeMenu(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeMenu(); });

Object.assign(actions, {
  'open-thread'(b) { state.thread = b.dataset.contact; refresh(); },
  back() { state.thread = null; $('#panel').dataset.view = ''; refresh(); },
  goto(b) { setTab(b.dataset.tab); },
  'quick-reply'() { state.mode = 'contact'; syncCompose(); $('#compose-input')?.focus(); },
  async 'new-convo'() {
    const contacts = [...groupThreads(state.items.messages || []).keys()];
    await openDialog({
      title: 'New conversation', submit: 'Send',
      content: `<div class="form-grid"><label class="wide">Contact<input name="contact" required list="contact-opts" placeholder="e.g. Rohan"><datalist id="contact-opts">${contacts.map(c => `<option value="${esc(c)}">`).join('')}</datalist></label><label class="wide">Message<textarea name="body" required></textarea></label><label class="wide">Who is sending?<select name="mode"><option value="contact">The contact (incoming message — triggers the agent watcher)</option><option value="asha">You (plain outgoing message)</option></select></label></div>`,
      onSubmit: async fd => {
        const contact = fd.get('contact').trim(), body = fd.get('body').trim();
        if (fd.get('mode') === 'contact') { const r = await post('/api/phone/send-incoming-message', { contact, body }); noteWatcher(r.item, r); }
        else await post('/api/apps/messages', { contact, body, direction: 'outgoing', timestamp: isoLocal(nowPhone()), source: 'asha_ui' });
        state.thread = contact; state.mode = fd.get('mode'); toast('Message sent', 'success');
      },
    }).then(ok => ok && refresh());
  },
  async 'bubble-menu'(b) {
    const choice = await showMenu(b, [['edit', 'Edit'], ['delete', 'Delete', 'danger']]);
    const item = (state.items.messages || []).find(x => x.id === b.dataset.id); if (!item) return;
    if (choice === 'edit') editItem('messages', item);
    if (choice === 'delete' && await confirmDialog('Delete this message?', 'This cannot be undone.', 'Delete')) { await del('/api/apps/messages/' + item.id).catch(fail); refresh(); }
  },
  async 'thread-menu'(b) {
    const choice = await showMenu(b, [['add', 'Add message…'], ['del', 'Delete conversation', 'danger']]);
    const c = state.thread;
    if (choice === 'add') editItem('messages', null, { contact: c, direction: 'incoming' });
    if (choice === 'del' && await confirmDialog(`Delete conversation with ${c}?`, 'All messages with this contact will be removed.', 'Delete')) {
      for (const x of (state.items.messages || []).filter(x => x.contact === c)) await del('/api/apps/messages/' + x.id).catch(() => {});
      state.thread = null; $('#panel').dataset.view = ''; toast('Conversation deleted', 'success'); refresh();
    }
  },
});

$('#panel').addEventListener('click', e => {
  const m = e.target.closest('[data-mode]');
  if (m) { state.mode = m.dataset.mode; syncCompose(); $('#compose-input')?.focus(); return; }
  const b = e.target.closest('[data-act]'); if (!b || !actions[b.dataset.act]) return;
  Promise.resolve(actions[b.dataset.act](b)).catch(fail);
});
$('#panel').addEventListener('submit', e => { if (e.target.id === 'compose') { e.preventDefault(); submitCompose(); } });
$('#panel').addEventListener('keydown', e => {
  if (e.target.id === 'compose-input' && e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); submitCompose(); }
});
$('#panel').addEventListener('input', e => { if (e.target.id === 'compose-input' && state.thread) state.drafts[state.thread] = e.target.value; });

/* ================= 6. agent tabs ================= */
const kvList = obj => { const e = Object.entries(obj || {}).filter(([, v]) => v !== '' && v != null && !(Array.isArray(v) && !v.length)); return e.length ? `<dl class="kv">${e.map(([k, v]) => `<dt>${esc(k.replace(/_/g, ' '))}</dt><dd>${esc(typeof v === 'object' ? JSON.stringify(v) : v)}</dd>`).join('')}</dl>` : ''; };

async function renderLoops(p, seq) {
  if (!state.loops) p.innerHTML = skeleton();
  const d = await api('/api/open-loops'); if (stale(seq)) return; state.loops = d.items;
  const cls = { open: 'warn', replied: 'good', closed: '' };
  p.innerHTML = `<div class="fade-in"><div class="panel-title"><h2>Open loops <span class="muted small">${d.items.length}</span></h2></div>${d.items.length ? d.items.map(x => `<article class="card"><div style="display:flex;justify-content:space-between;gap:10px"><h3>${esc(x.contact)} ${chip(x.status, cls[x.status] || '')}${x.last_classification ? ' ' + chip('reply: ' + x.last_classification.outcome, 'good') : ''}</h3><div class="row-actions">${x.status !== 'closed' ? `<button data-act="close-loop" data-id="${x.id}">Close</button>` : ''}<button class="danger" data-act="delete-loop" data-id="${x.id}">Delete</button></div></div><p class="muted small" style="margin:6px 0">Waiting for: ${esc(x.intent || '—')}</p>${x.sent_message ? `<p style="margin:4px 0;border-left:3px solid var(--line);padding-left:10px;color:var(--ink2)">${esc(x.sent_message)}</p>` : ''}<small class="muted">Created ${esc(fmtDateTime(x.created_at))} · follow up after ${x.follow_up_after_hours}h${x.nudged ? ' · nudged' : ''}</small>${x.last_classification?.detail ? `<p class="small" style="margin:6px 0 0">${esc(x.last_classification.detail)}</p>` : ''}</article>`).join('') : emptyState('&#128260;', 'No open loops', 'When the assistant sends a message that needs a reply, it shows up here.')}</div>`;
}
Object.assign(actions, {
  'close-loop': b => busy(b, async () => { await post(`/api/open-loops/${b.dataset.id}/close`); toast('Loop closed', 'success'); await refresh(); }),
  async 'delete-loop'(b) { if (await confirmDialog('Delete this open loop?', 'This cannot be undone.', 'Delete')) await busy(b, async () => { await del('/api/open-loops/' + b.dataset.id); await refresh(); }); },
});

const KIND = { calendar_event: 'Calendar event', note: 'Note', reminder: 'Reminder', message_draft: 'Message draft' };
function proposalDetails(item) {
  if (item.kind !== 'calendar_event') return kvList(item.payload);
  const payload = item.payload || {}, missing = !payload.date || !payload.start_time;
  return (missing ? '<p class="muted small">Fill in the date and start time before adding this event.</p>' : '') + kvList({ ...payload, date: payload.date || 'Not specified', start_time: payload.start_time || 'Not specified', end_time: payload.end_time || 'Not specified (optional)' });
}
async function renderProposed(p, seq) {
  if (!state.proposed) p.innerHTML = skeleton();
  const d = await api('/api/proposed'); if (stale(seq)) return; state.proposed = d.items; updateProposedBadge(d.items);
  const rank = { proposed: 0, accepted: 1, dismissed: 2 }, items = [...d.items].sort((a, b) => (rank[a.status] ?? 3) - (rank[b.status] ?? 3));
  const st = { proposed: 'warn', accepted: 'good', dismissed: '' };
  p.innerHTML = `<div class="fade-in"><div class="panel-title"><h2>Proposed <span class="muted small">${d.items.filter(x => x.status === 'proposed').length} waiting</span></h2></div>${items.length ? items.map(x => `<article class="card"><div style="display:flex;justify-content:space-between;gap:10px;align-items:flex-start"><div><h3>${esc(x.summary)}</h3><div style="margin:6px 0">${chip(KIND[x.kind] || x.kind)} ${chip(x.status, st[x.status] || '')} <small class="muted">${esc(fmtDateTime(x.created_at))}</small></div></div>${x.status === 'proposed' ? `<div class="row-actions"><button class="primary" data-act="prop" data-do="accept" data-id="${x.id}">${x.kind === 'message_draft' ? 'Review &amp; send' : 'Add'}</button><button data-act="prop" data-do="edit" data-id="${x.id}">Edit</button><button data-act="prop" data-do="dismiss" data-id="${x.id}">Dismiss</button></div>` : ''}</div>${proposalDetails(x)}</article>`).join('') : emptyState('&#128161;', 'Nothing proposed yet', 'When a contact replies to a message the agent sent, its suggestions are staged here for you to approve.')}</div>`;
}
function updateProposedBadge(items) { const n = items.filter(x => x.status === 'proposed').length, el = $('#proposed-count'); el.textContent = n; el.classList.toggle('hidden', !n); }
async function proposalAction(id, act, btn) {
  const item = (state.proposed || []).find(x => x.id === id) || (await api('/api/proposed')).items.find(x => x.id === id); if (!item) return;
  let data = {};
  if (act === 'edit' || (act === 'accept' && item.kind === 'calendar_event' && (!item.payload.date || !item.payload.start_time))) {
    const payload = item.kind === 'calendar_event'
      ? await openDialog({ title: 'Event details', submit: 'Save', content: `<div class="form-grid">${FIELDS.calendar.map(f => fieldHtml({ ...f, def: '' }, item.payload)).join('')}</div>` })
      : await jsonDialog('Edit proposal', item.payload);
    if (!payload) return;
    data.payload = item.kind === 'calendar_event' ? { ...item.payload, ...payload } : payload;
  }
  await busy(btn, async () => {
    if (act === 'accept' && data.payload) await post(`/api/proposed/${id}/edit`, data);
    const r = await post(`/api/proposed/${id}/${act}`, data);
    if (r.requires_confirmation) {
      if (!await confirmDialog('Send this message?', `To ${r.payload.to}: "${r.payload.body}"`, 'Send', false)) return;
      await post(`/api/proposed/${id}/send-confirmed`, { confirmed: true, payload: r.payload });
    }
    toast(act === 'accept' ? 'Done' : act === 'edit' ? 'Proposal updated' : 'Dismissed', 'success');
    await refresh(); loadProposedBadge();
  });
}
actions.prop = b => proposalAction(b.dataset.id, b.dataset.do, b);
async function loadProposedBadge() { try { updateProposedBadge((await api('/api/proposed')).items); } catch { } }

/* memory */
function dedupeFacts(facts) {
  const seen = new Set(), groups = new Map(); let dups = 0;
  for (const f of facts) {
    const key = JSON.stringify([f.entity, f.entity_type, f.attributes, f.relationship]);
    if (seen.has(key)) { dups++; continue; } seen.add(key);
    const g = (f.entity || '?').toLowerCase(); if (!groups.has(g)) groups.set(g, []); groups.get(g).push(f);
  }
  return { groups: [...groups.values()], dups };
}
const memBlock = (title, count, body, open = false, extra = '') => `<details class="mem-block" ${open ? 'open' : ''}><summary>${esc(title)} <span class="chip">${count}</span> ${extra}</summary><div class="mem-body">${body}</div></details>`;
function knowledgeItem(x) {
  const m = x.metadata || {}, long = (x.content || '').length > 320;
  return `<div class="mem-item"><div style="margin-bottom:4px">${m.topic ? chip(m.topic) + ' ' : ''}${m.tier ? chip(m.tier) + ' ' : ''}${x.time_to_expiry_seconds != null ? chip('expires in ' + fmtDuration(x.time_to_expiry_seconds), 'warn') : ''}</div>${long ? `<details><summary>${esc(x.content.slice(0, 280))}…</summary>${esc(x.content)}</details>` : esc(x.content)}${jsonView(m, 'metadata')}</div>`;
}
function drawMemory(sections, staged) {
  const { profile, facts, volatile, pointers, procedures } = sections;
  const dd = dedupeFacts(facts.items || []);
  const factHtml = dd.groups.length ? dd.groups.map(rows => `<div class="entity"><h4>${esc(rows[0].entity)} ${chip(rows[0].entity_type || 'entity')} ${rows[0].relationship ? `<span class="muted small">${esc(rows[0].relationship)}</span>` : ''}</h4>${rows.map(r => kvList(r.attributes) || '<div class="muted small">No attributes yet</div>').join('<hr style="border:0;border-top:1px dashed var(--line)">')}</div>`).join('') : '<div class="muted">No facts stored.</div>';
  const pr = profile.profile || {}, prFilled = Object.entries(pr).filter(([k, v]) => v && !['user_id', 'created_at', 'updated_at'].includes(k) && !(Array.isArray(v) && !v.length));
  const list = (r, empty) => (r.items || []).length ? r.items.map(knowledgeItem).join('') : `<div class="muted">${empty}</div>`;
  return memBlock('Profile', prFilled.length, (profile.ok === false ? `<div class="warning">${esc(profile.warning || profile.error)}</div>` : '') + (prFilled.length ? kvList(Object.fromEntries(prFilled)) : '<div class="muted">Nothing learned about the user yet.</div>') + jsonView(pr, 'raw JSON'), true)
    + memBlock('Facts', `${dd.groups.length} entities`, factHtml + jsonView(facts.items || [], 'raw JSON'), true, dd.dups ? `<span class="muted small">${dd.dups} duplicate row${dd.dups > 1 ? 's' : ''} hidden</span>` : '')
    + memBlock('Volatile (expiring)', (volatile.items || []).length, list(volatile, 'No volatile memories.'))
    + memBlock('Pointers', (pointers.items || []).length, list(pointers, 'No pointers.'))
    + memBlock('Procedures', (procedures.items || []).length, list(procedures, 'No procedures learned yet.'))
    + memBlock('Staged (not yet saved)', staged.length, staged.length ? staged.map(x => `<div class="mem-item"><b>${esc(x.summary)}</b>${jsonView(x.payload, 'payload')}</div>`).join('') : '<div class="muted">Nothing staged.</div>');
}
async function renderMemory(p, seq) {
  const shell = () => `<div class="panel-title"><h2>Memory</h2><div class="actions"><button class="btn" data-act="mem-reload">Reload</button></div></div><form id="mem-search-form" style="display:flex;gap:8px;margin-bottom:14px"><input id="memory-search" placeholder="Search the vector store…" aria-label="Search memory"><button class="btn">Search</button></form><div id="mem-results"></div><div id="memory-content"></div>`;
  p.innerHTML = `<div class="fade-in">${shell()}</div>`;
  const out = $('#memory-content');
  if (state.mem) out.innerHTML = drawMemory(state.mem.sections, state.mem.staged); else out.innerHTML = skeleton();
  const names = ['profile', 'facts', 'volatile', 'pointers', 'procedures'];
  const [res, staged] = await Promise.all([Promise.all(names.map(n => api('/api/memory/' + n).catch(e => ({ ok: false, error: e.message, items: [] })))), api('/api/proposed')]);
  if (stale(seq)) return;
  state.mem = { sections: Object.fromEntries(names.map((n, i) => [n, res[i]])), staged: staged.items.filter(x => x.status === 'proposed') };
  const open = $$('#memory-content details.mem-block').map(d => d.open);
  out.innerHTML = drawMemory(state.mem.sections, state.mem.staged);
  if (open.length === $$('#memory-content details.mem-block').length) $$('#memory-content details.mem-block').forEach((d, i) => d.open = open[i]);
}
actions['mem-reload'] = b => busy(b, () => refresh());
$('#panel').addEventListener('submit', async e => {
  if (e.target.id !== 'mem-search-form') return; e.preventDefault();
  const q = $('#memory-search').value.trim(); if (!q) return;
  const btn = e.target.querySelector('button');
  await busy(btn, async () => { const d = await api('/api/memory/search?query=' + encodeURIComponent(q)); $('#mem-results').innerHTML = `<details class="mem-block" open><summary>Search results <span class="chip">${(d.items || []).length}</span></summary><div class="mem-body">${(d.items || []).map(x => `<div class="mem-item">${esc(x.summary || '')}<br>${esc(x.content)}</div>`).join('') || '<div class="muted">No matches.</div>'}</div></details>`; });
});

/* idle */
async function renderIdle(p, seq) {
  if (!state.idle) p.innerHTML = skeleton();
  const d = await api('/api/idle/state'); if (stale(seq)) return; state.idle = d;
  p.innerHTML = `<div class="fade-in"><div class="panel-title"><h2>Idle-time <span class="chip ${d.running ? 'warn' : ''}">${d.running ? 'running' : 'idle'}</span></h2><div class="actions"><button class="btn" data-act="idle-reload">Refresh</button><button class="secondary" data-act="idle-cancel">Cancel</button><button class="primary" data-act="idle-run">Run idle-time now</button></div></div><div id="idle-form-slot">${state.settings ? '' : skeleton()}</div><div class="sub-title">Last / current trace</div>${(d.trace || []).length ? d.trace.map(t => `<details class="trace-event"><summary>${esc(t.stage)} · ${t.ms} ms · ${t.llm_calls} LLM calls</summary><b>Input</b><pre>${esc(JSON.stringify(t.input, null, 2))}</pre><b>Output</b><pre>${esc(JSON.stringify(t.output, null, 2))}</pre></details>`).join('') : '<div class="muted">No idle run yet.</div>'}<div class="sub-title">Queue <span class="chip">${(d.queue || []).length}</span></div>${(d.queue || []).length ? jsonView(d.queue, 'show queue entries') : '<div class="muted">Queue is empty.</div>'}<div class="sub-title">Reports and delivery decisions <span class="chip">${(d.deliveries || []).length}</span></div>${(d.deliveries || []).length ? jsonView(d.deliveries, 'show deliveries') : '<div class="muted">Nothing delivered yet.</div>'}</div>`;
  const fill = s => { const slot = $('#idle-form-slot'); if (!slot || stale(seq)) return; slot.innerHTML = `<form id="idle-settings" class="settings-grid card"><label class="wide toggle"><input type="checkbox" name="idle_auto" ${s.idle_auto ? 'checked' : ''}> Automatic idle prediction</label><label>Idle after (seconds)<input name="idle_after_seconds" type="number" min="1" value="${s.idle_after_seconds}"></label><label>Push threshold<input name="push_threshold" type="number" min="0" max="100" value="${s.push_threshold}"></label><label>Queue threshold<input name="queue_threshold" type="number" min="0" max="100" value="${s.queue_threshold}"></label><label>Evaluator threshold<input name="evaluator_threshold" type="number" min="0" max="100" value="${s.evaluator_threshold}"></label><div class="wide"><button class="secondary">Save idle settings</button></div></form>`; };
  if (state.settings) fill(state.settings); else loadSettings().then(fill).catch(() => { $('#idle-form-slot').innerHTML = '<div class="warning">Could not load settings.</div>'; });
}
Object.assign(actions, {
  'idle-reload': b => busy(b, () => refresh()),
  'idle-run': b => busy(b, async () => { await post('/api/idle/run'); toast('Idle run finished', 'success'); await refresh(); }),
  'idle-cancel': b => busy(b, async () => { await post('/api/idle/cancel'); toast('Idle run cancel requested'); }),
});
$('#panel').addEventListener('submit', async e => {
  if (e.target.id !== 'idle-settings') return; e.preventDefault();
  const x = Object.fromEntries(new FormData(e.target)); x.idle_auto = e.target.elements.idle_auto.checked;
  for (const k of ['idle_after_seconds', 'push_threshold', 'queue_threshold', 'evaluator_threshold']) x[k] = Number(x[k]);
  await busy(e.target.querySelector('button'), async () => { const s = await put('/api/settings', x); state.settings = { ...state.settings, ...s }; toast('Idle settings saved', 'success'); });
});

/* ================= 7. settings + data controls ================= */
function loadSettings(force = false) {
  if (state.settings && !force) return Promise.resolve(state.settings);
  state.settingsLoading ||= api('/api/settings').then(s => { state.settings = s; status(s.status); return s; }).finally(() => { state.settingsLoading = null; });
  return state.settingsLoading;
}
function status(s) {
  $('#status-dot').style.background = s?.reachable && s?.model_available ? '#2f8f5b' : '#c0392b';
  $('#model-name').textContent = state.settings?.model || 'Ollama';
  $('#model-name').title = s?.warning || 'Ollama connected';
  $('#status-message').textContent = !s ? '' : !s.reachable ? 'Ollama not reachable' : !s.model_available ? 'Model missing · pull it' : '';
}

const FRESH_ALL = ['phone_seed', 'memory', 'chat', 'agent_state'];
async function freshStart(btn) {
  if (!await confirmDialog('Fresh start?', 'Everything is reset: agent memory, chat history, open loops, proposed items, idle queue, reports and notifications are deleted, the phone clock returns to real time, and the phone apps are re-seeded with the sample data. This cannot be undone.', 'Start fresh')) return;
  await busy(btn, async () => {
    const r = await post('/api/data/clear', { scopes: ['fresh'] });
    notes = []; unreadCount = 0;
    afterClear(FRESH_ALL); resetChat();
    await refreshClock();
    toast('Fresh start — everything was reset', 'success');
  });
}
const DATA_ACTIONS = [
  { id: 'fresh', label: 'Fresh start (reset everything)', scopes: ['fresh'], big: true, desc: 'Memory, chat, open loops, proposals, idle state, notifications and the clock offset are reset, and the phone apps are re-seeded.', msg: 'Everything is reset to the initial state.', fresh: true },
  { id: 'phone_seed', label: 'Reset phone data to seed', scopes: ['phone_seed'], desc: 'Replace Messages, Calendar, Notes, Alarms and Reminders with the original sample data. Also clears open loops, proposals and notifications.', msg: 'All phone app data will be replaced with the seed set.' },
  { id: 'phone_empty', label: 'Clear all phone data (empty apps)', scopes: ['phone_empty'], desc: 'Delete every item in all five phone apps and leave them empty.', msg: 'Every message, event, note, alarm and reminder will be deleted.' },
  { id: 'memory', label: 'Clear agent memory', scopes: ['memory'], desc: 'Facts, user profile, knowledge, volatile / pointer / procedure memories and topic history.', msg: 'The agent will forget everything it has learned (facts, profile, knowledge, volatile, pointers, procedures).' },
  { id: 'chat', label: 'Clear chat history', scopes: ['chat'], desc: 'Delete the saved assistant conversations.', msg: 'All saved chat history will be deleted.' },
  { id: 'agent_state', label: 'Clear loops, proposals and idle state', scopes: ['agent_state'], desc: 'Open loops, proposed items, idle queue, reports, deliveries and notifications.', msg: 'Open loops, proposed items, the idle queue/reports and notifications will be deleted.' },
  { id: 'all', label: 'Clear everything', scopes: ['all'], big: true, desc: 'Does all of the above. Phone apps are left empty, the agent starts with no memory and no chat.', msg: 'This wipes the phone apps (left empty), agent memory, chat history, open loops, proposals and the idle queue. It cannot be undone.' },
];
async function clearData(a, btn) {
  if (a.fresh) return freshStart(btn);
  if (!await confirmDialog(a.label + '?', a.msg + ' This cannot be undone.', a.big ? 'Clear everything' : 'Yes, continue')) return;
  await busy(btn, async () => {
    const r = await post('/api/data/clear', { scopes: a.scopes });
    afterClear(r.scopes || a.scopes);
    toast(a.label + ' — done', 'success');
  });
}
function afterClear(scopes) {
  const has = s => scopes.includes(s) || scopes.includes('all');
  const phone = has('phone_seed') || has('phone_empty') || has('agent_state');
  if (phone) { state.items = {}; state.sys = {}; state.thread = null; state.loops = state.proposed = null; state.read = {}; localStorage.proactRead = '{}'; shownNotifications.clear(); notificationCursor = ''; unreadCount = 0; $('#unread').textContent = '0'; }
  if (has('memory')) state.mem = null;
  if (has('agent_state') || phone) state.idle = null;
  if (has('chat')) resetChat();
  if (has('agent_state')) { clearSuggestion(); state.mutedSeq++; }
  $('#panel').dataset.view = '';
  refresh(); loadProposedBadge();
  if (has('agent_state') && state.tab !== 'settings') loadMutedSuggestions();
}

async function loadMutedSuggestions() {
  const seq = ++state.mutedSeq, list = $('#muted-suggestions-list');
  if (list) { list.setAttribute('aria-busy', 'true'); list.innerHTML = '<p class="muted small">Loading muted suggestions…</p>'; }
  try {
    const result = await suggestionRequest('/api/suggestions/muted');
    if (!Array.isArray(result.items)) throw Error('Invalid muted suggestions response');
    if (seq !== state.mutedSeq || !list?.isConnected) return;
    const items = result.items.filter(item => item && typeof item.key === 'string' && item.key);
    list.innerHTML = items.length ? items.map(item => `<div class="row muted-suggestion-row"><div><h3>${esc(item.title || item.key)}</h3><small>${esc(item.key.split('+').map(capabilityName).join(' + '))}${item.muted_at ? ' · Muted ' + esc(fmtDateTime(item.muted_at)) : ''}</small></div><button type="button" class="btn" data-act="unmute-suggestion" data-key="${esc(item.key)}" aria-label="Unmute ${esc(item.title || item.key)}">Unmute</button></div>`).join('') : '<p class="muted small">No muted suggestions.</p>';
  } catch (e) {
    if (seq !== state.mutedSeq) return;
    if (list?.isConnected) list.innerHTML = '<p class="muted small">Muted suggestions are unavailable. <button type="button" class="btn" data-act="reload-muted-suggestions">Retry</button></p>';
    toast('Could not load muted suggestions: ' + (e.message || e), 'error');
  } finally { if (seq === state.mutedSeq && list?.isConnected) list.removeAttribute('aria-busy'); }
}
actions['reload-muted-suggestions'] = () => loadMutedSuggestions();
actions['unmute-suggestion'] = b => busy(b, async () => {
  const key = b.dataset.key; if (!key) return;
  await suggestionRequest('/api/suggestions/muted/' + encodeURIComponent(key), { method: 'DELETE' });
  toast('Suggestion unmuted', 'success');
  await loadMutedSuggestions();
});

async function renderSettings(p, seq) {
  const s = state.settings;
  p.innerHTML = `<div class="fade-in"><div class="panel-title"><h2>Settings</h2></div><div id="settings-top">${s ? '' : skeleton()}</div><div class="sub-title">Data</div><p class="muted small" style="margin:0 0 10px">Clear test data between experiments. Each button asks for confirmation first.</p><div class="data-grid">${DATA_ACTIONS.map(a => `<div class="data-card ${a.big ? 'big' : ''}"><b>${esc(a.label)}</b><p>${esc(a.desc)}</p><button class="${a.id === 'phone_seed' ? 'secondary' : 'btn danger'}" data-act="data" data-id="${a.id}">${a.id === 'phone_seed' ? 'Reset to seed' : a.big ? 'Clear everything…' : 'Clear…'}</button></div>`).join('')}</div></div>`;
  const mutedCard = document.createElement('section');
  mutedCard.id = 'muted-suggestions-card'; mutedCard.className = 'card muted-suggestions-card';
  mutedCard.setAttribute('aria-labelledby', 'muted-suggestions-title');
  mutedCard.innerHTML = '<h3 id="muted-suggestions-title">Muted suggestions</h3><p class="muted small">Disliked combinations stay muted until you unmute them.</p><div id="muted-suggestions-list" aria-live="polite"></div>';
  $('#settings-top')?.after(mutedCard);
  loadMutedSuggestions();
  const fill = st => {
    if (stale(seq) || !$('#settings-top')) return;
    const ok = st.status.reachable && st.status.model_available;
    $('#settings-top').innerHTML = `<div id="settings-status" class="${ok ? 'status-note' : 'warning'}">${esc(st.status.warning || 'Ollama connected · model available')}</div>${st.embedding_warning ? `<div class="warning">${esc(st.embedding_warning)}</div>` : ''}<form id="settings-form" class="settings-grid"><label class="wide">Ollama endpoint<input name="endpoint" value="${esc(st.endpoint)}"></label><label>Model<span style="display:flex;gap:6px"><select name="model" id="model-select"><option>${esc(st.model)}</option></select><button type="button" class="btn" data-act="fetch-models">Fetch</button></span></label><label>Embedding model<input name="embedding_model" value="${esc(st.embedding_model)}"></label><label>Temperature<input name="temperature" type="number" min="0" max="2" step="0.1" value="${st.temperature}"></label><label>Context window (num_ctx)<input name="num_ctx" type="number" min="512" step="512" value="${st.num_ctx}"></label><label class="wide toggle"><input type="checkbox" name="auto_approve_write_self" ${st.auto_approve_write_self ? 'checked' : ''}> Auto-approve write_self actions</label><label class="wide toggle"><input type="checkbox" name="debug_trace" ${st.debug_trace !== false ? 'checked' : ''}> Record debug runs</label><label class="wide toggle"><input type="checkbox" name="suggest_enabled" ${st.suggest_enabled ? 'checked' : ''}> Capability suggestions</label><label>Topic follow-ups before suggesting<input name="suggest_topic_followups" type="number" min="1" step="1" required value="${esc(st.suggest_topic_followups ?? 2)}"></label><label>Capabilities to consider<input name="suggest_top_k" type="number" min="1" max="10" step="1" required value="${esc(st.suggest_top_k ?? 4)}"></label><div class="wide"><button class="primary">Save settings</button> <span class="hint">For embeddings run <code>ollama pull nomic-embed-text</code>; otherwise memory uses Chroma’s default embedder.</span></div></form>`;
  };
  if (s) fill(s); loadSettings().then(fill).catch(e => { $('#settings-top') && ($('#settings-top').innerHTML = `<div class="warning">${esc(e.message)}</div>`); });
}
actions.data = b => clearData(DATA_ACTIONS.find(a => a.id === b.dataset.id), b);
actions['fetch-models'] = b => busy(b, async () => {
  const d = await api('/api/ollama/models?endpoint=' + encodeURIComponent($('[name="endpoint"]').value));
  if (!d.ok) return toast('Could not fetch models: ' + d.error, 'error');
  const sel = $('#model-select'), cur = state.settings?.model; sel.innerHTML = d.models.map(m => `<option>${esc(m)}</option>`).join('');
  if (d.models.includes(cur)) sel.value = cur; else if (d.models.includes('gemma4:e4b')) sel.value = 'gemma4:e4b';
  toast(`${d.models.length} models found`, 'success');
});
$('#panel').addEventListener('submit', async e => {
  if (e.target.id !== 'settings-form') return; e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target)); d.temperature = Number(d.temperature); d.num_ctx = Number(d.num_ctx); d.auto_approve_write_self = e.target.elements.auto_approve_write_self.checked;
  d.debug_trace = e.target.elements.debug_trace.checked; d.suggest_enabled = e.target.elements.suggest_enabled.checked; d.suggest_topic_followups = Number(d.suggest_topic_followups); d.suggest_top_k = Number(d.suggest_top_k);
  if (!Number.isInteger(d.suggest_topic_followups) || d.suggest_topic_followups < 1 || !Number.isInteger(d.suggest_top_k) || d.suggest_top_k < 1 || d.suggest_top_k > 10) return toast('Use whole numbers: topic follow-ups at least 1, capabilities from 1 to 10', 'error');
  await busy(e.target.querySelector('.primary'), async () => { const out = await put('/api/settings', d); state.settings = { ...state.settings, ...out }; toast('Settings saved', 'success'); status(out.status); });
});
$('#retry-ollama').onclick = e => busy(e.currentTarget, async () => { const s = await loadSettings(true); toast(s.status.warning || 'Ollama connected', s.status.reachable ? 'success' : 'error'); });

/* ================= 8. chat ================= */
function renderMd(text) {
  const lines = esc(text || '').split('\n'), out = []; let list = null, para = [];
  const inline = s => s.replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>').replace(/(^|[\s(])\*([^*\s][^*]*)\*(?=[\s).,!?:;]|$)/g, '$1<em>$2</em>');
  const flushP = () => { if (para.length) { out.push('<p>' + para.map(inline).join('<br>') + '</p>'); para = []; } };
  const flushL = () => { if (list) { out.push(`<${list.t}>${list.items.map(i => '<li>' + inline(i) + '</li>').join('')}</${list.t}>`); list = null; } };
  for (const raw of lines) {
    const ul = /^\s*[-*•]\s+(.*)$/.exec(raw), ol = /^\s*\d+[.)]\s+(.*)$/.exec(raw), h = /^\s*#{1,4}\s+(.*)$/.exec(raw);
    if (ul || ol) { flushP(); const t = ul ? 'ul' : 'ol'; if (!list || list.t !== t) { flushL(); list = { t, items: [] }; } list.items.push((ul || ol)[1]); }
    else if (h) { flushP(); flushL(); out.push('<h4>' + inline(h[1]) + '</h4>'); }
    else if (!raw.trim()) { flushP(); flushL(); }
    else { flushL(); para.push(raw); }
  }
  flushP(); flushL(); return out.join('');
}
const traceBtn = n => `<button class="trace-link">Agent trace · ${n} stages</button>`;
function scrollChat() { const m = $('#messages'); m.scrollTop = m.scrollHeight; }
function addMessage(role, content, trace, runId) {
  const d = document.createElement('div'); d.className = 'message ' + role;
  d.innerHTML = (role === 'assistant' ? renderMd(content) : esc(content)) + (trace ? traceBtn(trace.length) : '');
  if (trace) d.querySelector('.trace-link').onclick = () => showTrace(trace, runId);
  $('#messages').append(d); scrollChat(); return d;
}
function resetChat() { clearSuggestion(); state.session = localStorage.proactSession = crypto.randomUUID(); $('#messages').innerHTML = ''; $('#trace-drawer').classList.add('hidden'); }
function showTrace(trace, runId) {
  const d = $('#trace-drawer');
  d.innerHTML = `<div class="panel-title"><h2>Agent trace</h2><button class="quiet" data-close-trace>Close</button></div>${trace.map(t => `<details class="trace-event" open><summary>${esc(t.stage)} · ${t.ms} ms · ${t.llm_calls} LLM calls</summary><b>Input</b><pre>${esc(JSON.stringify(t.input, null, 2))}</pre><b>Output</b><pre>${esc(JSON.stringify(t.output, null, 2))}</pre></details>`).join('')}`;
  if (runId) { const link = document.createElement('a'); link.href = '/debug#' + encodeURIComponent(runId); link.textContent = 'Open this run in Debug'; d.prepend(link); }
    d.classList.remove('hidden'); d.querySelector('[data-close-trace]').onclick = () => d.classList.add('hidden');
}
const working = stage => `<div class="working"><span class="dots"><i></i><i></i><i></i></span><span>${stage ? 'Working · ' + esc(stage) : 'Thinking…'}</span></div>`;

async function sendChat(text) {
  if (state.busy) return; state.busy = true;
  clearSuggestion();
  const suggestionSession = state.session, chatTurn = ++state.chatTurn;
  let replied = false;
  const releaseChat = () => {
    if (chatTurn !== state.chatTurn) return;
    state.busy = false; setSuggestionPending(state.suggestionPending);
    $('#chat-send').disabled = false; $('#chat-send').classList.remove('spin');
  };
  addMessage('user', text); $('#chat-input').value = ''; $('#chat-send').disabled = true; $('#chat-send').classList.add('spin');
  const assistant = addMessage('assistant', ''); assistant.innerHTML = working(''); let trace = [], runId = null;
  const bindTrace = () => { const b = assistant.querySelector('.trace-link'); if (b) b.onclick = () => showTrace(trace, runId); };
  try {
    const r = await fetch('/api/chat', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ message: text, session_id: state.session }) });
    if (!r.ok) throw Error((await r.json().catch(() => ({}))).detail || r.statusText);
    const reader = r.body.getReader(), dec = new TextDecoder(); let buf = '';
    while (true) {
      const { value, done } = await reader.read(); if (done) break;
      buf += dec.decode(value, { stream: true }); const packets = buf.split('\n\n'); buf = packets.pop();
      for (const packet of packets) {
        const line = packet.split('\n').find(x => x.startsWith('data: ')); if (!line) continue;
        const e = JSON.parse(line.slice(6));
        if (state.session === suggestionSession && chatTurn === state.chatTurn) {
          if (e.type === 'suggestion') showSuggestion(e.suggestion);
        }
        if (e.type === 'trace') { trace.push(e.trace); assistant.innerHTML = working(e.trace.stage) + traceBtn(trace.length); bindTrace(); if (!$('#trace-drawer').classList.contains('hidden')) showTrace(trace, runId); }
        if (e.type === 'confirmation') renderConfirmation(assistant, e);
        if (e.type === 'final') { runId = e.debug_run_id; replied = true; releaseChat(); trace = e.trace || []; assistant.innerHTML = renderMd(e.answer) + traceBtn(trace.length); bindTrace(); }
        if (e.type === 'error' && !replied) assistant.innerHTML = `<span style="color:var(--bad)">Error: ${esc(e.error)}</span>`;
        scrollChat();
      }
    }
  } catch (e) { if (!replied) assistant.innerHTML = `<span style="color:var(--bad)">Could not reach the assistant: ${esc(e.message)}</span>`; }
  finally { releaseChat(); state.mem = null; state.loops = state.proposed = null; refresh(); loadProposedBadge(); pollNotifications(); }
}
function renderConfirmation(node, e) {
  node.innerHTML = `Action needs approval<div class="confirm-card"><strong>${esc(e.card.tool)} · ${esc(e.card.kind)}</strong>${kvList(e.card.args) || ''}${jsonView(e.card.args, 'arguments JSON')}<div class="confirm-actions"><button class="primary" data-confirm="approve">Approve</button><button class="secondary" data-confirm="edit">Edit</button><button class="secondary" data-confirm="reject">Reject</button></div></div>`;
  node.querySelectorAll('[data-confirm]').forEach(b => b.onclick = async () => {
    let args = e.card.args;
    if (b.dataset.confirm === 'edit') { const a = await jsonDialog('Edit arguments', args); if (!a) return; args = a; }
    await busy(b, async () => { await post('/api/confirm/' + e.id, { decision: b.dataset.confirm, args }); node.querySelector('.confirm-card').innerHTML = 'Response sent · ' + b.dataset.confirm; });
  });
}
$('#chat-form').onsubmit = e => { e.preventDefault(); const t = $('#chat-input').value.trim(); if (t) sendChat(t); };
$('#chat-input').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('#chat-form').requestSubmit(); } });
$('#new-chat').onclick = () => { resetChat(); toast('New session started'); };
$('#clear-chat').onclick = async e => {
  if (!await confirmDialog('Clear chat history?', 'All saved chat conversations will be deleted.', 'Clear')) return;
  busy(e.currentTarget, async () => { await post('/api/data/clear', { scopes: ['chat'] }); resetChat(); toast('Chat history cleared', 'success'); });
};

/* ================= 9. clock + notifications ================= */
const shownNotifications = new Set(); let notificationCursor = '', unreadCount = 0, firstPoll = true, notes = [];
async function refreshClock() {
  try {
    const c = await api('/api/clock'); state.phoneOffset = new Date(c.phone_time) - Date.now();
    $('#phone-time').textContent = new Date(c.phone_time).toLocaleString([], { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }) + (c.is_mocked ? ' (mocked)' : '');
    const s = await api('/api/idle/state'), set = state.settings; syncIdleMode();
    $('#idle-countdown').textContent = set ? (set.idle_auto ? '· ' + (s.chat_active ? 'idle paused (chat active)' : s.confirmation_pending ? 'idle paused (confirmation pending)' : 'idle run in ' + Math.max(0, Math.ceil(set.idle_after_seconds - s.idle_seconds)) + ' s') : '') : '';
    if (++state.lastClock % 4 === 0) loadProposedBadge();
  } catch { }
  pollNotifications();
}
async function pollNotifications() {
  try {
    const nd = await api('/api/notifications?since_id=' + encodeURIComponent(notificationCursor)), fresh = [];
    for (const n of nd.items || []) {
      notificationCursor = n.id; if (shownNotifications.has(n.id)) continue;
      shownNotifications.add(n.id); fresh.push(n); notes.push(n); unreadCount++;
      if (!firstPoll) toast('Notification: ' + n.text);
      if (n.type === 'idle_push' || n.type === 'proposed') {
        const m = addMessage('assistant', n.text);
        m.insertAdjacentHTML('beforeend', n.artifact_id
          ? `<div class="row-actions" style="margin-top:8px"><button class="primary" data-notify-add="${n.artifact_id}">Add</button><button data-notify-edit="${n.artifact_id}">Edit</button><button data-notify-ask="${n.artifact_id}">Ask more</button><button data-notify-dismiss="${n.artifact_id}">Dismiss</button></div>`
          : `<div class="row-actions" style="margin-top:8px"><button data-idle-ask="${esc(n.topic || 'this suggestion')}">Ask more</button><button data-idle-dismiss="${n.id}">Dismiss</button></div>`);
      }
    }
    if (firstPoll && fresh.length) toast(`${fresh.length} earlier notification${fresh.length > 1 ? 's' : ''} loaded`);
    firstPoll = false; notes = notes.slice(-50);
    const u = $('#unread'); u.textContent = unreadCount; u.classList.toggle('zero', !unreadCount);
    if (fresh.length) { if (['messages', 'calendar', 'reminders', 'proposed', 'open-loops'].includes(state.tab)) softRefresh(); loadProposedBadge(); }
  } catch { }
}
$('#bell').onclick = async () => {
  const tray = $('#tray'); tray.classList.toggle('hidden'); if (tray.classList.contains('hidden')) return;
  tray.innerHTML = '<h3>Notifications</h3>' + skeleton();
  const d = await api('/api/notifications').catch(() => ({ items: [] }));
  tray.innerHTML = '<h3>Notifications</h3>' + ((d.items || []).length ? d.items.slice().reverse().map(n => `<div class="note-item">${esc(n.text)}<small>${esc(n.app || n.type || '')} ${esc(fmtDateTime(n.fired_at || n.created_at || ''))}</small></div>`).join('') : '<div class="muted">No notifications.</div>');
  unreadCount = 0; $('#unread').textContent = '0'; $('#unread').classList.add('zero');
};
document.addEventListener('keydown', e => { if (e.key === 'Escape') $('#tray').classList.add('hidden'); });
$('#messages').addEventListener('click', async e => {
  const b = e.target.closest('[data-notify-add],[data-notify-dismiss],[data-notify-ask],[data-notify-edit],[data-idle-ask],[data-idle-dismiss]'); if (!b) return;
  if (b.dataset.idleDismiss) { await busy(b, async () => { await post(`/api/idle/deliveries/${b.dataset.idleDismiss}/dismiss`); b.closest('.message')?.remove(); }); return; }
  if (b.dataset.idleAsk) { sendChat('Tell me more about ' + b.dataset.idleAsk); return; }
  const id = b.dataset.notifyAdd || b.dataset.notifyDismiss || b.dataset.notifyAsk || b.dataset.notifyEdit;
  if (b.dataset.notifyAdd) await proposalAction(id, 'accept', b);
  else if (b.dataset.notifyDismiss) await proposalAction(id, 'dismiss', b);
  else if (b.dataset.notifyEdit) await proposalAction(id, 'edit', b);
  else setTab('proposed');
});
$$('[data-advance]').forEach(b => b.onclick = () => busy(b, async () => { const [k, v] = b.dataset.advance.split(':'); await post('/api/clock/advance', { [k]: Number(v) }); await refreshClock(); await refresh(); }));
$('#set-clock').onclick = e => busy(e.currentTarget, async () => { const v = $('#clock-set').value; if (!v) return toast('Pick a date and time first', 'error'); await put('/api/clock', { phone_time: new Date(v).toISOString() }); await refreshClock(); await refresh(); });
$('#fresh-start').onclick = e => freshStart(e.currentTarget);
$('#real-clock').onclick = e => busy(e.currentTarget, async () => { await put('/api/clock', { real: true }); await refreshClock(); await refresh(); });

/* ================= 10. init ================= */
async function init() {
  $$('#tabs [data-tab]').forEach(b => { b.setAttribute('aria-selected', b.dataset.tab === state.tab); b.tabIndex = b.dataset.tab === state.tab ? 0 : -1; });
  renderTab();                                                           // never wait on /api/settings (slow)
  loadSettings().then(() => { if (state.tab === 'settings') refresh(); }).catch(e => toast('Settings: ' + e.message, 'error'));
  api('/api/history/' + state.session).then(h => { for (const m of h.messages || []) addMessage(m.role, m.content, m.trace, m.debug_run_id); }).catch(fail);
  refreshClock(); setInterval(refreshClock, 2500);
  setInterval(() => loadSettings(true).catch(() => { }), 60000);
  loadProposedBadge();
}
init();

/* ================= idle mode switch (manual / auto) ================= */
function syncIdleMode() {
  const auto = !!(state.settings && state.settings.idle_auto);
  $$('#idle-mode button').forEach(b => b.setAttribute('aria-pressed', String((b.dataset.mode === 'auto') === auto)));
  const cd = $('#idle-countdown'); if (cd && !auto) cd.textContent = '· idle: manual';
}
async function setIdleMode(auto) {
  if (!state.settings) state.settings = await api('/api/settings');
  if (!!state.settings.idle_auto === auto) return;
  const prev = state.settings.idle_auto;
  state.settings.idle_auto = auto; syncIdleMode();
  try {
    const out = await put('/api/settings', { idle_auto: auto });
    state.settings = { ...state.settings, ...out };
    toast(auto ? 'Idle prediction: AUTO (runs by itself when you are idle)' : 'Idle prediction: MANUAL (only when you press Run idle now)', 'success');
    if (state.tab === 'idle') refresh();
  } catch (e) { state.settings.idle_auto = prev; toast(e.message, 'error'); }
  syncIdleMode();
}
$$('#idle-mode button').forEach(b => { b.onclick = () => setIdleMode(b.dataset.mode === 'auto'); });
$('#idle-run-now').onclick = e => busy(e.currentTarget, async () => {
  toast('Idle cycle started - it uses the GPU for about a minute', 'success');
  const r = await post('/api/idle/run');
  toast(r.ok ? 'Idle cycle finished' : (r.paused ? 'Idle cycle paused (chat or an edit was active)' : (r.error || 'Idle cycle did not run')), r.ok ? 'success' : 'error');
  if (state.tab === 'idle') refresh();
});
api('/api/settings').then(s => { state.settings = { ...(state.settings || {}), ...s }; syncIdleMode(); }).catch(() => { });
