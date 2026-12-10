/* Offline renderer. Only FLOW_DATA and SCENARIOS contain domain content.
 * Resolved refs may be in entry.resolved, entry.ref, or on entry itself.
 * Geometry and DOM are cached; filters and playback only update their state. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const list = value => Array.isArray(value) ? value : [];
  const str = value => value == null ? '' : String(value);
  const own = (object, key) => object != null && Object.prototype.hasOwnProperty.call(object, key);
  const pretty = value => typeof value === 'string' ? value : value === undefined ? 'Not recorded.' : JSON.stringify(value, null, 2);
  const data = FLOW_DATA || {};
  const flows = list(data.flows);
  const flowMap = new Map(flows.map(flow => [flow.id, flow]));
  const stages = list(data.nodes);
  const stageIds = new Set(stages.map(node => node.id));
  const stores = list(data.stores).filter(store => !stageIds.has(store.id));
  const storeLane = Symbol('store-lane');
  const nodes = stages.map(node => ({ ...node, isStore: false })).concat(stores.map(store => ({
    ...store, lane: storeLane, summary: store.desc, uses_llm: false, isStore: true
  })));
  const nodeMap = new Map(nodes.map(node => [node.id, node]));
  const edges = list(data.edges).map((edge, index) => ({ ...edge, index })).filter(edge => nodeMap.has(edge.from) && nodeMap.has(edge.to));
  const scenarios = list(SCENARIOS?.scenarios);
  const activeFlows = new Set(flows.map(flow => flow.id));
  const nodeDOM = new Map();
  const edgeDOM = new Map();
  const positions = new Map();
  const searchIndex = new Map(nodes.map(node => [node.id, JSON.stringify(node).toLocaleLowerCase()]));
  const flowControls = [];
  const presetControls = [];
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const NS = 'http://www.w3.org/2000/svg';
  const TAB_IDS = ['overview', 'prompts', 'rules', 'io', 'source'];
  let exampleView = false;
  let scenarioIndex = 0;
  let stepIndex = 0;
  let playing = false;
  let playTimer = null;
  let tokenFrame = null;
  let resizeFrame = null;
  let lastColumns = 0;
  let graphWidth = 0;
  let graphHeight = 0;
  let tokenGroup, tokenDot, tokenLabel, tokenPill;
  let modalState = null;
  let returnFocus = null;
  let previousOverflow = '';
  let tipOwner = null;

  // Data always enters through textContent, Text nodes, or numeric attributes.
  function element(tag, className, text, parent) {
    const item = document.createElement(tag);
    if (className) item.className = className;
    if (text != null) item.textContent = str(text);
    if (parent) parent.append(item);
    return item;
  }
  function svgElement(tag, attrs, parent) {
    const item = document.createElementNS(NS, tag);
    for (const [key, value] of Object.entries(attrs || {})) item.setAttribute(key, str(value));
    if (parent) parent.append(item);
    return item;
  }
  function button(text, parent, action, className) {
    const item = element('button', className, text, parent);
    item.type = 'button';
    item.addEventListener('click', action);
    return item;
  }
  function chip(text, className, parent) { return element('span', `chip ${className || ''}`, text, parent); }
  function color(value) { return /^#[0-9a-f]{3}(?:[0-9a-f]{3})?$/i.test(str(value)) ? value : '#64748b'; }
  function nodeLabel(id) { return str(nodeMap.get(id)?.label || id); }
  function hasRules(node) { return list(node.rules).length > 0; }
  function origin(node) { return ['original', 'adapted', 'new'].includes(node.origin) ? node.origin : 'new'; }
  function llmLabel(node) { return node.uses_llm ? `LLM ${str(node.llm_calls || 'yes')}` : 'LLM 0'; }
  function currentScenario() { return scenarios[scenarioIndex] || null; }
  function currentSteps() { return list(currentScenario()?.steps); }
  function currentStep() { return currentSteps()[stepIndex] || null; }
  function activePairs(step) {
    return new Set(list(step?.active_edges).filter(pair => Array.isArray(pair) && pair.length >= 2).map(pair => JSON.stringify([pair[0], pair[1]])));
  }
  function activeNodes(step) {
    const ids = new Set(list(step?.active_nodes));
    for (const pair of list(step?.active_edges)) if (Array.isArray(pair)) { ids.add(pair[0]); ids.add(pair[1]); }
    return ids;
  }
  function resolved(entry) {
    // Tolerate both a replaced ref and a separate resolution from the builder.
    const candidates = [entry?.resolved, entry?.ref?.resolved, entry?.ref, entry];
    const result = candidates.find(value => value && typeof value.text === 'string');
    return result ? { ...entry?.ref, ...entry, ...result } : null;
  }
  function sourceLabel(source) {
    if (!source) return '';
    const first = source.line_start ?? source.lines?.[0];
    const last = source.line_end ?? source.lines?.[1];
    return str(source.file) + (first != null ? `:${first}${last != null && last !== first ? `-${last}` : ''}` : '') + (source.symbol ? ` (${source.symbol})` : '');
  }
  function sourceLine(parent, entry) {
    const source = resolved(entry) || entry?.ref || entry;
    if (source?.file) element('small', 'source-line', sourceLabel(source), parent);
  }
  function empty(parent, message) { element('p', 'muted', message, parent); }
  function table(parent, headers, rows) {
    const wrap = element('div', 'table-wrap', null, parent);
    const grid = element('table', null, null, wrap);
    const head = element('tr', null, null, element('thead', null, null, grid));
    for (const title of headers) element('th', null, title, head).scope = 'col';
    const body = element('tbody', null, null, grid);
    for (const row of rows) {
      const tr = element('tr', null, null, body);
      for (const value of row) element('td', null, value, tr);
    }
    return grid;
  }

  function buildControls() {
    $('pageTitle').textContent = str(data.title || 'Harness flow explorer');
    $('pageIntro').textContent = str(data.intro);
    document.title = str(data.title || 'Harness flow explorer');
    for (const flow of flows) {
      const label = element('label', 'flow', null, $('flows'));
      label.style.setProperty('--flow', color(flow.color));
      const input = element('input', null, null, label);
      input.type = 'checkbox'; input.checked = true;
      element('span', 'flow-swatch', null, label).setAttribute('aria-hidden', 'true');
      const copy = element('span', null, null, label);
      element('b', null, flow.label || flow.id, copy);
      element('span', 'description', flow.desc, copy);
      input.addEventListener('change', () => {
        input.checked ? activeFlows.add(flow.id) : activeFlows.delete(flow.id);
        applyFilters();
      });
      flowControls.push({ flow, label, input });
    }
    if (!flows.length) empty($('flows'), 'No flow filters in this dataset.');
    for (const preset of list(data.presets)) {
      const control = button(preset.label || preset.id, $('presets'), () => {
        activeFlows.clear();
        list(preset.flows).forEach(id => { if (flowMap.has(id)) activeFlows.add(id); });
        applyFilters();
      });
      presetControls.push({ preset, control });
    }
    $('nodeCount').textContent = `(${nodes.length})`;
    for (const node of nodes) button(node.label || node.id, $('nodeIndex'), () => openNode(node));
    renderSettings($('settingsIndex'), list(data.settings));
    scenarios.forEach((scenario, index) => {
      const option = element('option', null, scenario.label || scenario.id, $('scenarioSelect'));
      option.value = str(index);
    });
    $('exampleButton').disabled = !scenarios.length;
    $('scenarioSelect').disabled = !scenarios.length;
  }
  function renderSettings(parent, settings) {
    if (!settings.length) { empty(parent, 'No settings listed.'); return; }
    for (const setting of settings) {
      const row = element('div', 'setting', null, parent);
      element('code', null, setting.key, row);
      element('p', null, `Default: ${pretty(setting.default)}`, row);
      element('p', 'muted', setting.meaning, row);
    }
  }

  function bindTooltip(target, content) {
    target.addEventListener('mouseenter', event => showTooltip(target, content, event));
    target.addEventListener('mousemove', event => { if (tipOwner === target) positionTooltip(target, event); });
    target.addEventListener('mouseleave', hideTooltip);
    target.addEventListener('focus', () => showTooltip(target, content));
    target.addEventListener('blur', hideTooltip);
  }
  function showTooltip(target, content, event) {
    if (!$('modal').hidden) return;
    hideTooltip(); tipOwner = target;
    $('tooltip').replaceChildren(); content($('tooltip'));
    $('tooltip').hidden = false;
    target.setAttribute('aria-describedby', 'tooltip');
    positionTooltip(target, event);
  }
  function positionTooltip(target, event) {
    const bounds = target.getBoundingClientRect();
    const tip = $('tooltip');
    const x = event ? event.clientX + 15 : bounds.left + 12;
    const y = event ? event.clientY + 15 : bounds.bottom + 8;
    tip.style.left = `${Math.max(8, Math.min(x, window.innerWidth - tip.offsetWidth - 8))}px`;
    tip.style.top = `${Math.max(8, Math.min(y, window.innerHeight - tip.offsetHeight - 8))}px`;
  }
  function hideTooltip() {
    if (tipOwner) tipOwner.removeAttribute('aria-describedby');
    tipOwner = null; $('tooltip').hidden = true;
  }
  function buildCards() {
    for (const node of nodes) {
      const card = element('article', `node-card${node.uses_llm ? '' : ' no-llm'}${node.isStore ? ' store' : ''}`, null, $('nodeLayer'));
      const open = button('', card, () => {
        const step = exampleView && activeNodes(currentStep()).has(node.id) ? currentStep() : null;
        openNode(node, step ? 'io' : 'overview', step);
      }, 'node-open');
      open.setAttribute('aria-label', `${node.label || node.id}. ${llmLabel(node)}. ${hasRules(node) ? 'Has hardcoded rules. ' : ''}Open details.`);
      element('h3', null, node.label || node.id, open);
      element('p', null, node.summary || node.desc, open);
      const hint = element('span', 'card-hint', 'Open details', open);
      const badges = element('div', 'card-badges', null, card);
      chip(node.isStore ? 'store' : origin(node), node.isStore ? 'origin-original' : `origin-${origin(node)}`, badges);
      const llm = chip(llmLabel(node), 'llm-chip', badges);
      llm.title = node.uses_llm ? str(node.llm_calls || 'Uses an LLM') : 'Never calls an LLM';
      if (hasRules(node)) {
        const hardcoded = button('H', badges, () => openNode(node, 'rules', exampleView ? currentStep() : null), 'chip hardcoded-chip');
        hardcoded.setAttribute('aria-label', `${node.label || node.id}: open hardcoded rules`);
        hardcoded.title = 'Hardcoded rules';
      }
      bindTooltip(open, parent => {
        element('h3', null, node.label || node.id, parent);
        element('p', null, node.summary || node.desc, parent);
        element('p', 'sub', `Runs: ${str(node.runs || (node.isStore ? 'Shared storage' : 'Not specified'))}`, parent);
        element('p', 'sub', `LLM calls: ${node.uses_llm ? str(node.llm_calls || 'Not specified') : '0 (never LLM)'}`, parent);
      });
      nodeDOM.set(node.id, { card, open, hint });
    }
  }

  // Sorted lane/order packing with a viewport-sized column budget. All cards
  // share column gutters, allowing orthogonal routes to avoid every card.
  function layoutGraph(force = false) {
    const CARD_W = 236, CARD_H = 180, GAP_X = 92, GAP_Y = 80, PAD = 68;
    const available = $('graphScroll').clientWidth || 1000;
    const maxPerLane = Math.max(1, ...Array.from(new Set(nodes.map(node => node.lane))).map(id => nodes.filter(node => node.lane === id).length));
    const columns = Math.max(1, Math.min(6, maxPerLane, Math.floor((available - PAD * 2 + GAP_X) / (CARD_W + GAP_X))));
    if (!force && columns === lastColumns) return;
    lastColumns = columns;
    cancelToken(); hideTooltip(); positions.clear(); edgeDOM.clear();
    $('laneLayer').replaceChildren(); $('edgeLayer').replaceChildren(); $('tokenLayer').replaceChildren();
    const lanes = list(data.lanes).map((lane, index) => ({ ...lane, index }));
    const seen = new Set(lanes.map(lane => lane.id));
    for (const node of nodes) if (!seen.has(node.lane)) {
      seen.add(node.lane);
      lanes.push({ id: node.lane, label: node.isStore ? 'Memory & stores' : str(node.lane || 'Stages'), order: Number.MAX_SAFE_INTEGER, index: lanes.length });
    }
    lanes.sort((a, b) => numericOrder(a.order) - numericOrder(b.order) || a.index - b.index);
    graphWidth = Math.max(390, PAD * 2 + columns * (CARD_W + GAP_X) - GAP_X);
    let y = 8;
    for (const lane of lanes) {
      const members = nodes.filter(node => node.lane === lane.id).sort((a, b) => numericOrder(a.order) - numericOrder(b.order) || str(a.id).localeCompare(str(b.id)));
      const rows = Math.max(1, Math.ceil(members.length / columns));
      const height = 64 + rows * CARD_H + (rows - 1) * GAP_Y + 30;
      const band = element('section', 'lane-band', null, $('laneLayer'));
      band.style.top = `${y}px`; band.style.height = `${height}px`;
      element('h2', 'lane-label', lane.label || lane.id, band);
      members.forEach((node, index) => {
        const box = { x: PAD + (index % columns) * (CARD_W + GAP_X), y: y + 64 + Math.floor(index / columns) * (CARD_H + GAP_Y), w: CARD_W, h: CARD_H };
        positions.set(node.id, box);
        const card = nodeDOM.get(node.id).card;
        Object.assign(card.style, { left: `${box.x}px`, top: `${box.y}px`, width: `${box.w}px`, height: `${box.h}px` });
      });
      y += height + 16;
    }
    graphHeight = Math.max(120, y);
    $('graphScene').style.width = `${graphWidth}px`;
    $('graphScene').style.height = `${graphHeight}px`;
    for (const layer of [$('edgeLayer'), $('tokenLayer')]) layer.setAttribute('viewBox', `0 0 ${graphWidth} ${graphHeight}`);
    const defs = svgElement('defs', {}, $('edgeLayer'));
    const palette = flows.map(flow => color(flow.color)).concat('#64748b');
    palette.forEach((fill, index) => {
      const marker = svgElement('marker', { id: `flow-arrow-${index}`, viewBox: '0 0 10 10', refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: 'auto' }, defs);
      svgElement('path', { d: 'M0 1 L9 5 L0 9 Z', fill }, marker);
    });
    edges.forEach(edge => {
      const points = routeEdge(edge);
      if (!points.length) return;
      const pathData = points.map((point, index) => `${index ? 'L' : 'M'}${point.x} ${point.y}`).join(' ');
      const group = svgElement('g', { class: 'edge', tabindex: 0, role: 'button', 'aria-label': `${nodeLabel(edge.from)} to ${nodeLabel(edge.to)}: ${edge.label || 'connection'}. Open connection details.` }, $('edgeLayer'));
      const path = svgElement('path', { class: 'edge-line', d: pathData }, group);
      svgElement('path', { class: 'edge-hit', d: pathData }, group);
      const horizontal = points.slice(1).map((point, index) => ({ a: points[index], b: point, length: Math.abs(point.x - points[index].x) })).filter(segment => segment.a.y === segment.b.y).sort((a, b) => b.length - a.length)[0];
      let label = null;
      if (edge.label && horizontal && horizontal.length >= 80) {
        label = svgElement('text', { class: 'edge-label', x: (horizontal.a.x + horizontal.b.x) / 2, y: horizontal.a.y - 5, 'text-anchor': 'middle' }, group);
        const limit = Math.max(8, Math.min(35, Math.floor(horizontal.length / 6)));
        label.textContent = truncate(edge.label, limit);
      }
      group.addEventListener('click', () => openEdge(edge));
      group.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); openEdge(edge); } });
      bindTooltip(group, parent => {
        element('h3', null, `${nodeLabel(edge.from)} \u2192 ${nodeLabel(edge.to)}`, parent);
        element('p', null, edge.label, parent);
        element('p', 'sub', `When: ${str(edge.when || 'Not specified')}`, parent);
        element('p', null, pretty(edge.carries), parent);
      });
      edgeDOM.set(edge.index, { group, path, label, points });
    });
    tokenGroup = svgElement('g', { hidden: 'hidden' }, $('tokenLayer'));
    tokenDot = svgElement('circle', { r: 7, class: 'token-dot' }, tokenGroup);
    tokenPill = svgElement('rect', { height: 25, rx: 8, class: 'token-pill' }, tokenGroup);
    tokenLabel = svgElement('text', { class: 'token-text', 'text-anchor': 'middle' }, tokenGroup);
    $('emptyGraph').hidden = nodes.length > 0;
    $('graphScroll').hidden = !nodes.length;
    applyFilters();
    if (exampleView) startToken();
  }
  function numericOrder(value) { return Number.isFinite(Number(value)) ? Number(value) : Number.MAX_SAFE_INTEGER; }
  function truncate(value, limit) { const text = str(value); return text.length > limit ? text.slice(0, limit - 1) + '\u2026' : text; }
  function routeEdge(edge) {
    const a = positions.get(edge.from), b = positions.get(edge.to);
    if (!a || !b) return [];
    const offset = (edge.index % 5 - 2) * 5;
    const right = b.x >= a.x;
    const start = { x: right ? a.x + a.w : a.x, y: a.y + a.h / 2 + offset };
    if (a.y === b.y && Math.abs(a.x - b.x) === 328) {
      return [start, { x: right ? b.x : b.x + b.w, y: start.y }];
    }
    const gutter = start.x + (right ? 1 : -1) * (20 + edge.index % 5 * 6);
    const railY = b.y - 16 - edge.index % 5 * 5;
    const end = { x: b.x + b.w / 2 + offset, y: b.y };
    return [start, { x: gutter, y: start.y }, { x: gutter, y: railY }, { x: end.x, y: railY }, end];
  }

  function applyFilters() {
    const query = $('search').value.trim().toLocaleLowerCase();
    const hardcoded = $('hardcodedOnly').checked;
    const step = currentStep();
    const active = activeNodes(step);
    const pairs = activePairs(step);
    const matches = new Set(nodes.filter(node => !query || searchIndex.get(node.id).includes(query)).map(node => node.id));
    const flowVisible = new Set();
    for (const node of nodes) if (!flows.length || !list(node.flows).length || list(node.flows).some(id => activeFlows.has(id))) flowVisible.add(node.id);
    for (const edge of edges) if (!flows.length || !list(edge.flows).length || list(edge.flows).some(id => activeFlows.has(id))) { flowVisible.add(edge.from); flowVisible.add(edge.to); }
    let visibleCount = 0, matchingCount = 0;
    for (const node of nodes) {
      const { card, hint } = nodeDOM.get(node.id);
      const flowOn = flowVisible.has(node.id);
      const isActive = exampleView && active.has(node.id);
      card.classList.toggle('flow-dim', !flowOn && !isActive);
      card.classList.toggle('step-dim', exampleView && !isActive);
      card.classList.toggle('active', isActive);
      card.classList.toggle('rule-dim', hardcoded && !hasRules(node));
      card.classList.toggle('search-hit', Boolean(query) && matches.has(node.id));
      card.classList.toggle('search-dim', Boolean(query) && !matches.has(node.id));
      hint.textContent = isActive ? 'Active step: open I/O' : 'Open details';
      if (flowOn) visibleCount++;
      if (matches.has(node.id)) matchingCount++;
    }
    let visibleEdges = 0;
    for (const edge of edges) {
      const dom = edgeDOM.get(edge.index);
      if (!dom) continue;
      const flowOn = !flows.length || !list(edge.flows).length || list(edge.flows).some(id => activeFlows.has(id));
      const isActive = exampleView && pairs.has(JSON.stringify([edge.from, edge.to]));
      // Store reads/writes are 2/3 of all arrows; keep them out of sight unless asked for or used by the current step.
      const touchesStore = Boolean(nodeMap.get(edge.from)?.isStore || nodeMap.get(edge.to)?.isStore);
      dom.group.classList.toggle('store-hidden', touchesStore && !isActive && !$('showStoreEdges').checked);
      dom.group.classList.toggle('flow-dim', !flowOn && !isActive);
      dom.group.classList.toggle('step-dim', exampleView && !isActive);
      dom.group.classList.toggle('active', isActive);
      dom.group.classList.toggle('rule-dim', hardcoded && !(hasRules(nodeMap.get(edge.from)) && hasRules(nodeMap.get(edge.to))));
      dom.group.classList.toggle('search-dim', Boolean(query) && !(matches.has(edge.from) || matches.has(edge.to)));
      dom.group.classList.toggle('anim', $('animateArrows').checked && !reducedMotion.matches && flowOn && (!exampleView || isActive));
      const selected = list(edge.flows).find(id => activeFlows.has(id)) || list(edge.flows)[0];
      const paletteIndex = flows.findIndex(flow => flow.id === selected);
      dom.path.setAttribute('stroke', color(flowMap.get(selected)?.color));
      dom.path.setAttribute('marker-end', `url(#flow-arrow-${paletteIndex < 0 ? flows.length : paletteIndex})`);
      if (dom.label) dom.label.style.display = $('showLabels').checked ? '' : 'none';
      if (flowOn && !dom.group.classList.contains('store-hidden')) visibleEdges++;
    }
    for (const { flow, label, input } of flowControls) { input.checked = activeFlows.has(flow.id); label.classList.toggle('on', input.checked); }
    for (const { preset, control } of presetControls) {
      const ids = list(preset.flows).filter(id => flowMap.has(id));
      control.setAttribute('aria-pressed', str(ids.length === activeFlows.size && ids.every(id => activeFlows.has(id))));
    }
    $('filterStatus').textContent = `${visibleCount}/${nodes.length} nodes in selected flows; ${visibleEdges}/${edges.length} arrows.${query ? ` ${matchingCount} search matches.` : ''}${hardcoded ? ` ${nodes.filter(hasRules).length} nodes have hardcoded rules.` : ''}`;
  }

  // Preserve every character of templates. Doubled braces are literal braces
  // only in the substituted example; the verbatim view keeps both characters.
  function promptParts(text, variables, substitute = false) {
    const parts = [];
    const regex = /\{\{|\}\}|\{([A-Za-z_]\w*(?:(?:\.[A-Za-z_]\w*)|(?:\[[^\]{}\n]+\]))*)(?:![rsa])?(?::[^{}\n]*)?\}/g;
    let cursor = 0, match;
    while ((match = regex.exec(text))) {
      if (match.index > cursor) parts.push({ text: text.slice(cursor, match.index) });
      if (!match[1]) {
        parts.push({ text: substitute ? match[0][0] : match[0], className: 'literal-brace' });
      } else {
        const name = match[1];
        const found = own(variables, name);
        const value = found ? (typeof variables[name] === 'string' ? variables[name] : pretty(variables[name])) : match[0];
        parts.push({ text: substitute ? value : match[0], name, className: `ph${substitute ? found ? ' substituted' : ' unresolved' : ''}` });
      }
      cursor = regex.lastIndex;
    }
    if (cursor < text.length) parts.push({ text: text.slice(cursor) });
    return parts;
  }
  function promptBlock(parent, title, text, variables, substitute = false) {
    const wrap = element('div', 'prompt-block', null, parent);
    const head = element('div', 'block-head', null, wrap);
    element('h4', null, title, head);
    const pre = element('pre', 'prompt', null, wrap);
    const parts = promptParts(text, variables, substitute);
    for (const part of parts) {
      if (part.className) {
        const span = element('span', part.className, part.text, pre);
        if (part.name) span.title = part.name;
      } else pre.append(document.createTextNode(part.text));
    }
    const copyText = parts.map(part => part.text).join('');
    const copy = button('Copy', head, () => copyToClipboard(copyText, pre, copy));
    copy.setAttribute('aria-label', `Copy ${title}`);
    if (substitute) {
      const missing = [...new Set(parts.filter(part => part.className?.includes('unresolved')).map(part => part.name))];
      if (missing.length) element('p', 'notice', `No value recorded for: ${missing.join(', ')}. Those placeholders are retained.`, wrap);
    }
    return pre;
  }
  async function copyToClipboard(text, pre, trigger) {
    let copied = false;
    try { if (navigator.clipboard?.writeText) { await navigator.clipboard.writeText(text); copied = true; } } catch (_) { /* file:// may deny Clipboard API */ }
    if (!copied) {
      const input = element('textarea', null, null, $('modal').hidden ? document.body : $('modal'));
      input.value = text;
      input.setAttribute('aria-label', 'Prompt copy buffer');
      Object.assign(input.style, { position: 'fixed', left: '-10000px', top: '0' });
      input.focus(); input.select();
      try { copied = document.execCommand('copy'); } catch (_) { /* select visible text below */ }
      input.remove();
      if (trigger.isConnected) trigger.focus();
    }
    if (copied) { trigger.textContent = 'Copied'; $('copyStatus').textContent = 'Copied to clipboard.'; return; }
    if (!pre.isConnected) return;
    const range = document.createRange(); range.selectNodeContents(pre);
    const selection = window.getSelection();
    if (selection) { selection.removeAllRanges(); selection.addRange(range); }
    trigger.textContent = 'Selected: press Ctrl+C'; $('copyStatus').textContent = 'Text selected. Press Ctrl+C (or Command+C) to copy.';
  }
  function showModal() {
    hideTooltip(); stopPlayback(); cancelToken();
    if ($('modal').hidden) {
      returnFocus = document.activeElement;
      previousOverflow = document.body.style.overflow;
      document.body.style.overflow = 'hidden';
      $('appShell').inert = true;
      $('modal').hidden = false;
    }
    $('copyStatus').textContent = '';
  }
  function openNode(node, tab = 'overview', step = null) {
    if (!node) return;
    showModal();
    modalState = { node, step, tab, rendered: new Set() };
    $('modalTabs').hidden = false;
    $('modalTitle').textContent = str(node.label || node.id);
    $('modalSubtitle').textContent = step ? `${currentScenario()?.label || 'Example'} / Step ${stepIndex + 1}: ${str(step.title)}` : str(node.summary || node.desc);
    for (const id of TAB_IDS) $(`panel-${id}`).replaceChildren();
    selectTab(tab);
    $('closeModal').focus();
  }
  function openEdge(edge) {
    showModal();
    modalState = { edge };
    $('modalTitle').textContent = `${nodeLabel(edge.from)} \u2192 ${nodeLabel(edge.to)}`;
    $('modalSubtitle').textContent = str(edge.label || 'Flow connection');
    $('modalTabs').hidden = true;
    for (const id of TAB_IDS) { $(`panel-${id}`).replaceChildren(); $(`panel-${id}`).hidden = id !== 'overview'; }
    const panel = $('panel-overview');
    const meta = element('dl', 'metadata', null, panel);
    for (const [label, value] of [['When', edge.when], ['Carries', pretty(edge.carries)], ['Flows', list(edge.flows).map(id => flowMap.get(id)?.label || id).join(', ')]]) {
      element('dt', null, label, meta); element('dd', null, value || 'Not specified.', meta);
    }
    const links = element('div', 'links', null, panel);
    button(`From: ${nodeLabel(edge.from)}`, links, () => openNode(nodeMap.get(edge.from)));
    button(`To: ${nodeLabel(edge.to)}`, links, () => openNode(nodeMap.get(edge.to)));
    $('modalBody').scrollTop = 0; $('closeModal').focus();
  }
  function closeModal() {
    if ($('modal').hidden) return;
    $('modal').hidden = true;
    $('appShell').inert = false;
    document.body.style.overflow = previousOverflow;
    modalState = null;
    const target = returnFocus?.isConnected ? returnFocus : $(exampleView ? 'exampleButton' : 'diagramButton');
    target.focus();
    returnFocus = null;
  }
  function selectTab(id, focusTab = false) {
    if (!modalState?.node) return;
    if (!TAB_IDS.includes(id)) id = 'overview';
    modalState.tab = id;
    for (const key of TAB_IDS) {
      const selected = key === id;
      $(`tab-${key}`).setAttribute('aria-selected', str(selected));
      $(`tab-${key}`).tabIndex = selected ? 0 : -1;
      $(`panel-${key}`).hidden = !selected;
    }
    if (!modalState.rendered.has(id)) {
      const render = { overview: renderOverview, prompts: renderPrompts, rules: renderRules, io: renderIO, source: renderSource }[id];
      render($(`panel-${id}`), modalState.node, modalState.step);
      modalState.rendered.add(id);
    }
    $('modalBody').scrollTop = 0;
    if (focusTab) $(`tab-${id}`).focus();
  }
  function renderOverview(parent, node) {
    element('p', null, node.details || node.summary || node.desc, parent);
    const meta = element('dl', 'metadata', null, parent);
    for (const [key, value] of [
      ['Origin', node.isStore ? 'Shared store' : origin(node)],
      ['LLM', node.uses_llm ? `Yes / ${str(node.llm_calls || 'Call count not specified')}` : 'No / 0 calls'],
      ['Runs', node.runs || (node.isStore ? 'Shared storage' : 'Not specified')],
      ['Flows', list(node.flows).map(id => flowMap.get(id)?.label || id).join(', ') || 'Shared / not specified'],
      ['Hardcoded rules', list(node.rules).length]
    ]) { element('dt', null, key, meta); element('dd', null, value, meta); }
    for (const key of ['reads', 'writes']) {
      element('h4', null, key === 'reads' ? 'Reads' : 'Writes', parent);
      const ids = list(node[key]);
      if (!ids.length) empty(parent, 'None listed.');
      const links = element('div', 'links', null, parent);
      for (const id of ids) {
        if (nodeMap.has(id)) button(nodeLabel(id), links, () => openNode(nodeMap.get(id)));
        else element('code', null, id, links);
      }
    }
    const explicit = new Set(list(node.settings).map(setting => typeof setting === 'string' ? setting : setting?.key));
    const nodeText = searchIndex.get(node.id) || '';
    const relevant = list(data.settings).filter(setting => explicit.has(setting.key) || list(setting.nodes).includes(node.id) || list(setting.node_ids).includes(node.id) || setting.node === node.id || (str(setting.key) && nodeText.includes(str(setting.key).toLocaleLowerCase())));
    element('h4', null, 'Settings that tune this stage', parent);
    renderSettings(parent, relevant);
    if (!relevant.length && list(data.settings).length) {
      const details = element('details', null, null, parent);
      element('summary', null, 'All harness settings (stage association not supplied)', details);
      renderSettings(details, list(data.settings));
    }
    for (const direction of ['inbound', 'outbound']) {
      element('h4', null, `${direction === 'inbound' ? 'Inbound' : 'Outbound'} connections`, parent);
      const connected = edges.filter(edge => direction === 'inbound' ? edge.to === node.id : edge.from === node.id);
      if (!connected.length) empty(parent, 'None listed.');
      for (const edge of connected) {
        const box = element('div', 'edge-entry', null, parent);
        button(`${nodeLabel(edge.from)} \u2192 ${nodeLabel(edge.to)}${edge.label ? ` / ${edge.label}` : ''}`, box, () => openEdge(edge));
        element('p', 'muted', `When: ${str(edge.when || 'Not specified')}`, box);
        if (edge.carries != null) element('p', null, `Carries: ${pretty(edge.carries)}`, box);
      }
    }
    renderLimits(parent, node.limits);
  }
  function renderLimits(parent, limits) {
    if (!list(limits).length) return;
    element('h4', null, 'Known limits', parent);
    const items = element('ul', null, null, parent);
    for (const limit of limits) element('li', null, limit, items);
  }
  function renderPrompts(parent, node, step) {
    const prompts = list(node.prompts);
    if (!prompts.length) { empty(parent, 'No LLM prompts are listed for this stage.'); return; }
    element('p', 'muted', 'Verbatim source text. Yellow marks {variables}; blue marks doubled literal braces. Copy preserves the displayed text.', parent);
    prompts.forEach((prompt, index) => {
      const block = element('section', 'block', null, parent);
      element('h3', null, prompt.title || `Prompt ${index + 1}`, block);
      chip(prompt.role || 'role not specified', 'origin-original', block);
      const source = resolved(prompt);
      sourceLine(block, prompt);
      if (prompt.note) element('p', 'muted', prompt.note, block);
      if (!source) { element('p', 'notice', 'Prompt reference has not been resolved by the builder.', block); return; }
      promptBlock(block, 'Verbatim template', source.text, null);
      const variables = variableRows(prompt, source.text);
      element('h4', null, 'Variables', block);
      if (variables.length) table(block, ['Name', 'Where it comes from'], variables.map(variable => [`{${variable.name}}`, variable.from || 'Not documented.']));
      else empty(block, 'No template variables.');
      if (step) {
        const values = step.prompt_vars?.[node.id];
        if (!values) element('p', 'notice', 'No prompt variable values were recorded for this node in this step.', block);
        promptBlock(block, 'Prompt for this example step', source.text, values || {}, true);
      }
    });
  }
  function variableRows(prompt, text) {
    const declared = list(prompt.variables).map(variable => typeof variable === 'string' ? { name: variable, from: '' } : variable).filter(variable => variable?.name);
    const result = new Map(declared.map(variable => [variable.name, variable]));
    for (const part of promptParts(text, null)) if (part.name && !result.has(part.name)) result.set(part.name, { name: part.name, from: '' });
    return [...result.values()];
  }
  function renderRules(parent, node) {
    const rules = list(node.rules);
    if (!rules.length) empty(parent, 'No hardcoded rules are listed for this stage.');
    rules.forEach((rule, index) => {
      const block = element('section', 'block', null, parent);
      element('h3', null, rule.title || `Rule ${index + 1}`, block);
      chip(rule.kind || 'heuristic', 'kind-chip', block);
      if (rule.explains) element('p', null, rule.explains, block);
      const source = resolved(rule);
      if (source) {
        const head = element('div', 'block-head', null, block);
        element('h4', null, 'Verbatim rule / code', head);
        const pre = element('pre', null, source.text, block);
        const copy = button('Copy', head, () => copyToClipboard(source.text, pre, copy));
        copy.setAttribute('aria-label', `Copy ${rule.title || 'rule'}`);
        if (source.flags != null) element('p', 'muted', `Regex flags: ${str(source.flags)}`, block);
      } else element('p', 'notice', 'Rule reference has not been resolved by the builder.', block);
      sourceLine(block, rule);
      renderLimits(block, rule.limits);
    });
    renderLimits(parent, node.limits);
  }
  function renderIO(parent, node, step) {
    if (step) {
      element('p', 'notice', 'Selected example step. Values below are recorded for this step; missing samples are identified explicitly.', parent);
      const sample = step.io?.node === node.id ? step.io : null;
      if (sample) ioPair(parent, sample.input, sample.output);
      else empty(parent, 'No node-specific I/O was recorded for this active node in this step.');
      if (step.note) element('p', 'hardcoded-note', step.note, parent);
      if (list(node.prompts).length) {
        element('h3', null, 'Substituted prompts for this step', parent);
        const values = step.prompt_vars?.[node.id];
        if (!values) element('p', 'notice', 'No prompt_vars were recorded for this node. Unfilled variables remain visible.', parent);
        for (const prompt of list(node.prompts)) {
          const source = resolved(prompt);
          if (source) { promptBlock(parent, prompt.title || 'Prompt', source.text, values || {}, true); sourceLine(parent, prompt); }
          else element('p', 'notice', 'Prompt reference has not been resolved by the builder.', parent);
        }
      }
      if (node.io) {
        const details = element('details', null, null, parent);
        element('summary', null, 'General stage I/O example', details);
        renderNodeIO(details, node.io);
      }
    } else renderNodeIO(parent, node.io);
  }
  function ioPair(parent, input, output) {
    const grid = element('div', 'io-grid', null, parent);
    for (const [title, value] of [['Input', input], ['Output', output]]) {
      const section = element('section', null, null, grid);
      element('h3', null, title, section);
      element('pre', null, pretty(value), section);
    }
  }
  function renderNodeIO(parent, io) {
    if (!io) { empty(parent, 'No I/O example is listed for this stage.'); return; }
    const grid = element('div', 'io-grid', null, parent);
    for (const key of ['input', 'output']) {
      const side = io[key];
      const section = element('section', null, null, grid);
      element('h3', null, key === 'input' ? 'Input' : 'Output', section);
      if (side?.explain) element('p', null, side.explain, section);
      element('pre', null, pretty(side && own(side, 'example') ? side.example : side), section);
    }
  }
  function renderSource(parent, node) {
    const sources = list(node.source);
    element('h3', null, 'Implementation', parent);
    if (!sources.length) empty(parent, 'No implementation source listed.');
    for (const source of sources) sourceLine(parent, source);
    for (const [label, entries] of [['Prompt sources', node.prompts], ['Hardcoded rule sources', node.rules]]) {
      element('h4', null, label, parent);
      if (!list(entries).length) empty(parent, 'None.');
      for (const entry of list(entries)) {
        element('strong', null, entry.title, parent); sourceLine(parent, entry);
        if (!resolved(entry)) element('p', 'notice', 'Unresolved reference.', parent);
      }
    }
  }

  function memoryItems(value) {
    let entries;
    if (Array.isArray(value)) entries = value;
    else if (value && typeof value === 'object' && own(value, 'text')) entries = [value];
    else if (value && typeof value === 'object') entries = Object.entries(value).map(([id, text]) => typeof text === 'object' && text !== null ? { ...text, id } : { id, text });
    else entries = value == null ? [] : [value];
    return entries.map((entry, index) => typeof entry === 'object' && entry !== null ? {
      ...entry, id: str(entry.id ?? index), text: str(entry.text ?? pretty(entry))
    } : { id: str(index), text: str(entry) });
  }
  function memoryAt(scenario, index) {
    const state = new Map();
    const labels = new Map(list(scenario?.memory?.sections).filter(pair => Array.isArray(pair)).map(pair => [pair[0], pair[1]]));
    for (const key of labels.keys()) state.set(key, []);
    for (const [section, values] of Object.entries(scenario?.memory?.initial || {})) state.set(section, memoryItems(values));
    for (let i = 0; i <= index; i++) {
      const delta = list(scenario?.steps)[i]?.memory_delta;
      for (const removal of list(delta?.remove)) {
        const id = str(removal && typeof removal === 'object' ? removal.id : removal);
        const sections = removal && typeof removal === 'object' && removal.section != null ? [removal.section] : Array.from(state.keys());
        for (const section of sections) if (state.has(section)) state.set(section, state.get(section).filter(item => item.id !== id));
      }
      for (const addition of list(delta?.add)) {
        if (!addition || addition.section == null) continue;
        const section = addition.section;
        if (!state.has(section)) state.set(section, []);
        const items = state.get(section);
        const item = { ...addition, id: str(addition.id ?? `step-${i}-${items.length}`), text: str(addition.text ?? ''), changedAt: i };
        const at = items.findIndex(existing => existing.id === item.id);
        if (at < 0) items.push(item); else items[at] = item;
      }
    }
    return { state, labels };
  }
  function renderMemory() {
    const { state, labels } = memoryAt(currentScenario(), currentStep() ? stepIndex : -1);
    const body = $('memoryBody'); body.replaceChildren();
    if (!state.size) { empty(body, 'No sample memory is specified for this scenario.'); return; }
    for (const [key, items] of state) {
      const section = element('section', 'memory-section', null, body);
      element('h3', null, labels.get(key) || key, section);
      if (!items.length) empty(section, 'None yet.');
      for (const item of items) {
        const row = element('div', `memory-item${item.changedAt === stepIndex ? ' changed' : ''}`, item.text, section);
        if (item.ttl != null) element('span', 'chip origin-original', `TTL: ${item.ttl}`, row);
        if (item.state != null) element('span', 'chip origin-adapted', item.state, row);
      }
    }
  }
  function updatePlaybackControls() {
    const count = currentSteps().length;
    $('playButton').textContent = playing ? 'Pause' : 'Play';
    $('playButton').setAttribute('aria-pressed', str(playing));
    $('playButton').disabled = count === 0;
    $('prevButton').disabled = count === 0 || stepIndex === 0;
    $('nextButton').disabled = count === 0 || stepIndex >= count - 1;
    $('restartButton').disabled = count === 0;
    $('stepScrub').disabled = count === 0;
    $('stepScrub').max = str(Math.max(0, count - 1));
    $('stepScrub').value = str(stepIndex);
    $('stepScrub').setAttribute('aria-valuetext', count ? `Step ${stepIndex + 1} of ${count}: ${str(currentStep()?.title)}` : 'No steps');
    $('stepCount').textContent = count ? `Step ${stepIndex + 1} / ${count}` : 'No steps';
  }
  // The diagram is tall (many lanes): scroll so the step's active cards are in view instead of animating off-screen.
  function followActiveStep(step) {
    const box = $('graphScroll'); if (!box) return;
    const cards = [...activeNodes(step)].map(id => nodeDOM.get(id)?.card).filter(Boolean);
    if (!cards.length) return;
    const tops = cards.map(card => card.offsetTop), bottoms = cards.map(card => card.offsetTop + card.offsetHeight);
    const top = Math.min(...tops), bottom = Math.max(...bottoms);
    const target = Math.max(0, top - 90);
    const fits = bottom - top < box.clientHeight - 140;
    const visible = top >= box.scrollTop + 40 && (fits ? bottom <= box.scrollTop + box.clientHeight - 40 : true);
    if (visible) return;
    box.scrollTo({ top: target, behavior: reducedMotion.matches ? 'auto' : 'smooth' });
  }
  function renderStep() {
    const scenario = currentScenario(), step = currentStep();
    $('scenarioDescription').textContent = str(scenario?.desc);
    $('stepKicker').textContent = `${str(scenario?.label)}${step ? ` / Step ${stepIndex + 1}` : ''}`;
    $('stepTitle').textContent = str(step?.title || 'No steps in this scenario');
    $('stepPlain').textContent = str(step?.plain);
    $('stepToken').textContent = step?.token ? `Travelling data: ${step.token}` : '';
    $('llmCounter').textContent = `LLM calls so far: ${step?.llm_calls_so_far ?? 'not recorded'}`;
    $('hardcodedNote').textContent = step?.note ? `Hardcoded: ${step.note}` : '';
    $('hardcodedNote').hidden = !step?.note;
    $('stepInput').textContent = pretty(step?.io?.input);
    $('stepOutput').textContent = pretty(step?.io?.output);
    updatePlaybackControls(); renderMemory(); applyFilters();
    if (exampleView) followActiveStep(step);
    if (exampleView && $('modal').hidden) startToken();
  }
  function setView(example) {
    exampleView = example;
    stopPlayback(); hideTooltip(); cancelToken();
    $('diagramButton').setAttribute('aria-pressed', str(!example));
    $('exampleButton').setAttribute('aria-pressed', str(example));
    $('exampleControls').hidden = !example;
    $('stepCaption').hidden = !example;
    $('memoryPanel').hidden = !example;
    $('workspace').classList.toggle('example', example);
    $('graphHelp').textContent = example
      ? 'Active cards glow. Open one for this step\u2019s I/O and filled prompt. The diagram scrolls; active steps remain visible across flow filters.'
      : 'Hover or focus a card for a summary. Open it for prompts and rules. Scroll the diagram to explore every lane.';
    layoutGraph(true); renderStep();
  }
  function speed() { return Math.max(0.5, Math.min(3, Number($('speedSelect').value) || 1)); }
  function stopPlayback() {
    playing = false; clearTimeout(playTimer); playTimer = null;
    updatePlaybackControls();
  }
  function scheduleNext() {
    clearTimeout(playTimer); playTimer = null;
    if (!playing) return;
    playTimer = setTimeout(() => {
      if (stepIndex >= currentSteps().length - 1) { stopPlayback(); return; }
      stepIndex++; renderStep(); scheduleNext();
    }, 2600 / speed());
  }
  function goToStep(index) {
    stopPlayback(); cancelToken();
    stepIndex = Math.max(0, Math.min(Math.max(0, currentSteps().length - 1), Number(index) || 0));
    renderStep();
  }
  function cancelToken() {
    if (tokenFrame != null) cancelAnimationFrame(tokenFrame);
    tokenFrame = null;
    if (tokenGroup) tokenGroup.setAttribute('hidden', 'hidden');
  }
  function travelPoint(points, fraction) {
    const segments = points.slice(1).map((point, index) => ({ a: points[index], b: point, length: Math.hypot(point.x - points[index].x, point.y - points[index].y) }));
    const total = segments.reduce((sum, segment) => sum + segment.length, 0);
    let distance = total * fraction;
    for (const segment of segments) {
      if (distance <= segment.length && segment.length) {
        const ratio = distance / segment.length;
        return { x: segment.a.x + (segment.b.x - segment.a.x) * ratio, y: segment.a.y + (segment.b.y - segment.a.y) * ratio };
      }
      distance -= segment.length;
    }
    return points[points.length - 1];
  }
  function startToken() {
    cancelToken();
    if (!exampleView || !currentStep() || !tokenGroup || reducedMotion.matches || !$('animateArrows').checked || !$('modal').hidden || document.hidden) return;
    const pairs = activePairs(currentStep());
    const routes = edges.filter(edge => pairs.has(JSON.stringify([edge.from, edge.to]))).map(edge => edgeDOM.get(edge.index)?.points).filter(points => points?.length > 1);
    if (!routes.length) return;
    const text = str(currentStep().token || '');
    tokenLabel.textContent = truncate(text, 30);
    const width = Math.min(220, Math.max(44, Math.min(text.length, 30) * 6.5 + 18));
    tokenPill.setAttribute('width', width);
    tokenGroup.removeAttribute('hidden');
    const start = performance.now(), duration = 1900 / speed();
    function tick(now) {
      const progress = Math.min(1, (now - start) / duration);
      const routeIndex = Math.min(routes.length - 1, Math.floor(progress * routes.length));
      const point = travelPoint(routes[routeIndex], progress === 1 ? 1 : progress * routes.length - routeIndex);
      const x = Math.max(4, Math.min(graphWidth - width - 4, point.x - width / 2));
      const y = Math.max(3, Math.min(graphHeight - 29, point.y - 35));
      tokenDot.setAttribute('cx', point.x); tokenDot.setAttribute('cy', point.y);
      tokenPill.setAttribute('x', x); tokenPill.setAttribute('y', y);
      tokenLabel.setAttribute('x', x + width / 2); tokenLabel.setAttribute('y', y + 17);
      if (progress < 1) tokenFrame = requestAnimationFrame(tick); else tokenFrame = null;
    }
    tokenFrame = requestAnimationFrame(tick);
  }

  function bindEvents() {
    $('diagramButton').addEventListener('click', () => { showExplorer(false); setView(false); layoutGraph(true); });
    $('exampleButton').addEventListener('click', () => { showExplorer(false); setView(true); layoutGraph(true); });
    $('search').addEventListener('input', applyFilters);
    $('hardcodedOnly').addEventListener('change', applyFilters);
    $('showLabels').addEventListener('change', applyFilters);
    $('showStoreEdges').addEventListener('change', applyFilters);
    $('animateArrows').addEventListener('change', () => { applyFilters(); startToken(); });
    $('graphScroll').addEventListener('scroll', hideTooltip, { passive: true });
    $('scenarioSelect').addEventListener('change', () => {
      stopPlayback(); cancelToken();
      scenarioIndex = Number($('scenarioSelect').value) || 0; stepIndex = 0;
      renderStep();
    });
    $('playButton').addEventListener('click', () => {
      if (playing) { stopPlayback(); cancelToken(); return; }
      if (!currentSteps().length) return;
      if (stepIndex === currentSteps().length - 1) stepIndex = 0;
      playing = true; renderStep(); scheduleNext();
    });
    $('prevButton').addEventListener('click', () => goToStep(stepIndex - 1));
    $('nextButton').addEventListener('click', () => goToStep(stepIndex + 1));
    $('restartButton').addEventListener('click', () => goToStep(0));
    $('stepScrub').addEventListener('input', () => goToStep(Number($('stepScrub').value)));
    $('speedSelect').addEventListener('change', () => { startToken(); if (playing) scheduleNext(); });
    $('closeModal').addEventListener('click', closeModal);
    $('modal').addEventListener('click', event => { if (event.target === $('modal')) closeModal(); });
    for (const id of TAB_IDS) {
      const tab = $(`tab-${id}`);
      tab.addEventListener('click', () => selectTab(id));
      tab.addEventListener('keydown', event => {
        const index = TAB_IDS.indexOf(id);
        let next;
        if (event.key === 'ArrowRight') next = (index + 1) % TAB_IDS.length;
        if (event.key === 'ArrowLeft') next = (index + TAB_IDS.length - 1) % TAB_IDS.length;
        if (event.key === 'Home') next = 0;
        if (event.key === 'End') next = TAB_IDS.length - 1;
        if (next != null) { event.preventDefault(); selectTab(TAB_IDS[next], true); }
      });
    }
    document.addEventListener('keydown', event => {
      if ($('modal').hidden) { if (event.key === 'Escape') hideTooltip(); return; }
      if (event.key === 'Escape') { event.preventDefault(); closeModal(); return; }
      if (event.key !== 'Tab') return;
      const focusable = Array.from($('modal').querySelectorAll('button:not(:disabled),select:not(:disabled),input:not(:disabled),textarea,[tabindex="0"],summary,a[href]')).filter(item => !item.closest('[hidden]'));
      const first = focusable[0], last = focusable[focusable.length - 1];
      if (!first) { event.preventDefault(); $('modal').querySelector('[role="dialog"]').focus(); return; }
      if (event.shiftKey && (document.activeElement === first || !$('modal').contains(document.activeElement))) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && (document.activeElement === last || !$('modal').contains(document.activeElement))) { event.preventDefault(); first.focus(); }
    });
    document.addEventListener('focusin', event => {
      if (!$('modal').hidden && !$('modal').contains(event.target)) $('closeModal').focus();
    });
    document.addEventListener('visibilitychange', () => { if (document.hidden) { stopPlayback(); cancelToken(); } });
    const motionChange = () => { applyFilters(); if (reducedMotion.matches) cancelToken(); else startToken(); };
    if (reducedMotion.addEventListener) reducedMotion.addEventListener('change', motionChange);
    else if (reducedMotion.addListener) reducedMotion.addListener(motionChange);
    const resize = () => {
      if (resizeFrame != null) cancelAnimationFrame(resizeFrame);
      resizeFrame = requestAnimationFrame(() => { resizeFrame = null; layoutGraph(); });
    };
    if (window.ResizeObserver) new ResizeObserver(resize).observe($('graphScroll'));
    else window.addEventListener('resize', resize);
  }

  // Journeys share the same source-backed nodes and detail renderers as the map.
  const journeys = list(data.journeys);
  let selectedJourney = journeys[0];
  let chosenExample = '';
  let examplePosition = 0;
  let walkthrough = [];
  function disclosure(parent, title, render) {
    const details = element('details', 'step-section', null, parent);
    element('summary', null, title, details);
    let built = false;
    details.addEventListener('toggle', () => {
      if (details.open && !built) { built = true; render(details); }
    });
    return details;
  }
  function showExplorer(isJourney) {
    stopPlayback(); cancelToken(); hideTooltip();
    $('journeyView').hidden = !isJourney;
    $('advancedView').hidden = isJourney;
    $('advancedControls').hidden = isJourney;
    $('exampleButton').hidden = isJourney;
    $('journeyButton').setAttribute('aria-pressed', str(isJourney));
    $('diagramButton').setAttribute('aria-pressed', str(!isJourney && !exampleView));
    $('exampleButton').setAttribute('aria-pressed', str(!isJourney && exampleView));
  }
  function journeyLink(journey, path = '') {
    return '#flow=' + encodeURIComponent(journey.id) + (path ? '&step=' + encodeURIComponent(path) : '');
  }
  function visitJourney(journey, path = '') {
    const hash = journeyLink(journey, path);
    if (location.hash === hash) readJourneyHash();
    else location.hash = hash;
  }
  function eachJourneyStep(steps, visit, prefix = '') {
    list(steps).forEach((step, i) => {
      const path = prefix + (i + 1);
      visit(step, path);
      list(step.decision).forEach((branch, b) => eachJourneyStep(branch.steps, visit, path + '.' + (b + 1) + '.'));
    });
  }
  function readJourneyHash() {
    const params = new URLSearchParams(location.hash.slice(1));
    const journey = journeys.find(j => j.id === params.get('flow')) || journeys[0];
    if (!journey) return;
    if (selectedJourney !== journey) { chosenExample = ''; examplePosition = 0; }
    selectedJourney = journey;
    if (!params.get('flow')) history.replaceState(null, '', journeyLink(journey));
    showExplorer(true); renderJourney();
    const path = params.get('step');
    if (path) {
      const target = document.getElementById('journey-step-' + path);
      if (target) {
        target.open = true;
        let parent = target.parentElement;
        while (parent && parent !== $('journeyView')) {
          if (parent.tagName === 'DETAILS') parent.open = true;
          parent = parent.parentElement;
        }
        target.querySelector('summary').focus({preventScroll: true});
        target.scrollIntoView({block: 'center', behavior: 'auto'});
      }
    }
    for (const link of $('journeyList').querySelectorAll('a')) {
      if (link.getAttribute('href') === journeyLink(journey)) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
  }
  function renderJourneyStep(step, path, parent) {
    const node = nodeMap.get(step.node);
    if (!node) return;
    const card = element('details', 'journey-step', null, parent);
    card.id = 'journey-step-' + path;
    const summary = element('summary', null, null, card);
    element('span', 'step-number', path, summary);
    const copy = element('span', 'step-copy', null, summary);
    element('strong', 'step-title', step.title, copy);
    element('span', 'step-what', step.what, copy);
    const badges = element('span', 'step-badges', null, copy);
    chip(node.uses_llm ? 'LLM' : 'No LLM', 'llm-chip', badges);
    if (list(node.rules).length) chip(list(node.rules).length + ' rules', 'hardcoded-chip', badges);
    for (const [label, ids] of [['Reads', node.reads], ['Writes', node.writes]]) {
      if (list(ids).length) {
        const badge = chip(label + ' ' + ids.length + ' stores', '', badges);
        badge.title = ids.map(id => nodeMap.get(id)?.label || id).join(', ');
      }
    }
    const body = element('div', 'step-body', null, card);
    const permalink = element('a', 'step-link', 'Link to this step', body);
    permalink.href = journeyLink(selectedJourney, path);
    disclosure(body, 'What goes in / comes out', panel => renderIO(panel, node, null));
    if (list(node.prompts).length) disclosure(body, 'Prompt sent to the model', panel => renderPrompts(panel, node, null));
    if (list(node.rules).length) disclosure(body, 'Hardcoded rules', panel => {
      for (const rule of node.rules) disclosure(panel, rule.title, rulePanel => {
        element('p', null, rule.explains, rulePanel);
        renderLimits(rulePanel, rule.limits);
        disclosure(rulePanel, 'Verbatim code', codePanel => {
          const source = resolved(rule);
          if (source) promptBlock(codePanel, rule.title, source.text, null);
          sourceLine(codePanel, rule);
        });
      });
      renderLimits(panel, node.limits);
    });
    disclosure(body, 'Where in the code', panel => renderSource(panel, node));
    // Decisions remain readable without opening technical details.
    if (list(step.decision).length) {
      const branches = element('div', 'journey-branches', null, parent);
      step.decision.forEach((branch, b) => {
        const box = element('section', 'journey-branch', null, branches);
        element('p', 'branch-label', branch.label, box);
        if (branch.journey) {
          const target = journeys.find(j => j.id === branch.journey);
          if (target) element('a', null, target.title, box).href = journeyLink(target);
        }
        list(branch.steps).forEach((child, i) => renderJourneyStep(child, path + '.' + (b + 1) + '.' + (i + 1), box));
      });
    }
  }
  function renderJourney() {
    const parent = $('journeyView'); parent.replaceChildren();
    element('p', 'kicker', 'One flow at a time', parent);
    element('h2', null, selectedJourney.title, parent);
    element('p', 'journey-description', selectedJourney.description, parent);
    const toolbar = element('div', 'journey-toolbar', null, parent);
    button('Expand all steps', toolbar, () => parent.querySelectorAll('.journey-step').forEach(d => { d.open = true; }));
    button('Collapse all', toolbar, () => parent.querySelectorAll('details').forEach(d => { d.open = false; }));
    const matching = scenarios.filter(s => list(selectedJourney.scenarios).includes(s.id));
    if (matching.length) {
      const controls = element('div', 'journey-example panel', null, parent);
      const label = element('label', null, 'Walk through an example ', controls);
      const select = element('select', null, null, label);
      select.setAttribute('aria-label', 'Walk through an example');
      element('option', null, 'Choose an example', select).value = '';
      for (const scenario of matching) element('option', null, scenario.label, select).value = scenario.id;
      select.value = chosenExample;
      select.addEventListener('change', () => { chosenExample = select.value; examplePosition = 0; renderJourney(); });
      const scenario = matching.find(s => s.id === chosenExample);
      if (scenario) {
        element('p', 'muted', 'Offline reconstruction from repository tests; these values are illustrative, not a captured live run.', controls);
        const paths = [];
        eachJourneyStep(selectedJourney.steps, (step, path) => paths.push({node: step.node, path}));
        walkthrough = list(scenario.steps).map(sample => ({sample, path: paths.find(p => p.node === sample.io?.node)?.path})).filter(x => x.path);
        examplePosition = Math.max(0, Math.min(examplePosition, walkthrough.length - 1));
        const prev = button('Prev', controls, () => moveExample(-1)); prev.disabled = examplePosition <= 0;
        const next = button('Next', controls, () => moveExample(1)); next.disabled = examplePosition >= walkthrough.length - 1;
        element('span', 'muted', ` ${examplePosition + 1} / ${walkthrough.length}`, controls);
      } else walkthrough = [];
    } else walkthrough = [];
    const timeline = element('div', 'journey-timeline', null, parent);
    selectedJourney.steps.forEach((step, i) => renderJourneyStep(step, str(i + 1), timeline));
    showExampleStep(false);
  }
  function moveExample(delta) {
    examplePosition += delta;
    renderJourney(); showExampleStep(true);
  }
  function showExampleStep(scroll) {
    const entry = walkthrough[examplePosition];
    if (!entry) return;
    const card = document.getElementById('journey-step-' + entry.path);
    if (!card) return;
    card.classList.add('example-current'); card.open = true;
    for (let parent = card.parentElement; parent && parent !== $('journeyView'); parent = parent.parentElement) {
      if (parent.tagName === 'DETAILS') parent.open = true;
    }
    // renderJourney() may already have drawn this sample: replace it rather than stacking a second copy.
    $('journeyView').querySelectorAll('.inline-example').forEach(node => node.remove());
    const sample = element('section', 'inline-example', null, card.querySelector('.step-body'));
    element('h3', null, entry.sample.title, sample);
    element('p', null, entry.sample.plain, sample);
    ioPair(sample, entry.sample.io.input, entry.sample.io.output);
    if (scroll) card.scrollIntoView({block: 'center', behavior: reducedMotion.matches ? 'auto' : 'smooth'});
  }
  function searchJourneys() {
    const query = $('journeySearch').value.trim().toLocaleLowerCase();
    const results = $('journeyResults'); results.replaceChildren();
    if (!query) return;
    let count = 0;
    for (const journey of journeys) eachJourneyStep(journey.steps, (step, path) => {
      const node = nodeMap.get(step.node);
      if (!JSON.stringify([step, node]).toLocaleLowerCase().includes(query)) return;
      count++;
      const link = element('a', 'search-result', journey.title + ' / ' + step.title, results);
      link.href = journeyLink(journey, path);
      link.addEventListener('click', event => { event.preventDefault(); visitJourney(journey, path); });
    });
    if (!count) element('p', null, 'No matching steps.', results);
  }
  function initJourneys() {
    for (const journey of journeys) {
      const link = element('a', 'journey-choice', null, $('journeyList'));
      link.href = journeyLink(journey);
      element('strong', null, journey.title, link);
      element('span', null, journey.description, link);
      link.addEventListener('click', event => { event.preventDefault(); visitJourney(journey); });
    }
    $('journeyButton').addEventListener('click', () => readJourneyHash());
    $('journeySearch').addEventListener('input', searchJourneys);
    window.addEventListener('hashchange', readJourneyHash);
    readJourneyHash();
  }

  buildControls(); buildCards(); bindEvents(); layoutGraph(true); renderStep(); initJourneys();
})();
