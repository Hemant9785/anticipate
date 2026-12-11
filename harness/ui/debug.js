/* Runtime values only enter text nodes. Recorded URLs never become links. */
(() => {
  'use strict';
  const format = value => typeof value === 'string' ? value : JSON.stringify(value, null, 2);
  function node(tag, text, cls) {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = String(text);
    if (cls) el.className = cls;
    return el;
  }
  function highlight(el, text, values) {
    text = String(text ?? '');
    const ranges = [];
    for (const value of values.filter(Boolean)) {
      let pos = 0, found;
      while ((found = text.indexOf(value, pos)) !== -1) {
        ranges.push([found, found + value.length]); pos = found + value.length;
      }
    }
    ranges.sort((a, b) => a[0] - b[0]);
    let offset = 0;
    for (const [start, end] of ranges) {
      if (start < offset) continue;
      el.append(document.createTextNode(text.slice(offset, start)), node('mark', text.slice(start, end)));
      offset = end;
    }
    el.append(document.createTextNode(text.slice(offset)));
  }
  // The Node test executes these exact rendering functions with a hostile payload.
  if (typeof module !== 'undefined') { module.exports = {node, highlight}; return; }
  const $ = id => document.getElementById(id);
  let selectedRun = location.hash.slice(1), selectedStep = '', run = null, version = '', listed = null, polling = false;
  function button(text, action, cls) {
    const b = node('button', text, cls); b.type = 'button'; b.onclick = action; b.dataset.focusKey = (cls || '') + ':' + text; return b;
  }
  function endpoint(id) {
    const step = run.steps.find(s => s.id === id), end = run.endpoints.find(e => e.id === id);
    return step?.name || (end ? end.name + (end.kind === 'unresolved' ? ' (no executed step)' : '') : id);
  }
  function jump(id) {
    if (!run.steps.some(s => s.id === id)) return;
    selectedStep = id; renderFlow(); renderDetail();
    const el = $('step-' + id); el?.scrollIntoView({block: 'nearest'}); el?.focus();
  }
  function link(h, incoming) {
    const id = incoming ? h.source : h.target;
    const text = `${h.field} ${incoming ? 'from' : 'to'} ${endpoint(id)}`;
    const el = run.steps.some(s => s.id === id) ? button(text, () => jump(id), 'consumer') : node('p', text, 'consumer');
    el.append(node('span', h.status, 'badge ' + h.status)); return el;
  }
  function renderFlow() {
    $('flow').replaceChildren();
    $('run-info').textContent = `${run.kind}: ${run.title} | ${run.status} | ${run.duration_ms} ms`;
    for (const s of run.steps) {
      const b = button(s.name, () => jump(s.id), 'step' + (s.id === selectedStep ? ' selected' : ''));
      b.id = 'step-' + s.id; b.setAttribute('aria-pressed', String(s.id === selectedStep));
      b.append(node('span', `${s.status} | ${s.model_call_count} model calls | ${s.duration_ms} ms`, 'meta'));
      b.append(node('span', format(s.output ?? s.error ?? 'Waiting…').replace(/\s+/g, ' '), 'summary'));
      $('flow').append(b);
      for (const h of run.handoffs.filter(h => h.source === s.id)) {
        const arrow = link(h, false); arrow.classList.add('arrow'); $('flow').append(arrow);
      }
      if (s.no_consumer.length) $('flow').append(node('span', 'No consumer: ' + s.no_consumer.join(', '), 'meta'));
    }
  }
  function group(title) {
    const details = node('details'); details.open = true; const summary = node('summary', title); summary.dataset.focusKey = 'section:' + title; details.append(summary); $('detail').append(details); return details;
  }
  function copy(section, text) {
    section.append(button('Copy', async () => {
      try { await navigator.clipboard.writeText(text); $('status').textContent = 'Copied'; }
      catch { $('status').textContent = 'Clipboard unavailable'; }
    }, 'copy'));
  }
  function renderDetail() {
    $('detail').replaceChildren();
    const s = run.steps.find(s => s.id === selectedStep);
    if (!s) { $('detail').append(node('p', 'Select a step.')); return; }
    $('detail').append(node('h3', s.name));
    const prompt = group('Prompt'), output = group('Output');
    const needles = run.handoffs.filter(h => h.target === s.id && h.status === 'verified').map(h => h.serialized);
    const prompts = [], outputs = [];
    for (const [i, call] of s.calls.entries()) {
      prompt.append(node('h3', `Call ${i + 1}${call.retry ? ' · JSON retry' : ''} · ${call.model || 'unknown model'}`));
      for (const m of call.messages || []) {
        prompt.append(node('h3', m.role));
        const pre = node('pre'); highlight(pre, m.content, needles); prompt.append(pre);
        prompts.push(m.role + '\n' + format(m.content));
        for (const t of run.steps.flatMap(x => x.truncations)) {
          if (typeof t.sent === 'string' && t.sent && String(m.content).includes(t.sent)) prompt.append(node('p', `${t.label}: ${t.original_length} → ${t.sent_length} ${t.unit || "characters"} sent`, 'cut'));
        }
      }
      for (const key of ['raw', 'parsed', 'thinking', 'parse_error', 'error']) {
        if (call[key] == null) continue;
        output.append(node('h3', `Call ${i + 1}${call.retry ? ' (retry)' : ''}: ${key}`), node('pre', format(call[key])));
        outputs.push(`${key}\n${format(call[key])}`);
      }
    }
    if (!s.calls.length) prompt.append(node('p', 'No model call in this step.', 'empty'));
    output.append(node('h3', 'Step result'), node('pre', format(s.output ?? s.error ?? 'Waiting…')));
    outputs.push(format(s.output));
    copy(prompt, prompts.join('\n\n')); copy(output, outputs.join('\n\n'));
    const inputs = group('Step input'); inputs.append(node('pre', format(s.input)));
    const came = group('Came from'), used = group('Used by');
    for (const h of run.handoffs.filter(h => h.target === s.id)) came.append(link(h, true), node('pre', format(h.value)));
    for (const h of run.handoffs.filter(h => h.source === s.id)) used.append(link(h, false));
    for (const field of s.no_consumer) used.append(node('p', field + ': no consumer', 'empty'));
    const cuts = group('Truncation');
    for (const t of s.truncations) cuts.append(node('p', `${t.label}: original length ${t.original_length}; sent length ${t.sent_length}; slice [${t.start ?? ''}:${t.stop ?? ''}]`, 'cut'));
    const timing = group('Timing');
    timing.append(node('pre', format({started: s.started, ended: s.ended, duration_ms: s.duration_ms, calls: s.calls.map(c => ({model: c.model, duration_ms: c.duration_ms, lock_wait_ms: c.lock_wait_ms, options: c.options})), embeddings: s.embeddings})));
  }
  async function request(url, options) { const r = await fetch(url, options); if (!r.ok) throw Error('Could not load recordings (' + r.status + ')'); return r.json(); }
  async function poll() {
    if (polling) return; polling = true;
    try {
      const focused = document.activeElement?.id, focusKey = document.activeElement?.dataset.focusKey;
      const data = await request('/api/debug/runs');
      // Rebuild only on a change; replacing buttons every poll swallows clicks.
      const shown = JSON.stringify([selectedRun, data.runs.map(r => [r.id, r.status, r.title])]);
      const changed = shown !== listed; listed = shown;
      if (changed) $('runs').replaceChildren();
      if (changed && !data.runs.length) $('runs').append(node('p', 'No recorded runs yet.'));
      for (const item of changed ? data.runs : []) {
        const b = button(`${item.kind}: ${item.title}`, () => { location.hash = item.id; }, 'run' + (item.id === selectedRun ? ' selected' : ''));
        b.id = 'run-' + item.id;
        b.append(node('span', `${new Date(item.started * 1000).toLocaleString()} | ${item.duration_ms} ms | ${item.status}`, 'meta')); $('runs').append(b);
      }
      if (selectedRun) {
        run = await request('/api/debug/runs/' + encodeURIComponent(selectedRun));
        const next = JSON.stringify(run);
        if (next !== version) { version = next; renderFlow(); renderDetail(); }
      }
      if (focused) $(focused)?.focus({preventScroll: true});
      else if (focusKey) [...document.querySelectorAll('[data-focus-key]')].find(el => el.dataset.focusKey === focusKey)?.focus({preventScroll: true});
      $('status').textContent = 'Updated ' + new Date().toLocaleTimeString();
    } catch (e) { $('status').textContent = e.message; }
    finally { polling = false; }
  }
  window.addEventListener('hashchange', () => { selectedRun = location.hash.slice(1); selectedStep = ''; version = ''; poll(); });
  $('clear').onclick = async () => {
    try { await request('/api/debug/runs', {method: 'DELETE'}); selectedRun = ''; selectedStep = ''; location.hash = ''; $('flow').replaceChildren(); $('detail').replaceChildren(); $('run-info').textContent = 'Recordings cleared.'; await poll(); }
    catch (e) { $('status').textContent = e.message; }
  };
  poll(); setInterval(poll, 1500);
})();
