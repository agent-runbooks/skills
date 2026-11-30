'use strict';
// The marks of the run's own status, for the tab title; an attempt's mark comes with it from the server.
const RUN_MARKS = { ready: '✓', running: '●', waiting_for_human: '?', needs_attention: '!', failed: '✗' };
const OPEN = ['running', 'waiting'];
const GROUPS = ['parallel', 'foreach'];
// Run statuses the engine writes while the run goes on. Any other is the status it ended with.
const GOING = ['running', 'waiting_for_human'];
const POLL_MS = 2000;
// How long the narrow page's drawer takes to slide away: --push in page.html.
const DRAWER_MS = 450;
// Run statuses with a chip colour of their own. Running and any other end status keep the line's colour.
const CHIPS = { ready: 'ok', waiting_for_human: 'attention', needs_attention: 'ended', failed: 'failed' };
const RUN_WORDS = {
  ready: 'Finished', running: 'Running', waiting_for_human: 'Waiting for an answer', needs_attention: 'Needs attention',
  failed: 'Failed',
};
const STATUS_WORDS = {
  done: 'Done', running: 'Running', waiting: 'Waiting for an answer', failed: 'Failed', interrupted: 'Interrupted',
  cancelled: 'Cancelled', blocked: 'Blocked', not_started: 'Not started',
};
const KIND_WORDS = { parallel: 'in parallel', foreach: 'for each' };

// Text between raw HTML tags arrives as an `escaped` token that marked would emit as is.
marked.use({
  renderer: {
    html({ text }) { return esc(text); },
    text(token) { return token.escaped && !token.tokens ? esc(token.text) : false; },
  },
});

let data = null;
let clockOffset = 0;
let follow = true;
let selection = null;
// shown.key is null while the column holds an incomplete render of shown.selection, so the next poll retries.
let shown = { key: null, selection: null };
let pendingKey = null;
let navKey = null;
let attentionHtml = '';
// Set while the drawer slides away: the detail keeps what it shows until then.
let closing = null;
// Set from setFollow's history.back() until its popstate, so a second activation does not leave the page.
let goingBack = false;
const fileCache = new Map();

const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function parseTime(s) {
  const t = typeof s === 'string' ? Date.parse(s) : NaN;
  return Number.isNaN(t) ? null : t;
}

function duration(call, now) {
  const start = parseTime(call.started_at);
  const stop = OPEN.includes(call.status) ? now : parseTime(call.ended_at);
  if (start === null || stop === null) return '';
  const total = Math.max(0, Math.floor((stop - start) / 1000));
  const h = Math.floor(total / 3600), m = Math.floor(total / 60) % 60, s = total % 60;
  const pad = (n) => String(n).padStart(2, '0');
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

function serverNow() {
  return Date.now() + clockOffset;
}

// A row of the list is selected as { kind: 'row', id: its address }, a run file as { kind: 'file', name }, the run's
// inputs as { kind: 'inputs' }.
function isRow(entry) {
  return !GROUPS.includes(entry.type);
}

function stepOpen() {
  return data.calls.some((c) => OPEN.includes(c.status));
}

// The run's first start and, once no step is open, its last end.
function runSpan() {
  const starts = data.calls.map((c) => c.started_at).filter((t) => parseTime(t) !== null).sort();
  if (!starts.length) return null;
  const ends = data.calls.map((c) => c.ended_at).filter((t) => parseTime(t) !== null).sort();
  const open = stepOpen();
  return { status: open ? 'running' : 'done', started_at: starts[0], ended_at: open ? null : ends[ends.length - 1] };
}

// The innermost row holding the attempt: a branch inside an item holds it as the item does.
function rowTarget(label) {
  let found = null;
  for (const r of data.rows) {
    if (isRow(r) && r.attempts.includes(label) && (!found || r.depth > found.depth)) found = r;
  }
  return found ? { kind: 'row', id: found.id } : null;
}

function followTarget() {
  const calls = data.calls;
  const open = calls.find((c) => OPEN.includes(c.status));
  const last = open || calls[calls.length - 1];
  if (last) return rowTarget(last.label);
  return data.run_files.length ? { kind: 'file', name: data.run_files[0] } : null;
}

function readHash() {
  if (location.hash === '#inputs') return { kind: 'inputs' };
  const params = new URLSearchParams(location.hash.slice(1));
  if (params.has('row')) return { kind: 'row', id: params.get('row') };
  // A #call=<label> link: render() replaces it with the row holding that attempt.
  if (params.has('call')) return { kind: 'call', label: params.get('call') };
  if (params.has('file')) return { kind: 'file', name: params.get('file') };
  return null;
}

// With `push`, a new history entry, so that Back closes the drawer it opens. Without it, the current entry's address
// is replaced and the entry keeps its state, pushed or not.
function writeHash(target, push) {
  const hash = target.kind === 'inputs' ? 'inputs' :
    new URLSearchParams(target.kind === 'row' ? { row: target.id } : { file: target.name });
  if (push) history.pushState({ panel: true }, '', '#' + hash);
  else history.replaceState(history.state, '', '#' + hash);
}

// The current history entry is one this page pushed to open the drawer.
function pushedEntry() {
  return Boolean(history.state && history.state.panel);
}

// The detail is a drawer over the list on a narrow page.
function isDrawer() {
  return getComputedStyle($('detail')).position === 'absolute';
}

// Brings the page to `target`, or to following when it is null, without writing the address. A drawer that closes
// keeps what it shows while it slides away, and only then takes the followed step.
function show(target) {
  clearTimeout(closing);
  closing = null;
  if (target) {
    follow = false;
    selection = target;
  } else {
    if (document.body.classList.contains('detail-open') && isDrawer() &&
        !matchMedia('(prefers-reduced-motion: reduce)').matches) {
      closing = setTimeout(() => { closing = null; render(); }, DRAWER_MS);
      pendingKey = null;
    }
    follow = true;
  }
  render();
}

function select(target) {
  writeHash(target, isDrawer() && !document.body.classList.contains('detail-open') && !pushedEntry());
  show(target);
}

// An entry this page pushed is left by going back, and the popstate handler does the rest.
function setFollow() {
  if (goingBack) return;
  if (pushedEntry()) {
    goingBack = true;
    history.back();
    return;
  }
  history.replaceState(null, '', location.pathname);
  show(null);
}

function sameSelection(a, b) {
  return Boolean(a && b && a.kind === b.kind && a.id === b.id && a.label === b.label && a.name === b.name);
}

function renderHeader() {
  const st = data.state;
  $('name').textContent = data.name;
  $('name').title = data.name;
  $('runbook').textContent = st.runbook || '';
  const status = $('status');
  status.textContent = RUN_WORDS[st.status] || String(st.status || '').replace(/_/g, ' ');
  status.className = CHIPS[st.status] ? 'chip-' + CHIPS[st.status] : '';
  document.title = `${RUN_MARKS[st.status] || '·'} ${data.name}`;
  const span = runSpan();
  const elapsed = $('elapsed');
  elapsed.textContent = span ? duration(span, serverNow()) : '';
  if (span && span.status === 'running') elapsed.dataset.start = span.started_at;
  else delete elapsed.dataset.start;
  // Following shows as a quiet mark while a step is open. A selection by hand brings the way back instead.
  const open = stepOpen();
  $('live').hidden = !(follow && open);
  $('follow').hidden = follow;
  $('follow').textContent = open ? 'Back to live step' : 'Back to last step';
}

// A header such as 'parallel reviews: 2 done' split into the group's name and its counts.
function groupParts(r) {
  const counts = r.counts || '';
  let name = r.header || '';
  if (name.startsWith(r.type + ' ')) name = name.slice(r.type.length + 1);
  if (counts && name.endsWith(': ' + counts)) name = name.slice(0, -counts.length - 2);
  return { name, counts };
}

// The level of a row's station: a group's head sits on the line its members hang off.
function level(r) {
  return Math.max(0, (Number(r.depth) || 0) - (isRow(r) ? 0 : 1));
}

// The lines below the main one: an item or a branch with groups in it carries a line down from its station, through
// each inner group's head, to the last branch or item of the last of them. Per row, level =>
// { top, bottom, topOn, bottomOn }. A half is coloured when the line leads on to a step that started.
function subLines(rows, started) {
  const segments = rows.map(() => new Map());
  rows.forEach((h, i) => {
    const at = level(h);
    if (isRow(h) || !at) return;
    let p = i - 1;
    while (p >= 0 && !(isRow(rows[p]) && level(rows[p]) === at)) p--;
    if (p < 0) return;
    // The rows deeper in the group's last branch or item come after the line's end and still colour it.
    let e = i;
    let last = -1;
    for (let j = p + 1; j < rows.length && (j <= i || (rows[j].within || []).includes(h.id)); j++) {
      if (rows[j].group === h.id) e = j;
      if (started(rows[j])) last = j;
    }
    for (let j = p; j <= e; j++) {
      const seg = segments[j].get(at) || { top: false, bottom: false, topOn: false, bottomOn: false };
      if (j > p) { seg.top = true; seg.topOn = seg.topOn || j <= last; }
      if (j < e) { seg.bottom = true; seg.bottomOn = seg.bottomOn || j < last; }
      segments[j].set(at, seg);
    }
  });
  return segments.map((levels, j) => [...levels].map(([at, seg]) => {
    // The line's last row keeps only its top: a branch or an item curves off it on its stub, the head of a group
    // with nothing in it sits on it.
    const end = seg.bottom || !isRow(rows[j]) ? '' : ' sub-end';
    const top = seg.top ? `<i class="sub sub-t${end}${seg.topOn ? ' on' : ''}" style="--level: ${at}"></i>` : '';
    const bottom = seg.bottom ? `<i class="sub sub-b${seg.bottomOn ? ' on' : ''}" style="--level: ${at}"></i>` : '';
    return top + bottom;
  }).join(''));
}

// The list as a route: a line with a station per step, the members of a group hanging off it on a stub. The line is
// coloured down to the last step that started, and a run that goes on ends in a tail.
function routeHtml(now) {
  const rows = data.rows;
  const started = (r) => isRow(r) && r.status !== 'not_started';
  let lastStarted = -1;
  rows.forEach((r, i) => { if (started(r)) lastStarted = i; });
  const going = GOING.includes(data.state.status);
  // A run that ended stops its line at the last row on it or hanging off it: the rows after that sit deeper.
  let lineEnd = rows.length;
  if (!going) rows.forEach((r, i) => { if (level(r) < (isRow(r) ? 2 : 1)) lineEnd = i; });
  const subs = subLines(rows, started);
  const lines = rows.map((r, i) => {
    const head = !isRow(r);
    const depth = level(r);
    const state = (i <= lastStarted ? ' ta' : '') + (i < lastStarted ? ' tb' : '') +
      (i < lineEnd ? '' : i > lineEnd ? ' off' : depth ? ' end hang' : ' end');
    const inside = head && rows.some((x) => started(x) && (x.within || []).includes(r.id));
    const stub = depth && !head ? `<i class="stub${started(r) ? ' on' : ''}"></i>` : '';
    const node = head ? `<i class="node junction${inside ? '' : ' n-not_started'}"></i>` :
      `<i class="node n-${esc(r.status)}" title="${esc(STATUS_WORDS[r.status] || r.status)}">${esc(r.mark)}</i>`;
    const rail = `<span class="rail${state}" style="--depth: ${depth}">${subs[i]}${stub}${node}</span>`;
    if (head) {
      const g = groupParts(r);
      return `<div class="group-head">${rail}<span class="body">` +
        `<span class="gh"><b>${esc(g.name)}</b> ${esc(KIND_WORDS[r.type] || r.type)}</span>` +
        `<span class="gh-counts">${esc(g.counts)}</span></span></div>`;
    }
    const selected = sameSelection(selection, { kind: 'row', id: r.id }) ? ' selected' : '';
    const stepName = r.status !== 'not_started' && r.step ? r.step : '';
    const step = stepName ? ` <span class="step">${esc(stepName)}</span>` : '';
    const name = stepName ? `${r.label} ${stepName}` : r.label;
    const exec = r.executor ? `<span class="exec">${esc(r.executor)}</span>` : '';
    const start = r.open && r.started_at ? ` data-start="${esc(r.started_at)}"` : '';
    const timed = { status: r.open ? 'running' : 'done', started_at: r.started_at, ended_at: r.ended_at };
    const note = r.status === 'not_started' ? 'not started' : r.note;
    return `<div class="row ${esc(r.status)}${selected}" role="button" tabindex="0" data-row="${esc(r.id)}">${rail}` +
      `<span class="body"><span class="l1"><span class="name" title="${esc(name)}">${esc(r.label)}${step}</span>${exec}` +
      `<span class="dur"${start}>${duration(timed, now)}</span></span>` +
      (note ? `<span class="l2"><span class="note" title="${esc(note)}">${esc(note)}</span></span>` : '') +
      '</span></div>';
  });
  return lines.join('') + (lines.length && going ? '<div class="tail"></div>' : '');
}

// The question a step waits on, pinned over the list of a narrow page, where the detail is not on screen.
function renderAttention() {
  const el = $('attention');
  const call = data.calls.find((c) => c.status === 'waiting');
  const target = call && rowTarget(call.label);
  el.hidden = !target;
  document.body.classList.toggle('has-ask', Boolean(target));
  if (!target) return;
  el.dataset.row = target.id;
  const html = `<span class="at-k">Waiting for an answer <span class="at-s">${esc(call.name)}</span></span>` +
    `<span class="at-q">${esc(attemptBlock(call).ask)}</span>`;
  // Rebuilt on a change only: a click that a poll falls into keeps the element it started on.
  if (html === attentionHtml) return;
  attentionHtml = html;
  el.innerHTML = html;
}

function renderNav() {
  const key = JSON.stringify([data.rows, data.run_files, data.state.status, selection, follow]);
  if (key === navKey) return;
  navKey = key;
  $('calls').innerHTML = routeHtml(serverNow()) || '<div class="empty">No step has launched yet.</div>';
  $('inputs-link').classList.toggle('selected', Boolean(selection && selection.kind === 'inputs'));
  $('run-files').innerHTML = data.run_files.map((name) => {
    const selected = selection && selection.kind === 'file' && selection.name === name ? ' selected' : '';
    return `<button type="button" class="file-link${selected}" data-file="${esc(name)}">${esc(name)}</button>`;
  }).join('');
  const current = follow && document.querySelector('#calls .row.selected');
  if (current) current.scrollIntoView({ block: 'nearest' });
}

function fileMeta(name) {
  return data.files.find((f) => f.name === name);
}

async function fileHtml(name) {
  const meta = fileMeta(name);
  const cached = fileCache.get(name);
  if (cached && meta && cached.size === meta.size && cached.mtime === meta.mtime) return cached.html;
  const res = await fetch('/api/file?name=' + encodeURIComponent(name), { cache: 'no-store' });
  if (!res.ok) throw new Error(`${name}: ${res.status}`);
  const html = renderFile(name, await res.text());
  if (meta) fileCache.set(name, { size: meta.size, mtime: meta.mtime, html });
  return html;
}

function renderFile(name, text) {
  if (/\.md$/i.test(name)) return `<div class="md">${marked.parse(text)}</div>`;
  if (/\.(diff|patch)$/i.test(name)) {
    // Lines left in the current hunk, from its @@ header: inside a hunk `---`/`+++` are content, not file headers.
    let oldLeft = 0;
    let newLeft = 0;
    const lines = text.split('\n').map((line) => {
      let cls = '';
      if (line.startsWith('diff ')) {
        oldLeft = newLeft = 0;
        cls = 'head';
      } else if (line.startsWith('@@')) {
        const m = /^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@/.exec(line);
        oldLeft = m ? Number(m[1] ?? 1) : Infinity;
        newLeft = m ? Number(m[2] ?? 1) : Infinity;
        cls = 'hunk';
      } else if (oldLeft > 0 || newLeft > 0) {
        if (line.startsWith('+')) { newLeft--; cls = 'add'; }
        else if (line.startsWith('-')) { oldLeft--; cls = 'del'; }
        else if (!line.startsWith('\\')) { oldLeft--; newLeft--; }
      } else if (/^(\+\+\+|---|index )/.test(line)) cls = 'head';
      else if (line.startsWith('+')) cls = 'add';
      else if (line.startsWith('-')) cls = 'del';
      return `<span class="${cls}">${esc(line) || ' '}</span>`;
    });
    return `<pre class="diff"><span class="lines">${lines.join('')}</span></pre>`;
  }
  return `<pre class="raw">${esc(text)}</pre>`;
}

function statusChip(status) {
  return `<span class="m m-status s-${esc(status)}">${esc(STATUS_WORDS[status] || String(status).replace(/_/g, ' '))}</span>`;
}

// The chips of an attempt: its status, executor, session and duration, ticking while it is open.
function callChips(call) {
  const chips = [statusChip(call.status)];
  if (call.executor) chips.push(`<span class="m">${esc(call.executor)}</span>`);
  if (call.session) chips.push(`<span class="m">${esc(call.session)}</span>`);
  const took = duration(call, serverNow());
  const start = OPEN.includes(call.status) ? ` data-start="${esc(call.started_at)}"` : '';
  if (took) chips.push(`<span class="m dur"${start}>${took}</span>`);
  return chips.join('');
}

function inputsHtml() {
  const rows = Object.entries(data.state.inputs || {}).map(([k, v]) => {
    const value = typeof v === 'string' ? v : JSON.stringify(v);
    return `<dt>${esc(k)}</dt><dd>${value ? esc(value) : '<span class="none">empty</span>'}</dd>`;
  }).join('');
  return rows ? `<dl class="inputs">${rows}</dl>` : '<p class="empty">The run has no inputs.</p>';
}

// What the detail shows: a title, its chips from `call`, `status` or `runbook`, and a block per attempt in the row,
// headed by its name when the row is more than one attempt, or a branch or an item that ended otherwise than its one
// attempt did.
function detailParts() {
  if (!selection) return null;
  if (selection.kind === 'inputs') {
    return { title: 'Inputs', runbook: data.state.runbook || '', inputs: data.state.inputs || {}, blocks: [] };
  }
  if (selection.kind === 'file') {
    if (!data.run_files.includes(selection.name)) return null;
    return { title: selection.name, blocks: [{ head: null, call: null, log: [], files: [selection.name], ask: null }] };
  }
  const row = data.rows.find((r) => isRow(r) && r.id === selection.id);
  if (!row) return null;
  const calls = new Map(data.calls.map((c) => [c.label, c]));
  const blocks = row.attempts.filter((label) => calls.has(label)).map((label) => attemptBlock(calls.get(label)));
  if (blocks.length === 1 && (row.type === 'call' || row.status === blocks[0].call.status)) {
    return { title: blocks[0].head, call: blocks[0].call, blocks: [{ ...blocks[0], head: null }] };
  }
  const title = row.id.startsWith('main/') ? row.id.slice('main/'.length) : row.id;
  return { title, status: row.status, blocks };
}

function attemptBlock(call) {
  let ask = null;
  let log = call.log;
  if (call.status === 'waiting') {
    // The question is shown as the ask, not repeated among the log lines.
    const prefix = `- ${call.label}: asked: `;
    const line = log.find((l) => l.startsWith(prefix));
    ask = line ? line.slice(prefix.length) : '';
    log = log.filter((l) => !l.startsWith(prefix));
  }
  return { head: call.name, call, log, files: call.files, ask };
}

async function renderDetail() {
  if (closing) return;
  const parts = detailParts();
  const key = JSON.stringify([selection, parts, parts && parts.blocks.map((b) => b.files.map(fileMeta))]);
  if (key === shown.key) {
    pendingKey = null;
    return;
  }
  if (key === pendingKey) return;
  const detail = $('detail');
  const body = $('detail-body');
  const moved = !sameSelection(shown.selection, selection);
  if (!parts) {
    pendingKey = null;
    shown = { key, selection };
    body.innerHTML = '<p class="empty">Select a step or a file.</p>';
    return;
  }
  pendingKey = key;
  const files = parts.blocks.flatMap((b) => b.files);
  const docs = await Promise.allSettled(files.map(fileHtml));
  if (pendingKey !== key) return;
  pendingKey = null;
  const complete = docs.every((d) => d.status === 'fulfilled');
  if (!complete && !moved) return;
  const bodies = new Map(files.map((name, i) =>
    [name, docs[i].status === 'fulfilled' ? docs[i].value : `<p class="empty">${esc(name)} could not be read.</p>`]));
  let meta = '';
  if (parts.call) meta = callChips(parts.call);
  else if (parts.status) meta = statusChip(parts.status);
  else if (parts.runbook) meta = `<span class="m">${esc(parts.runbook)}</span>`;
  let html = `<div class="detail-top"><h2 class="detail-head">${esc(parts.title)}</h2><div class="meta">${meta}</div></div>`;
  html += parts.blocks.map((block) => {
    let part = block.head === null ? '' :
      `<div class="block-top"><h3 class="block-head">${esc(block.head)}</h3><div class="meta">${callChips(block.call)}</div></div>`;
    if (block.ask !== null) {
      part += `<div class="ask"><div class="ask-k">Waiting for an answer</div><p class="ask-q">${esc(block.ask)}</p>` +
        '<p class="ask-h">The answer is given in the chat with the orchestrator.</p></div>';
    }
    if (block.log.length) part += `<ul class="log">${block.log.map((l) => `<li>${esc(l.slice(2))}</li>`).join('')}</ul>`;
    const title = block.head === null ? parts.title : block.head;
    part += block.files.map((name) =>
      `<div class="doc">${block.files.length > 1 || title !== name ? `<div class="doc-name">${esc(name)}</div>` : ''}${bodies.get(name)}</div>`).join('');
    if (!block.files.length && block.ask === null) part += '<p class="empty">No output file yet.</p>';
    return `<div class="block">${part}</div>`;
  }).join('');
  if (parts.inputs) html += inputsHtml();
  else if (!parts.blocks.length) html += '<p class="empty">Nothing launched in it yet.</p>';
  const top = detail.scrollTop;
  body.innerHTML = html;
  detail.scrollTop = moved ? 0 : top;
  shown = { key: complete ? key : null, selection };
}

function render() {
  if (!data) return;
  if (follow) selection = followTarget();
  if (selection && selection.kind === 'call') {
    const target = rowTarget(selection.label);
    if (target) {
      selection = target;
      writeHash(target);
    }
  }
  // On a narrow page the drawer is open while a row, a file or the inputs is picked by hand.
  document.body.classList.toggle('detail-open', !follow && Boolean(selection));
  renderHeader();
  renderAttention();
  renderNav();
  renderDetail();
}

async function poll() {
  try {
    const res = await fetch('/api/state', { cache: 'no-store' });
    if (res.ok) {
      const first = !data;
      data = await res.json();
      // data.now is cut to the second: keep the largest sample so open durations do not step back.
      const offset = Date.parse(data.now) - Date.now();
      clockOffset = first || Math.abs(offset - clockOffset) > 2000 ? offset : Math.max(clockOffset, offset);
      $('notice').hidden = true;
      render();
    } else if (res.status !== 503) {
      // 503 is state.json caught mid-write, retried quietly; anything else, as a state of another format, is shown.
      $('notice').textContent = await res.text();
      $('notice').hidden = false;
    }
  } catch (e) {
    $('notice').textContent = 'The viewer is not reachable. Showing the last state it sent.';
    $('notice').hidden = false;
  }
  setTimeout(poll, POLL_MS);
}

function tick() {
  if (!data) return;
  const now = serverNow();
  for (const el of document.querySelectorAll('.dur[data-start]')) {
    el.textContent = duration({ status: 'running', started_at: el.dataset.start }, now);
  }
}

$('calls').addEventListener('click', (e) => {
  const row = e.target.closest('[data-row]');
  if (row) select({ kind: 'row', id: row.dataset.row });
});
$('calls').addEventListener('keydown', (e) => {
  const row = e.target.closest('[data-row]');
  if (row && (e.key === 'Enter' || e.key === ' ')) {
    e.preventDefault();
    select({ kind: 'row', id: row.dataset.row });
  }
});
$('run-files').addEventListener('click', (e) => {
  const link = e.target.closest('[data-file]');
  if (link) select({ kind: 'file', name: link.dataset.file });
});
$('inputs-link').addEventListener('click', () => select({ kind: 'inputs' }));
$('attention').addEventListener('click', (e) => select({ kind: 'row', id: e.currentTarget.dataset.row }));
$('follow').addEventListener('click', () => { if (!follow) setFollow(); });
$('detail').addEventListener('click', (e) => {
  if (e.target.closest('[data-back]') && document.body.classList.contains('detail-open')) setFollow();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && document.body.classList.contains('detail-open') && isDrawer()) setFollow();
});
window.addEventListener('popstate', () => { goingBack = false; show(readHash()); });
window.addEventListener('pageshow', () => { goingBack = false; });

const fromHash = readHash();
if (fromHash) { follow = false; selection = fromHash; }
poll();
setInterval(tick, 1000);
