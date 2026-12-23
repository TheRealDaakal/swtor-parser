'use strict';
/* DPS frontend -- no dependencies, no CDN, works fully offline. Polls the
   local backend (web_server.py) and renders in place. File pickers go
   through pywebview's js_api bridge (see main.py's Api class) since a
   browser <input type=file> can't hand back a real filesystem path. */

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const esc = s => String(s ?? '').replace(/[&<>"']/g,
  c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
// parsely_upload.py's <file> response field is documented as already being
// the full report link, but the API isn't ours to fully trust the shape
// of -- if it ever comes back as a bare path/id instead, prefix it onto
// the site's own domain rather than rendering an unclickable half-URL.
const parselyLinkHtml = link => {
  const href = /^https?:\/\//i.test(link) ? link : `https://parsely.io/${link.replace(/^\/+/, '')}`;
  return `Uploaded. <a class="btn-link" href="${esc(href)}" target="_blank" rel="noopener">Go to Parsely &rarr;</a>`;
};
const fmt = n => n == null ? '—' : Math.round(n).toLocaleString();
// Small "Sniper/Engineering" subtitle under a player's name, from the
// log's own DisciplineChanged broadcast -- blank (not "Unknown/Unknown")
// until the first broadcast for that player has actually been seen, which
// for a teammate usually lands within the first few seconds of a pull.
const classTag = p => {
  let html = '';
  if (p.advanced_class && p.discipline) html += ` <span class="sub">${esc(p.advanced_class)}/${esc(p.discipline)}</span>`;
  if (p.item_rating) html += ` <span class="sub" title="Item rating, as reported in the 8.0+ combat log">· ${p.item_rating}</span>`;
  return html;
};
// Stat-tile contract: 1,284 / 12.9K / $4.2M -- anything under 10K keeps its
// exact digits. Compacting 1,983 to "2K" throws away real precision.
const compact = n => {
  if (n == null) return '—';
  const a = Math.abs(n);
  if (a >= 1e6) return (n / 1e6).toFixed(a >= 1e7 ? 0 : 1).replace(/\.0$/, '') + 'M';
  if (a >= 1e4) return (n / 1e3).toFixed(a >= 1e5 ? 0 : 1).replace(/\.0$/, '') + 'K';
  return Math.round(n).toLocaleString();
};
const dur = s => {
  if (s == null) return '—';
  // Round to whole seconds BEFORE splitting. Rounding the remainder
  // separately lets it reach 60: a 119.6s pull rendered as "1m 60s".
  const total = Math.round(s);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const r = total % 60;
  // Hours only show up on aggregates ("time spent on this boss"), never on
  // a single pull -- but "368m 59s" is not a number anyone can read.
  if (h) return `${h}h ${String(m).padStart(2, '0')}m`;
  return m ? `${m}m ${String(r).padStart(2, '0')}s` : `${r}s`;
};
// real_start_time is a Unix epoch (seconds) reconstructed from the log
// file's own filename date -- None for pulls where that wasn't available
// (e.g. a multi-file merge import), which just render as "—" rather than
// a made-up date. See stats.py's Encounter.real_start_time.
const historyDate = epochSeconds => {
  if (epochSeconds == null) return '—';
  const d = new Date(epochSeconds * 1000);
  return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
    + ' ' + d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
};
const api = (p, opts) => fetch(p, opts).then(r => r.json());
const post = (p, body) => api(p, {
  method: 'POST', headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body ?? {}),
});

const LIVE_POLL_MS = 500;
const TAB_POLL_MS = 2000;

// -------------------------------------------------------------- tab nav
let activeView = 'live';
function activate(name) {
  activeView = name;
  $$('.tab').forEach(t => t.classList.toggle('active', t.dataset.view === name));
  $$('.view').forEach(v => v.classList.toggle('active', v.id === `view-${name}`));
  refreshActiveTab();
}
$$('.tab').forEach(t => {
  t.addEventListener('click', () => activate(t.dataset.view));
  t.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') activate(t.dataset.view); });
});

function refreshActiveTab() {
  if (activeView === 'history') loadHistory();
  else if (activeView === 'deepdive') loadDeepDive();
  else if (activeView === 'timers') loadTimerRules();
  else if (activeView === 'encounters') loadEncounters();
  else if (activeView === 'overlays') { loadOverlays(); loadOverlayProfiles(); loadCharacterSettings(); }
  else if (activeView === 'import') loadCleanupSettings();
  else if (activeView === 'parsely') { loadParselySettings(); refreshBulk(); }
  else if (activeView === 'settings') loadAudioSettings();
}

// -------------------------------------------------------------- live tab
// Optional Live-meter columns, remembered per browser. Off by default so the
// table stays as it was for anyone who never asks for them.
const METER_EXTRA = ['tps', 'apm', 'interrupted'];
function meterCols() {
  try { return JSON.parse(localStorage.getItem('meterCols') || '[]').filter(c => METER_EXTRA.includes(c)); }
  catch { return []; }
}
function applyMeterCols() {
  const on = meterCols();
  for (const c of METER_EXTRA) {
    const show = on.includes(c);
    document.querySelectorAll(`#meter .x-${c}`).forEach(el => { el.style.display = show ? '' : 'none'; });
    const box = document.querySelector(`#meter-cols [data-col="${c}"]`);
    if (box) box.checked = show;
  }
}
$('#meter-cols').addEventListener('change', e => {
  const c = e.target.dataset.col;
  if (!c) return;
  const on = new Set(meterCols());
  e.target.checked ? on.add(c) : on.delete(c);
  localStorage.setItem('meterCols', JSON.stringify([...on]));
  applyMeterCols();
});
applyMeterCols();   // honour the saved choice before the first snapshot arrives

// The group's combined numbers -- the one row a raid leader scans for.
// Mitigation isn't summed: it's a per-player percentage, so an average of
// them would claim more than it knows.
function meterTotals(players) {
  const sum = k => players.reduce((a, p) => a + (p[k] || 0), 0);
  return { dps: sum('dps'), boss_dps: sum('boss_dps'), hps: sum('hps'), effective_hps: sum('effective_hps'),
           taken: sum('taken'), deaths: sum('deaths'), tps: sum('tps'), apm: sum('apm'),
           interrupted: sum('interrupted') };
}

function renderMeter(players) {
  const tbody = $('#meter tbody');
  const tfoot = $('#meter tfoot');
  const empty = $('#meter-empty');
  if (!players.length) {
    tbody.innerHTML = '';
    tfoot.innerHTML = '';
    empty.style.display = '';
    return;
  }
  empty.style.display = 'none';
  const t = meterTotals(players);
  tfoot.innerHTML = `<tr style="font-weight:700;border-top:1px solid var(--hairline)">
      <td class="name">Group total</td>
      <td class="accent">${fmt(t.dps)}</td><td class="accent">${fmt(t.boss_dps)}</td>
      <td class="good">${fmt(t.hps)}</td><td class="good">${fmt(t.effective_hps)}</td>
      <td>${fmt(t.taken)}</td><td>—</td><td>${t.deaths}</td>
      <td class="x-tps">${fmt(t.tps)}</td><td class="x-apm">${fmt(t.apm)}</td><td class="x-interrupted">${t.interrupted}</td>
    </tr>`;
  tbody.innerHTML = players.map(p => {
    const mitText = (p.taken > 0 || p.mitigated > 0) ? `${Math.round(p.mitigated)}%` : '—';
    return `<tr>
      <td class="name">${esc(p.name)}${classTag(p)}</td>
      <td class="accent">${fmt(p.dps)}</td>
      <td class="accent">${fmt(p.boss_dps)}</td>
      <td class="good">${fmt(p.hps)}</td>
      <td class="good">${fmt(p.effective_hps)}</td>
      <td>${fmt(p.taken)}</td>
      <td>${mitText}</td>
      <td>${p.deaths}</td>
      <td class="x-tps">${fmt(p.tps || 0)}</td>
      <td class="x-apm">${fmt(p.apm || 0)}</td>
      <td class="x-interrupted">${p.interrupted || 0}</td>
    </tr>`;
  }).join('');
  applyMeterCols();
}

function renderAlerts(alerts) {
  $('#alerts').innerHTML = alerts.map(a => `<div class="alert-banner">${esc(a.toUpperCase())}</div>`).join('');
}

function timerRow(label, remaining, total) {
  const pct = total > 0 ? Math.max(0, Math.min(100, (remaining / total) * 100)) : 0;
  return `<div class="timer-row">
    <div class="lbl">${esc(label)}</div>
    <div class="rem">${remaining.toFixed(1)}s</div>
    <div class="meter"><i style="width:${pct}%"></i></div>
  </div>`;
}

function renderTimerList(id, rows) {
  const box = $(`#${id}`);
  const empty = $(`#${id}-empty`);
  if (!rows.length) { box.innerHTML = ''; empty.style.display = ''; return; }
  empty.style.display = 'none';
  box.innerHTML = rows.map(r => timerRow(r.label, r.remaining, r.total)).join('');
}

function renderDotsHots(rows) {
  const box = $('#dotshots');
  const empty = $('#dotshots-empty');
  if (!rows.length) { box.innerHTML = ''; empty.style.display = ''; return; }
  empty.style.display = 'none';
  // target tells apart e.g. an AoE DoT genuinely landing on several
  // different adds at once -- several real simultaneous rows that would
  // otherwise all read as the exact same label with no way to tell which
  // is which. Leads with target, same convention as the floating HoT
  // overlay ("you re-target by name, not by buff name"). timerRow() itself
  // escapes the whole label string -- don't pre-escape the pieces here too.
  box.innerHTML = rows.map(r => timerRow(
    r.target ? `${r.target}: ${r.tag} ${r.label}` : `${r.tag}  ${r.label}`,
    r.remaining, r.total
  )).join('');
}

function renderTaunts(taunts) {
  const box = $('#taunts');
  const empty = $('#taunts-empty');
  if (!taunts.length) { box.innerHTML = ''; empty.style.display = ''; return; }
  empty.style.display = 'none';
  box.innerHTML = taunts.map(t => `
    <div class="timer-row">
      <div class="lbl" style="flex:1;color:${t.hit ? 'var(--good)' : 'var(--critical)'}">
        ${t.hit ? '✓' : '✗'} ${esc(t.text)}
      </div>
      <div class="rem">${t.ago.toFixed(1)}s ago</div>
    </div>`);
}

// Shown on every tab, not just Live: you are as likely to be on History when the
// raid wipes. Everything in it comes finished from the server; the click opens the
// review that wipe_watch.py already computed, so it is there at once.
const REVIEW_ANON_KEY = 'dps.review.anonymize';   // shared with the review panel's "hide names"
let wipeBannerPull = null;
const wipeDismissed = () => sessionStorage.getItem('dps.wipe.dismissed');
function renderWipeBanner(w) {
  const banner = $('#wipe-banner');
  const id = w ? w.key.join('|') : null;
  if (!w || wipeDismissed() === id) { banner.style.display = 'none'; wipeBannerPull = null; return; }
  const anon = localStorage.getItem(REVIEW_ANON_KEY) === '1';
  $('#wipe-banner-text').textContent = `${w.boss}: ${anon ? w.headline_anon : w.headline}`;
  wipeBannerPull = { pull: w.pull, id };
  banner.style.display = '';
}
$('#wipe-banner-open').addEventListener('click', () => { if (wipeBannerPull) openPull(wipeBannerPull.pull); });
$('#wipe-banner-dismiss').addEventListener('click', () => {
  if (wipeBannerPull) sessionStorage.setItem('dps.wipe.dismissed', wipeBannerPull.id);
  $('#wipe-banner').style.display = 'none';
});

async function pollLive() {
  try {
    const snap = await fetch('/api/live', { cache: 'no-store' }).then(r => r.json());
    $('#watch-status').textContent = snap.watching || '';
    $('#boss-status').textContent = snap.boss || 'Waiting for combat...';
    $('#duration').textContent = `Encounter: ${snap.duration.toFixed(1)}s`;
    renderMeter(snap.players);
    renderAlerts(snap.alerts);
    renderTimerList('timers', snap.timers);
    renderTimerList('cooldowns', snap.cooldowns);
    renderDotsHots(snap.dots_hots);
    renderTaunts(snap.taunts);
    renderWipeBanner(snap.wipe);
  } catch (e) {
    $('#boss-status').textContent = 'disconnected — retrying…';
  } finally {
    setTimeout(pollLive, LIVE_POLL_MS);
  }
}

// ----------------------------------------------------------- history tab
const selectedPulls = new Set();

async function loadHistory() {
  const rows = await api('/api/history');
  const tbody = $('#history-table tbody');
  const empty = $('#history-empty');
  if (!rows.length) { tbody.innerHTML = ''; empty.style.display = ''; return; }
  empty.style.display = 'none';
  // A pull no longer present (e.g. cleared) shouldn't linger selected.
  const stillThere = new Set(rows.map(r => r.pull));
  for (const p of Array.from(selectedPulls)) if (!stillThere.has(p)) selectedPulls.delete(p);
  tbody.innerHTML = rows.map(r => `
    <tr>
      <td><input type="checkbox" onclick="event.stopPropagation(); togglePullSelected(${r.pull}, this.checked)"
        ${selectedPulls.has(r.pull) ? 'checked' : ''}></td>
      <td class="clickable" onclick="openPull(${r.pull})">${r.pull}${r.unverified ? ' <span class="unverified" title="This pull&rsquo;s numbers could not be re-checked against its log file, so they may still be from an older parser. Deep Dive re-reads the raw log and is accurate.">unverified</span>' : ''}</td>
      <td class="clickable dim" onclick="openPull(${r.pull})">${historyDate(r.real_start_time)}</td>
      <td class="clickable" onclick="openPull(${r.pull})">${r.duration.toFixed(1)}s</td>
      <td class="clickable dim" onclick="openPull(${r.pull})">${r.top.map(p => `${esc(p.name)} ${fmt(p.dps)}`).join(', ')}</td>
    </tr>`).join('');
  updateCompareButton();
}

function togglePullSelected(pullNum, checked) {
  if (checked) selectedPulls.add(pullNum); else selectedPulls.delete(pullNum);
  updateCompareButton();
}

function updateCompareButton() {
  $('#history-compare-btn').disabled = selectedPulls.size !== 2;
}
window.togglePullSelected = togglePullSelected;

$('#history-compare-btn').addEventListener('click', async () => {
  const [a, b] = Array.from(selectedPulls).sort((x, y) => x - y);
  const data = await api(`/api/history/compare?a=${a}&b=${b}`);
  if (data.error) return;
  renderCompareModal(data);
});

function renderCompareModal(data) {
  const { a, b } = data;
  const names = Array.from(new Set([...a.players.map(p => p.name), ...b.players.map(p => p.name)])).sort();
  const byName = enc => Object.fromEntries(enc.players.map(p => [p.name, p]));
  const pa = byName(a), pb = byName(b);
  const deltaClass = d => d > 0 ? 'good' : (d < 0 ? 'critical' : 'dim');
  const deltaText = d => (d > 0 ? '+' : '') + fmt(d);

  const rows = names.map(name => {
    const dpsA = pa[name]?.dps || 0, dpsB = pb[name]?.dps || 0;
    const hpsA = pa[name]?.hps || 0, hpsB = pb[name]?.hps || 0;
    return `<tr>
      <td class="name">${esc(name)}</td>
      <td class="accent">${fmt(dpsA)}</td>
      <td class="accent">${fmt(dpsB)}</td>
      <td class="${deltaClass(dpsB - dpsA)}">${deltaText(dpsB - dpsA)}</td>
      <td class="good">${fmt(hpsA)}</td>
      <td class="good">${fmt(hpsB)}</td>
      <td class="${deltaClass(hpsB - hpsA)}">${deltaText(hpsB - hpsA)}</td>
    </tr>`;
  }).join('');

  $('#modal-body').innerHTML = `
    <h2>Comparing Pull ${a.pull} vs Pull ${b.pull}</h2>
    <p class="sub">${esc(a.label || '—')} (${a.duration.toFixed(1)}s) vs
      ${esc(b.label || '—')} (${b.duration.toFixed(1)}s)</p>
    <div class="tw"><table>
      <thead><tr>
        <th>Player</th><th>DPS (${a.pull})</th><th>DPS (${b.pull})</th><th>Δ DPS</th>
        <th>HPS (${a.pull})</th><th>HPS (${b.pull})</th><th>Δ HPS</th>
      </tr></thead>
      <tbody>${rows}</tbody>
    </table></div>`;
  $('#modal').classList.add('open');
}

async function openPull(pullNum) {
  const d = await api(`/api/history/${pullNum}`);
  if (d.error) return;
  renderPullModal(d);
  if (d.can_upload) {
    loadPullSummary(d.pull);
    loadReviewInto($('#m-review-box'), `/api/history/${d.pull}/review`);
    loadPullTimeline(d.pull, d.duration);
    loadPullDeaths(d.pull, d);
    loadPullEffects(d.pull);
    renderBurndownInto($('#m-burn-box'), d.pull);
    renderLogInto($('#m-log-box'), params => `/api/history/${d.pull}/log?${params}`);
  }
}

async function loadPullSummary(pullNum) {
  const box = $('#m-summary-box');
  if (!box) return;
  const s = await api(`/api/history/${pullNum}/summary`);
  if (s.error) return;
  renderFightSummaryInto(box, s);
}

function renderFightSummaryInto(box, s) {
  if (!s.boss_name) return;  // no recognized boss -- nothing factual to say, don't clutter with "Unknown"
  // .pill's own `color` wins over .good/.critical/.dim at equal CSS
  // specificity (it's declared later in app.css) -- set the color inline
  // instead of relying on class-combination cascade order.
  const outcomeColor = s.outcome === 'kill' ? 'var(--good)' : (s.outcome === 'wipe' ? 'var(--critical)' : 'var(--ink-muted)');
  const outcomeText = s.outcome === 'kill' ? 'KILL' : (s.outcome === 'wipe' ? 'WIPE' : 'unclear');
  box.innerHTML = `
    <div class="panel" style="margin-top:14px">
      <div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap">
        <span class="pill" style="font-weight:700;letter-spacing:.03em;color:${outcomeColor}">${outcomeText}</span>
        <b>${esc(s.boss_name)}</b>
        ${s.phases_seen.length ? `<span class="dim">reached: ${s.phases_seen.map(esc).join(' → ')}</span>` : ''}
      </div>
    </div>`;
}

function renderPullModal(d) {
  const rows = d.players.map(p => {
    const mitText = (p.taken > 0 || p.mitigated > 0) ? `${Math.round(p.mitigated)}%` : '—';
    return `<tr class="clickable" onclick="openBreakdown(${d.pull}, '${esc(p.name).replace(/'/g, "\\'")}')">
      <td class="name">${esc(p.name)}${classTag(p)}</td>
      <td class="accent">${fmt(p.dps)}</td>
      <td class="good">${fmt(p.hps)}</td>
      <td>${fmt(p.taken)}</td>
      <td>${mitText}</td>
      <td>${p.deaths}</td>
    </tr>`;
  }).join('');
  $('#modal-body').innerHTML = `
    <div class="modal-head">
      <div>
        <h3>Pull #${d.pull}${d.label ? ' — ' + esc(d.label) : ''}</h3>
        <div class="sub">${d.duration.toFixed(1)}s · double-click a player for ability breakdown</div>
      </div>
    </div>
    ${d.can_upload ? '<div id="m-summary-box"></div><div id="m-review-box" style="margin-top:14px"></div>' : ''}
    <div class="tw"><table><thead><tr>
      <th>Player</th><th>DPS</th><th>HPS</th><th>Damage Taken</th><th>Mitigated</th><th>Deaths</th>
    </tr></thead><tbody>${rows}</tbody></table></div>
    <div style="margin-top:14px">
      <button id="modal-upload" ${d.can_upload ? '' : 'disabled title="No line-range data for this pull (imported/merged, or recorded before this feature)"'}>
        Upload This Pull to Parsely
      </button>
      <span id="modal-upload-status" class="sub" style="margin-left:8px"></span>
    </div>
    ${d.can_upload ? `
      <div class="panel" id="m-timeline-panel" style="margin-top:14px">
        <h2>Timeline<span class="sub" style="margin-left:8px;font-weight:400">
          drag across the chart to select a range and recalculate stats for just that slice</span></h2>
        <div id="m-timeline-box" class="chart-wrap" style="min-height:220px"><div class="loading">Re-reading the log…</div></div>
        <div id="m-timeline-summary"></div>
      </div>
      <div id="m-deaths-box" style="margin-top:14px"></div>
      <div id="m-burn-box" style="margin-top:14px"></div>
      <div id="m-effects-box" style="margin-top:14px"></div>
      <div id="m-log-box" style="margin-top:14px"></div>` : ''}`;
  if (d.can_upload) {
    $('#modal-upload').onclick = () => uploadPull(d.pull);
  }
  $('#modal').classList.add('open');
}

async function loadPullTimeline(pullNum, totalDuration) {
  const box = $('#m-timeline-box');
  if (!box) return;
  let tl;
  try {
    tl = await api(`/api/history/${pullNum}/timeline`);
  } catch {
    tl = null;
  }
  if (!tl || tl.error || !Object.keys(tl.players).length) {
    box.innerHTML = '<div class="empty">No timeline data for this pull.</div>';
    return;
  }
  timelineChart(box, $('#m-timeline-summary'), tl, totalDuration);
}

/* Boss HP against time for this pull, laid over every other pull of the
   same boss in History (the server finds them; see _burndown_overlay).
   Loads only when opened -- each pull is a re-read of its slice of the log. */
function renderBurndownInto(box, pullNum, url) {
  if (!box) return;
  url = url || `/api/history/${pullNum}/burndown`;
  box.innerHTML = `<details class="panel">
    <summary style="cursor:pointer"><h2 style="display:inline">Boss burndown</h2>
      <span class="sub" style="margin-left:8px;font-weight:400">boss HP over time, this pull vs your other pulls of the same boss</span></summary>
    <div class="bd-body" style="margin-top:10px"></div></details>`;
  const det = box.querySelector('details'), body = box.querySelector('.bd-body');
  let loaded = false;
  det.addEventListener('toggle', async () => {
    if (!det.open || loaded) return;
    loaded = true;
    body.innerHTML = '<div class="loading">Reading the log…</div>';
    const res = await api(url);
    if (res.error || !res.entity) {
      body.innerHTML = '<div class="empty">No boss HP data in this pull (no enemy with a boss-sized health pool).</div>';
      return;
    }
    drawBurndown(body, res);
  });
}

function drawBurndown(body, res) {
  const W = 640, H = 250, L = 40, R = 14, T = 10, B = 26;
  const maxT = Math.max(60, ...res.pulls.map(p => p.end));
  const X = t => L + (t / maxT) * (W - L - R);
  const Y = pct => T + ((100 - pct) / 100) * (H - T - B);
  const clock = t => `${Math.floor(t / 60)}:${String(Math.round(t % 60)).padStart(2, '0')}`;
  const path = p => {
    // Step line: HP holds its value until the next sample, then drops.
    let d = '', prev = null;
    for (const [t, pct] of p.series) {
      d += prev === null ? `M${X(t).toFixed(1)},${Y(pct).toFixed(1)}`
        : `L${X(t).toFixed(1)},${Y(prev).toFixed(1)}L${X(t).toFixed(1)},${Y(pct).toFixed(1)}`;
      prev = pct;
    }
    return d + `L${X(p.end).toFixed(1)},${Y(prev).toFixed(1)}`;
  };
  const grid = [0, 25, 50, 75, 100].map(v => `
    <line x1="${L}" x2="${W - R}" y1="${Y(v)}" y2="${Y(v)}" stroke="currentColor" stroke-opacity=".12"/>
    <text x="${L - 6}" y="${Y(v) + 4}" text-anchor="end" font-size="10" fill="currentColor" opacity=".6">${v}%</text>`).join('');
  const ticks = [];
  for (let t = 0; t <= maxT; t += maxT > 600 ? 120 : 60) ticks.push(t);
  const xaxis = ticks.map(t => `<text x="${X(t)}" y="${H - 8}" text-anchor="middle" font-size="10"
      fill="currentColor" opacity=".6">${clock(t)}</text>`).join('');
  const others = res.pulls.filter(p => !p.current)
    .map(p => `<path d="${path(p)}" fill="none" stroke="currentColor" stroke-opacity=".35" stroke-width="1.5"/>`).join('');
  const cur = res.pulls.find(p => p.current);
  const rows = [...res.pulls].sort((a, b) => (a.lowest_pct ?? 101) - (b.lowest_pct ?? 101)).map(p => `
    <tr ${p.current ? 'style="font-weight:700"' : (p.pull ? `class="clickable" onclick="openPull(${p.pull})"` : '')}>
      <td style="text-align:left">${p.label ? esc(p.label) : `Pull ${p.pull}`}${p.current ? ' (this pull)' : ''}</td>
      <td>${clock(p.end)}</td><td>${p.lowest_pct == null ? '—' : p.lowest_pct.toFixed(1) + '%'}</td></tr>`).join('');
  body.innerHTML = `
    <div class="sub" style="margin-bottom:6px">${esc(res.entity)}${res.pulls.length < 2
      ? ' — no other pulls of this boss in your history yet' : ''}</div>
    <svg viewBox="0 0 ${W} ${H}" style="width:100%;max-width:720px;display:block" role="img"
      aria-label="Boss health over time for ${res.pulls.length} pull(s)">
      ${grid}${xaxis}${others}
      <path d="${path(cur)}" fill="none" stroke="var(--s1)" stroke-width="2.6"/>
    </svg>
    <div class="tw" style="margin-top:8px"><table>
      <thead><tr><th style="text-align:left">Pull</th><th>Length</th><th>Lowest HP</th></tr></thead>
      <tbody>${rows}</tbody></table></div>`;
}

/* Searchable raw-event view of one pull. Nothing loads until the panel is
   opened, since a big pull is tens of thousands of events; after that it
   pages 200 at a time. `urlFor(params)` builds the History or Deep Dive URL. */
function renderLogInto(box, urlFor) {
  if (!box) return;
  const kinds = [['', 'All'], ['damage', 'Damage'], ['heal', 'Healing'], ['cast', 'Casts'],
                 ['effect', 'Buffs & debuffs'], ['death', 'Deaths'], ['other', 'Other']];
  box.innerHTML = `<details class="panel">
    <summary style="cursor:pointer"><h2 style="display:inline">Combat log</h2>
      <span class="sub" style="margin-left:8px;font-weight:400">search this pull's raw events</span></summary>
    <div class="filters" style="margin-top:10px">
      <label class="fld"><span>Search</span><input class="lg-q" size="26" placeholder="e.g. smash boss"></label>
      <label class="fld"><span>Kind</span><select class="lg-kind">
        ${kinds.map(([v, l]) => `<option value="${v}">${l}</option>`).join('')}</select></label>
      <button class="lg-go">Search</button><span class="sub lg-count"></span>
    </div>
    <div class="tw"><table>
      <thead><tr><th style="text-align:left">Time</th><th style="text-align:left">Source</th>
        <th style="text-align:left">Target</th><th style="text-align:left">Ability</th>
        <th style="text-align:left">Effect</th><th>Amount</th></tr></thead>
      <tbody class="lg-rows"></tbody></table></div>
    <button class="lg-more" style="display:none;margin-top:8px">Load more</button>
  </details>`;
  const q = box.querySelector('.lg-q'), kind = box.querySelector('.lg-kind');
  const body = box.querySelector('.lg-rows'), more = box.querySelector('.lg-more');
  const count = box.querySelector('.lg-count');
  let shown = 0, loaded = false;
  const clock = t => `${Math.floor(t / 60)}:${(t % 60).toFixed(1).padStart(4, '0')}`;
  const L = 'text-align:left';
  const row = r => `<tr>
    <td class="dim" style="${L}">${clock(r.t)}</td><td style="${L}">${esc(r.source || '')}</td>
    <td class="dim" style="${L}">${esc(r.target || '')}</td><td style="${L}">${esc(r.ability || '')}</td>
    <td class="dim" style="${L}">${esc(r.effect || '')}</td>
    <td style="color:${r.kind === 'damage' ? 'var(--critical)' : r.kind === 'heal' ? 'var(--good)' : 'inherit'}">${
      r.amount != null ? fmt(r.amount) + (r.crit ? '*' : '') : ''}</td></tr>`;
  const load = async reset => {
    if (reset) { shown = 0; body.innerHTML = ''; }
    count.textContent = 'Reading…';
    const params = new URLSearchParams({ q: q.value.trim(), kind: kind.value, offset: shown, limit: 200 });
    const res = await api(urlFor(params.toString()));
    if (res.error) { count.textContent = res.error; return; }
    body.insertAdjacentHTML('beforeend', res.rows.map(row).join(''));
    shown += res.rows.length;
    count.textContent = res.total ? `showing ${shown.toLocaleString()} of ${res.total.toLocaleString()}` : 'no matching events';
    more.style.display = shown < res.total ? '' : 'none';
  };
  box.querySelector('details').addEventListener('toggle', e => {
    if (e.target.open && !loaded) { loaded = true; load(true); }
  });
  box.querySelector('.lg-go').addEventListener('click', () => load(true));
  q.addEventListener('keydown', e => { if (e.key === 'Enter') load(true); });
  more.addEventListener('click', () => load(false));
}

async function loadPullEffects(pullNum) {
  const box = $('#m-effects-box');
  if (!box) return;
  const res = await api(`/api/history/${pullNum}/effects`);
  if (res.error) return;  // optional section: say nothing rather than clutter
  renderEffectsInto(box, res);
}

/* "12,400 / 9,100 +36%": a player's DPS while an effect was up vs the rest of
   the pull. Blank for enemies and when either side was too short to compare. */
function effectDps(e) {
  if (e.dps_with == null || e.dps_without == null) return '<span class="dim">—</span>';
  const uplift = e.dps_without > 0 ? Math.round(100 * (e.dps_with - e.dps_without) / e.dps_without) : null;
  const colour = uplift == null ? '' : (uplift >= 0 ? 'var(--good)' : 'var(--critical)');
  return `${fmt(e.dps_with)} / ${fmt(e.dps_without)}` + (uplift == null ? '' :
    ` <span style="color:${colour}">${uplift >= 0 ? '+' : ''}${uplift}%</span>`);
}

/* Buff/debuff uptime for one target at a time. The server returns every
   player plus the busiest few NPCs (see analysis/effects.py), so switching
   target is a local re-render, not another log re-read. */
function renderEffectsInto(box, data) {
  if (!data || !data.targets || !data.targets.length) { box.innerHTML = ''; return; }
  const players = data.targets.filter(t => t.is_player);
  const npcs = data.targets.filter(t => !t.is_player);
  const option = t => `<option value="${esc(t.name)}">${esc(t.name)}</option>`;
  const hiddenNpcs = (data.npc_targets_total || 0) - npcs.length;
  box.innerHTML = `<div class="panel">
    <h2>Buffs &amp; debuffs<span class="sub" style="margin-left:8px;font-weight:400">
      uptime on one target, from the combat log</span></h2>
    <div class="filters"><label class="fld"><span>Target</span><select>
      ${players.length ? `<optgroup label="Players">${players.map(option).join('')}</optgroup>` : ''}
      ${npcs.length ? `<optgroup label="Enemies &amp; others">${npcs.map(option).join('')}</optgroup>` : ''}
    </select></label></div>
    <div class="tw"><table>
      <thead><tr><th>Effect</th><th>Applied</th><th></th><th>Uptime</th><th>Longest</th>
        <th title="This player's damage per second while the effect was up, versus the rest of the pull">DPS with / without</th></tr></thead>
      <tbody class="fx-rows"></tbody>
    </table></div>
    <p class="sub">SWTOR only logs when an effect changes, so one already active at the start of the pull
      and never refreshed or removed during it can't be seen here. "DPS with / without" compares a player's
      damage while the effect was up to the rest of the pull: buffs often line up with burst phases, so it
      shows a pattern, not proof the effect caused it.${hiddenNpcs > 0
        ? ` Showing the ${npcs.length} busiest of ${data.npc_targets_total} non-player targets.` : ''}</p>
  </div>`;
  const select = box.querySelector('select');
  const body = box.querySelector('.fx-rows');
  const draw = () => {
    const t = data.targets.find(x => x.name === select.value);
    body.innerHTML = t && t.effects.length ? t.effects.map(e => `<tr>
      <td class="name">${esc(e.name)}</td>
      <td class="dim">${e.applications || '—'}</td>
      <td style="width:110px"><div class="meter" style="background:rgba(58,168,118,.18)">
        <i style="width:${Math.min(100, e.uptime_pct).toFixed(0)}%;background:var(--good)"></i></div></td>
      <td>${e.uptime_pct.toFixed(0)}% <span class="dim">(${e.uptime_seconds.toFixed(0)}s)</span></td>
      <td class="dim">${e.longest_seconds.toFixed(0)}s</td>
      <td>${effectDps(e)}</td></tr>`).join('')
      : '<tr><td colspan="6" class="dim">No effects logged on this target.</td></tr>';
  };
  select.addEventListener('change', draw);
  draw();
}

async function loadPullDeaths(pullNum, pull) {
  const box = $('#m-deaths-box');
  if (!box) return;
  const res = await api(`/api/history/${pullNum}/deaths`);
  if (res.error || !res.reports || !res.reports.length) return;  // no deaths -- say nothing, don't clutter
  renderDeathsInto(box, res, pull);
}

/* Ported from analysis/static/app.js -- same StarParse-style timeline
   scrubber the corpus browser uses, just fed from a live/History pull
   instead of the corpus index. */
function timelineChart(box, summaryEl, tl, totalDuration) {
  const names = Object.keys(tl.players);
  const n = tl.duration > 0 ? Math.max(1, Math.ceil(tl.duration / tl.bucket_seconds)) : 1;
  const totalDmg = new Array(n).fill(0);
  names.forEach(name => tl.players[name].damage.forEach((v, i) => { totalDmg[i] += v; }));

  const H = 220, pad = { l: 60, r: 16, t: 26, b: 30 };
  const W = Math.max(560, Math.round(box.clientWidth || 900));
  const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
  const hiRaw = Math.max(...totalDmg, 1) / tl.bucket_seconds;
  const mag = Math.pow(10, Math.floor(Math.log10(hiRaw || 1)));
  const hi = Math.ceil((hiRaw * 1.1) / (mag / 2 || 1)) * (mag / 2 || 1) || 1;

  const X = i => pad.l + (i / Math.max(n - 1, 1)) * iw;
  const Y = v => pad.t + ih - Math.min(v / hi, 1) * ih;

  let grid = '';
  for (let k = 0; k <= 3; k++) {
    const v = hi * k / 3, y = Y(v);
    grid += `<line class="gridline" x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}"/>
             <text x="${pad.l - 8}" y="${y + 3.5}" text-anchor="end">${compact(v)}</text>`;
  }

  const totalLine = totalDmg.map((v, i) =>
    `${i ? 'L' : 'M'}${X(i).toFixed(1)},${Y(v / tl.bucket_seconds).toFixed(1)}`).join('');
  const totalArea = `${totalLine}L${X(n - 1).toFixed(1)},${Y(0)}L${X(0).toFixed(1)},${Y(0)}Z`;

  let phaseMarks = '';
  (tl.phases || []).forEach(p => {
    const bi = Math.min(n - 1, p.start_offset / tl.bucket_seconds);
    const x = X(bi);
    phaseMarks += `<line x1="${x.toFixed(1)}" y1="${pad.t}" x2="${x.toFixed(1)}" y2="${pad.t + ih}"
        stroke="var(--ink-muted)" stroke-width="1" stroke-dasharray="3 3" opacity=".5"/>
      <text x="${x.toFixed(1)}" y="${pad.t - 8}" text-anchor="start" transform="rotate(0)"
        style="font-size:9.5px">${esc(p.name)}</text>`;
  });

  const playerOptions = names
    .sort((a, b) => tl.players[b].damage.reduce((s, v) => s + v, 0) - tl.players[a].damage.reduce((s, v) => s + v, 0))
    .map(nm => `<option value="${esc(nm)}">${esc(nm)}</option>`).join('');

  box.innerHTML = `
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:6px">
      <label class="fld"><span>Highlight</span>
        <select id="tl-player"><option value="">— total raid damage only —</option>${playerOptions}</select>
      </label>
      <button id="tl-reset" class="ghost" style="display:none">Clear selection</button>
    </div>
    <svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="Damage over time for this pull">
      ${grid}
      <path d="${totalArea}" fill="var(--s1)" opacity=".12"/>
      <path d="${totalLine}" fill="none" stroke="var(--s1)" stroke-width="2"
            stroke-linejoin="round" stroke-linecap="round" opacity=".55"/>
      <path id="tl-hl" d="" fill="none" stroke="var(--s2)" stroke-width="2"
            stroke-linejoin="round" stroke-linecap="round"/>
      ${phaseMarks}
      <rect id="tl-sel" x="0" y="${pad.t}" width="0" height="${ih}" fill="var(--s1)" opacity=".14" style="display:none"/>
      <line class="axis" x1="${pad.l}" y1="${pad.t + ih}" x2="${W - pad.r}" y2="${pad.t + ih}"/>
      <rect id="tl-hit" x="${pad.l}" y="${pad.t}" width="${iw}" height="${ih}" fill="transparent" style="cursor:crosshair"/>
    </svg>
    <div class="tooltip" id="tl-tip"></div>`;

  const svg = box.querySelector('svg'), sel = box.querySelector('#tl-sel'), hit = box.querySelector('#tl-hit');
  const hl = box.querySelector('#tl-hl'), tip = box.querySelector('#tl-tip'), resetBtn = box.querySelector('#tl-reset');
  const playerSel = box.querySelector('#tl-player');

  const bucketAt = clientX => {
    const r = svg.getBoundingClientRect();
    const sx = (clientX - r.left) / r.width * W;
    return Math.max(0, Math.min(n - 1, Math.round((sx - pad.l) / iw * (n - 1))));
  };

  function drawHighlight() {
    const name = playerSel.value;
    if (!name) { hl.setAttribute('d', ''); return; }
    const arr = tl.players[name].damage;
    hl.setAttribute('d', arr.map((v, i) =>
      `${i ? 'L' : 'M'}${X(i).toFixed(1)},${Y(v / tl.bucket_seconds).toFixed(1)}`).join(''));
  }
  playerSel.onchange = drawHighlight;

  function renderSummary(fromBucket, toBucket) {
    const lo = Math.min(fromBucket, toBucket), hi2 = Math.max(fromBucket, toBucket);
    const span = (hi2 - lo + 1) * tl.bucket_seconds;
    const rows = names.map(name => {
      const p = tl.players[name];
      const dmg = p.damage.slice(lo, hi2 + 1).reduce((a, b) => a + b, 0);
      const heal = p.healing.slice(lo, hi2 + 1).reduce((a, b) => a + b, 0);
      return { name, dmg, heal };
    }).filter(r => r.dmg || r.heal).sort((a, b) => b.dmg - a.dmg);
    if (!rows.length) { summaryEl.innerHTML = ''; return; }
    summaryEl.innerHTML = `<div class="sub" style="margin:10px 0 6px">
        Selected ${dur(span)} (${dur(lo * tl.bucket_seconds)}–${dur((hi2 + 1) * tl.bucket_seconds)} into the pull)</div>
      <div class="tw"><table><thead><tr><th>Player</th><th>DPS</th><th>Damage</th><th>HPS</th><th>Healing</th></tr></thead>
      <tbody>${rows.map(r => `<tr><td class="name">${esc(r.name)}</td>
        <td>${fmt(r.dmg / Math.max(span, 1))}</td><td class="dim">${compact(r.dmg)}</td>
        <td>${fmt(r.heal / Math.max(span, 1))}</td><td class="dim">${compact(r.heal)}</td></tr>`).join('')}
      </tbody></table></div>`;
  }

  let dragStart = null;
  hit.addEventListener('mousedown', e => {
    dragStart = bucketAt(e.clientX);
    sel.style.display = 'block';
    resetBtn.style.display = 'inline-block';
  });
  hit.addEventListener('mousemove', e => {
    const b = bucketAt(e.clientX);
    tip.classList.add('show');
    const r = svg.getBoundingClientRect();
    tip.style.left = (X(b) / W * r.width) + 'px';
    tip.style.top = '4px';
    const t = b * tl.bucket_seconds;
    tip.innerHTML = `<div class="t-row">${dur(t)} into the pull</div>`;
    if (dragStart === null) return;
    const lo = Math.min(dragStart, b), hi2 = Math.max(dragStart, b);
    sel.setAttribute('x', X(lo)); sel.setAttribute('width', Math.max(1, X(hi2) - X(lo)));
  });
  hit.addEventListener('mouseleave', () => { tip.classList.remove('show'); });
  window.addEventListener('mouseup', e => {
    if (dragStart === null) return;
    const end = bucketAt(e.clientX);
    if (end === dragStart) {
      sel.style.display = 'none'; resetBtn.style.display = 'none';
      summaryEl.innerHTML = '';
    } else {
      renderSummary(dragStart, end);
    }
    dragStart = null;
  });
  resetBtn.onclick = () => {
    sel.style.display = 'none'; resetBtn.style.display = 'none'; summaryEl.innerHTML = '';
  };
}

/* Ported from analysis/static/app.js -- same death-forensics rendering the
   corpus browser uses, adapted to write into a given container instead of
   a fixed page section. */
// ------------------------------------------------- post-wipe review
// All wording comes finished from analysis/review.py; this only lays it out.
const REVIEW_COLOURS = { first: 'var(--critical)', chain: 'var(--serious)', contributing: 'var(--serious)',
  cascade: 'var(--ink-muted)', survived_pull: 'var(--ink-muted)', post_kill: 'var(--ink-muted)' };

function reviewStripSvg(s) {
  const W = 640, L = 10, R = 630, span = Math.max(s.to_secs - s.from_secs, 1);
  // Name rows come from analysis/review.py (_place_labels): row 0 sits just
  // above the axis and each further row 14 units higher. With more than two
  // rows everything moves down to make room, so the strip grows taller.
  const lanes = Math.max(s.label_lanes || 2, 1), ROW = 14;
  const off = Math.max(0, ROW * lanes - 31);
  const axis = 58 + off, collapseY = 42 + off - ROW * lanes;
  const x = t => (L + (t - s.from_secs) / span * (R - L)).toFixed(1);
  const step = span <= 60 ? 10 : span <= 150 ? 20 : 30;
  let g = `<line x1="${L}" y1="${axis}" x2="${R}" y2="${axis}" stroke="var(--baseline)"/>`;
  for (let t = Math.ceil(s.from_secs / step) * step; t <= s.to_secs; t += step) {
    g += `<line x1="${x(t)}" y1="${axis}" x2="${x(t)}" y2="${axis + 5}" stroke="var(--baseline)"/>
      <text x="${x(t)}" y="${axis + 18}" text-anchor="middle">${t} s</text>`;
  }
  if (s.collapse_at != null && s.collapse_at >= s.from_secs && s.collapse_at <= s.to_secs) {
    const cx = Number(x(s.collapse_at));
    g += `<line x1="${cx}" y1="${collapseY + 3}" x2="${cx}" y2="${axis + 6}" stroke="var(--ink-muted)" stroke-dasharray="3 3"/>
      <text x="${cx + 4}" y="${collapseY}" ${cx > R - 70 ? `text-anchor="end" transform="translate(-8 0)"` : ''}>raid collapsed</text>`;
  }
  const decisive = s.markers.filter(m => ['first', 'chain', 'contributing'].includes(m.consequence));
  s.markers.forEach(m => {
    const c = REVIEW_COLOURS[m.consequence] || 'var(--ink-muted)';
    if (m.window) g += `<line x1="${x(Math.max(m.window[0], s.from_secs))}" y1="${axis - 10}" x2="${x(m.window[1])}" y2="${axis - 10}"
      stroke="${c}" stroke-width="3" stroke-linecap="round"><title>last realistic window</title></line>`;
    const big = m.consequence === 'first';
    g += `<circle cx="${x(m.t)}" cy="${axis}" r="${big ? 6 : decisive.includes(m) ? 5 : 3.5}" fill="${c}">
      <title>${esc(m.victim)} at ${m.t.toFixed(1)} s</title></circle>`;
  });
  decisive.forEach((m, i) => {
    const lane = m.lane != null ? m.lane : i % 2;
    const lx = m.label_x != null ? m.label_x : x(m.t);
    g += `<text class="who" x="${lx}" y="${42 + off - ROW * lane}" text-anchor="middle">${esc(m.victim)}</text>`;
  });
  return `<svg class="rv-strip" viewBox="0 0 ${W} ${84 + off}" role="img"
    aria-label="Deaths from ${s.from_secs} to ${s.to_secs} seconds into the pull">${g}</svg>`;
}

function reviewCardHtml(c, open) {
  const ev = u => u.evidence ? ` <span class="ev">(${esc(u.evidence)})</span>` : '';
  const toolsHtml = c.tools.lines.map((l, i) =>
    `<div class="tools">${esc(l)}${i === 0 && c.tools.unused.length
      ? c.tools.unused.map(ev).join('') : ''}</div>`).join('');
  return `<details class="rv-card ${c.consequence === 'first' ? 'first' : ''}" ${open ? 'open' : ''}>
    <summary><span class="who">${esc(c.victim)}</span>
      <span class="meta">${[c.class, c.t.toFixed(1) + ' s', c.consequence === 'first' ? 'first death' : null, c.kind]
        .filter(Boolean).map(esc).join(' · ')}</span>
      <span class="rv-pill ${esc(c.verdict.tone)}" title="Confidence: ${esc(c.verdict.confidence)}">
        ${esc(c.verdict.label)} · ${esc(c.verdict.confidence)}</span></summary>
    <div class="body">${c.lines.map(l => `<div>${esc(l)}</div>`).join('')}${toolsHtml}</div>
  </details>`;
}

function renderReviewInto(box, rv, reload) {
  if (!rv.boss && !rv.decisive.length) { box.innerHTML = ''; return; }   // not a fight worth reviewing
  const outcome = rv.outcome === 'kill' ? ['KILL', 'var(--good)'] : rv.outcome === 'wipe' ? ['WIPE', 'var(--critical)']
    : [(rv.outcome || 'pull').toUpperCase(), 'var(--ink-muted)'];
  const anon = localStorage.getItem(REVIEW_ANON_KEY) === '1';
  box.innerHTML = `<div class="panel rv">
    <div class="rv-head">
      <span class="pill" style="font-weight:700;letter-spacing:.03em;color:${outcome[1]}">${outcome[0]}</span>
      <span class="rv-title">${esc(rv.boss || 'Pull')} &mdash; why ${rv.outcome === 'kill' ? 'it went the way it did' : 'we wiped'}</span>
      <label class="rv-anon" title="Replace player names with Player 1, 2, 3... in order of death, e.g. before sharing a screenshot">
        <input type="checkbox" ${anon ? 'checked' : ''}> hide names</label>
    </div>
    <div><div class="rv-headline">${esc(rv.headline)}</div>
      ${rv.detail ? `<div class="rv-detail">${esc(rv.detail)}</div>` : ''}</div>
    ${rv.strip ? `<div>${reviewStripSvg(rv.strip)}
      <div class="rv-legend"><span><i style="background:var(--critical)"></i>first death</span>
        <span><i style="background:var(--serious)"></i>decisive</span>
        <span><i style="background:var(--ink-muted)"></i>after the collapse</span>
        <span>bar = last realistic window</span></div></div>` : ''}
    ${rv.decisive.map((c, i) => reviewCardHtml(c, i === 0)).join('')}
    ${rv.cascade.length ? `<details class="rv-card"><summary><span class="meta">${rv.cascade.length} more
      death${rv.cascade.length === 1 ? '' : 's'} after the raid was already lost</span></summary>
      <div class="body">${rv.cascade.map(d => `<div>${esc(d.victim)} at ${d.t.toFixed(1)} s${d.cause ? ' &mdash; ' + esc(d.cause) : ''}</div>`).join('')}</div></details>` : ''}
    ${rv.after_kill.length ? `<div class="rv-hint">${rv.after_kill.length} more died after the boss was already dead
      (${rv.after_kill.map(d => esc(d.victim)).join(', ')}); not counted against the pull.</div>` : ''}
    ${rv.seen_before.length ? `<div><div class="rv-title" style="font-weight:600;margin-bottom:6px">Seen before${rv.boss ? ' on ' + esc(rv.boss) : ''}</div>
      <ul class="rv-list">${rv.seen_before.map(s => `<li>${esc(s.text)}</li>`).join('')}</ul></div>`
      : (rv.patterns_ready ? '' : `<div class="rv-hint">Recurring patterns appear here once the Deep Dive index has been rebuilt.</div>`)}
    <div class="rv-foot">${esc(rv.gloss)} ${esc(rv.note)}</div>
  </div>`;
  $('input[type=checkbox]', box).addEventListener('change', e => {
    localStorage.setItem(REVIEW_ANON_KEY, e.target.checked ? '1' : '0');
    reload();
  });
}

async function loadReviewInto(box, url) {
  box.innerHTML = '<div class="panel"><div class="loading">Working out why&hellip;</div></div>';
  const anon = localStorage.getItem(REVIEW_ANON_KEY) === '1';
  try {
    const rv = await api(url + (anon ? (url.includes('?') ? '&' : '?') + 'anonymize=1' : ''));
    if (rv.error) { box.innerHTML = ''; return; }
    renderReviewInto(box, rv, () => loadReviewInto(box, url));
  } catch { box.innerHTML = ''; }       // the review is an addition: its absence is not an error state
}

function renderDeathsInto(container, res, pull) {
  if (!res.reports.length) return;
  const s = res.summary;
  const top = s.killing_abilities[0];
  const wipe = res.reports.length >= 5 &&
    (Math.max(...res.reports.map(r => r.death_time)) - Math.min(...res.reports.map(r => r.death_time))) < 15;

  let html = `<div class="panel"><h2>Deaths in this pull<span class="sub" style="margin-left:8px;font-weight:400">${s.total_deaths} total</span></h2>`;

  if (wipe && top) html += `<div class="callout crit">
      <span class="ico">!</span><div><b>Looks like a wipe.</b>
      ${res.reports.length} players died within
      ${(Math.max(...res.reports.map(r => r.death_time)) - Math.min(...res.reports.map(r => r.death_time))).toFixed(1)}s
      of each other, most to <b>${esc(top.ability)}</b>.</div></div>`;
  html += '</div>';

  html += res.reports.map(r => {
    const mx = Math.max(...r.by_ability.map(a => a.total), 1);
    return `<div class="death">
      <div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap">
        <div><span class="who">${esc(r.victim)}</span>
          <span class="when"> died at ${r.death_time.toFixed(1)}s</span></div>
        <div class="when">${fmt(r.damage_in_window)} damage taken in the last ${r.window_seconds}s</div>
      </div>
      ${r.killing_blow ? `<div class="callout crit"><span class="ico">✕</span><div>
        Killed by <b>${esc(r.killing_blow.ability)}</b>
        from ${esc(r.killing_blow.source || 'unknown')} for
        <b>${fmt(r.killing_blow.amount)}</b></div></div>` : ''}
      <div class="tw"><table>
        <thead><tr><th>Incoming</th><th>Total</th><th></th><th>Hits</th><th>Biggest</th><th>From</th></tr></thead>
        <tbody>${r.by_ability.map(a => `<tr>
          <td class="name">${esc(a.ability)}</td>
          <td>${fmt(a.total)}</td>
          <td style="width:110px"><div class="meter" style="background:rgba(208,59,59,.18)">
            <i style="width:${(a.total / mx * 100).toFixed(0)}%;background:var(--critical)"></i></div></td>
          <td class="dim">${a.hits}</td>
          <td class="warning">${fmt(a.max)}</td>
          <td class="dim">${esc(a.sources.slice(0, 2).join(', '))}</td></tr>`).join('')}
        </tbody></table></div>
    </div>`;
  }).join('');

  container.innerHTML = html;
}

async function uploadPull(pullNum) {
  const notes = prompt('Optional note for this upload:') || null;
  $('#modal-upload-status').textContent = 'Uploading...';
  const result = await post(`/api/history/${pullNum}/upload`, { notes });
  $('#modal-upload-status').innerHTML = result.success
    ? parselyLinkHtml(result.link) : esc(`Failed: ${result.error}`);
}

async function openBreakdown(pullNum, name) {
  const b = await api(`/api/history/${pullNum}/player/${encodeURIComponent(name)}`);
  if (b.error) return;
  const s = b.stats;
  const statParts = [`APM ${s.apm}`];
  if (s.burst_dps != null) statParts.push(`Burst DPS ${fmt(s.burst_dps)}`);
  if (s.burst_hps != null) statParts.push(`Burst HPS ${fmt(s.burst_hps)}`);
  if (s.accuracy_pct != null) statParts.push(`Accuracy ${s.accuracy_pct}%`);
  if (s.crit_pct != null) statParts.push(`Crit ${s.crit_pct}%`);
  if (s.heal_crit_pct != null) statParts.push(`Heal Crit ${s.heal_crit_pct}%`);
  if (s.effective_hps != null) statParts.push(`Healing (Eff.) ${fmt(s.effective_hps)}`);
  if (s.times_interrupted) statParts.push(`Interrupted ${s.times_interrupted}x`);
  if (s.cc_casts) statParts.push(`CC Applied ${s.cc_casts}x`);
  if (s.raid_buff_casts) statParts.push(`Raid Buffs Used ${s.raid_buff_casts}x`);
  if (s.boss_dps != null) statParts.push(`Boss DPS ${fmt(s.boss_dps)}`);

  const abilityTable = (rows, keyLabel) => rows.length ? `
    <div class="tw"><table><thead><tr><th>${keyLabel}</th><th>Total</th></tr></thead><tbody>
      ${rows.map(r => `<tr><td class="name">${esc(r.ability ?? r.target ?? r.type)}</td><td>${fmt(r.amount)}</td></tr>`).join('')}
    </tbody></table></div>` : '<p class="empty">none</p>';

  $('#modal-body').innerHTML = `
    <div class="modal-head">
      <div>
        <h3>${esc(b.name)} — ability breakdown</h3>
        <div class="sub accent" style="font-weight:600">${statParts.join('   |   ') || 'No attacks/heals yet'}</div>
      </div>
    </div>
    <h2 style="font-size:13px">Damage by ability</h2>
    ${abilityTable(b.damage_by_ability, 'Ability')}
    <h2 style="font-size:13px;margin-top:14px">Healing by ability</h2>
    ${abilityTable(b.healing_by_ability, 'Ability')}
    <h2 style="font-size:13px;margin-top:14px">Damage by target</h2>
    ${abilityTable(b.damage_by_target, 'Target')}
    <h2 style="font-size:13px;margin-top:14px">Damage taken by type</h2>
    <div class="sub" style="margin-bottom:8px">Kinetic/energy is what armor mitigates; elemental/internal
      bypasses it -- a lot of elemental/internal here means more armor won't help.</div>
    ${abilityTable(b.damage_taken_by_type, 'Type')}
    <h2 style="font-size:13px;margin-top:14px">Crowd control applied</h2>
    ${abilityTable(b.cc_by_ability, 'Ability')}
    <h2 style="font-size:13px;margin-top:14px">Raid buffs used</h2>
    ${abilityTable(b.raid_buff_by_ability, 'Ability')}
    <h2 style="font-size:13px;margin-top:14px">Rotation Viewer</h2>
    <div class="sub" style="margin-bottom:8px">Splits this pull into segments bounded by every
      occurrence of an ability/effect name -- e.g. a recurring boss mechanic -- and shows this
      player's own cast sequence within each, with idle gaps (a GCD or more with no ability
      activated) flagged in red. Not a rotation optimizer -- it can't tell you what to cast
      instead, only where nothing was cast at all.</div>
    <div class="rotation-controls">
      <input type="text" id="rot-keyword" placeholder="e.g. Creeping Terror">
      <button id="rot-create">Create</button>
    </div>
    <div id="rot-results"></div>
    <div style="margin-top:14px"><button onclick="openPull(${pullNum})">&larr; Back to pull</button></div>`;
  $('#modal').classList.add('open');
  $('#rot-create').addEventListener('click', () => createRotation(pullNum, b.name));
  $('#rot-keyword').addEventListener('keydown', e => {
    if (e.key === 'Enter') createRotation(pullNum, b.name);
  });
}

async function createRotation(pullNum, name) {
  const keyword = $('#rot-keyword').value.trim();
  const results = $('#rot-results');
  if (!keyword) { results.innerHTML = '<p class="empty">Enter a keyword first.</p>'; return; }
  results.innerHTML = '<p class="empty">Loading…</p>';
  const r = await api(`/api/history/${pullNum}/player/${encodeURIComponent(name)}/rotation`
    + `?keyword=${encodeURIComponent(keyword)}`);
  if (r.error) { results.innerHTML = `<p class="empty">${esc(r.error)}</p>`; return; }
  results.innerHTML = r.segments.map(seg => {
    const statLine = [`DPS ${fmt(seg.dps)}`];
    if (seg.ehps) statLine.push(`EHPS ${fmt(seg.ehps)}`);
    if (seg.crit_pct) statLine.push(`Crit ${seg.crit_pct}%`);
    if (seg.idle_seconds) statLine.push(`Idle ${seg.idle_seconds}s`);
    const chips = seg.casts.length ? seg.casts.map(c => c.kind === 'gap' ? `
      <div class="rot-chip gap" title="No ability activated for this long">
        <div class="rot-chip-name">idle</div>
        <div class="rot-chip-amount">${c.seconds}s</div>
      </div>` : `
      <div class="rot-chip${c.is_heal ? ' heal' : ''}${c.is_critical ? ' crit' : ''}">
        <div class="rot-chip-name">${esc(c.ability)}</div>
        <div class="rot-chip-amount">${fmt(c.amount)}</div>
      </div>`).join('') : '<span class="empty">no casts landed</span>';
    return `
      <div class="rot-segment">
        <div class="rot-segment-head">
          <span class="accent" style="font-weight:600">${statLine.join('   ')}</span>
          <span class="sub">${seg.duration}s</span>
        </div>
        <div class="rot-chips">${chips}</div>
      </div>`;
  }).join('');
}
window.createRotation = createRotation;

window.openPull = openPull;
window.openBreakdown = openBreakdown;
window.closeModal = () => $('#modal').classList.remove('open');
$('#modal').onclick = e => { if (e.target.id === 'modal') closeModal(); };
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

// ------------------------------------------------------------ timers tab
const basename = p => p ? p.replace(/^.*[\\/]/, '') : '';

async function loadTimerRules() {
  const rules = await api('/api/timer_rules');
  const tbody = $('#rules-table tbody');
  const empty = $('#rules-empty');
  if (!rules.length) { tbody.innerHTML = ''; empty.style.display = ''; return; }
  empty.style.display = 'none';
  tbody.innerHTML = rules.map(r => `
    <tr>
      <td>${esc(r.keyword)}</td><td>${esc(r.label)}</td><td>${r.duration}</td>
      <td>${r.warn || '-'}</td><td>${r.countdown_from ? `last ${r.countdown_from}s` : '-'}</td>
      <td>${r.alert_at_stacks ? `alert at ${r.alert_at_stacks}` : '-'}</td>
      <td>${r.voice ? 'on' : 'off'}</td>
      <td>${r.audio_path ? esc(basename(r.audio_path)) : '-'}</td>
      <td><button class="rule-del" onclick="deleteRule(${r.index})">remove</button></td>
    </tr>`).join('');
}

async function deleteRule(index) {
  await post('/api/timer_rules/delete', { index });
  loadTimerRules();
}
window.deleteRule = deleteRule;

let pendingAudioPath = null;

$('#t-audio-pick').addEventListener('click', async () => {
  if (!window.pywebview) return;  // browser-only dev preview, no native dialog available
  const path = await pywebview.api.pick_audio_file();
  if (!path) return;
  pendingAudioPath = path;
  $('#t-audio-name').textContent = basename(path);
  $('#t-audio-clear').style.display = '';
});

$('#t-audio-clear').addEventListener('click', () => {
  pendingAudioPath = null;
  $('#t-audio-name').textContent = 'None (TTS)';
  $('#t-audio-clear').style.display = 'none';
});

$('#t-add').addEventListener('click', async () => {
  const keyword = $('#t-keyword').value.trim();
  const stacks = parseInt($('#t-stacks').value, 10) || 0;
  // A stack alert counts nothing down, so it needs no seconds.
  const duration = stacks > 0 ? (parseFloat($('#t-duration').value) || 0) : parseFloat($('#t-duration').value);
  if (!keyword || Number.isNaN(duration)) return;
  await post('/api/timer_rules', {
    keyword, label: $('#t-label').value.trim(), duration,
    warn: parseFloat($('#t-warn').value) || 0, voice: $('#t-voice').checked,
    countdown_from: parseInt($('#t-countdown').value, 10) || 0,
    alert_at_stacks: stacks,
    audio_path: pendingAudioPath,
  });
  $('#t-keyword').value = ''; $('#t-label').value = '';
  $('#t-duration').value = ''; $('#t-warn').value = ''; $('#t-countdown').value = ''; $('#t-stacks').value = '';
  pendingAudioPath = null;
  $('#t-audio-name').textContent = 'None (TTS)';
  $('#t-audio-clear').style.display = 'none';
  loadTimerRules();
});

// ----------------------------------------------------------- overlays tab
async function loadOverlays() {
  const state = await api('/api/overlays');
  $('#ov-lock').checked = state.locked;
  const hk = state.lock_hotkey || {};
  if (document.activeElement !== $('#ov-hotkey')) $('#ov-hotkey').value = hk.combo || '';
  $('#ov-hotkey-status').textContent = !hk.combo ? 'No hotkey set.'
    : hk.error ? `Not active: ${hk.error}` : `Active: ${hk.combo}`;
  const box = $('#overlay-groups');
  box.innerHTML = state.groups.map(group => `
    <div class="panel overlay-group">
      <h3>${esc(group)}</h3>
      ${state.items.filter(i => i.group === group).map(i => `
        <button class="overlay-toggle ${i.on ? 'on' : ''}" onclick="toggleOverlay('${i.key}')">
          ${esc(i.label)}
        </button>`).join('')}
    </div>`).join('');
  renderOpacity(state.items.filter(i => i.on));
}

// How see-through each open frame is. Only frames that are up get a slider:
// opacity is a property of the window, and is saved with its layout.
const DEFAULT_OPACITY = 0.55;
function renderOpacity(open) {
  const box = $('#overlay-opacity');
  if (!open.length) { box.innerHTML = '<p class="empty">Turn a frame on above to adjust how see-through it is.</p>'; return; }
  box.innerHTML = open.map(i => {
    const v = Math.round((i.opacity ?? DEFAULT_OPACITY) * 100);
    return `<label class="fld row" style="gap:10px;margin:4px 0">
      <span style="min-width:150px">${esc(i.label)}</span>
      <input type="range" min="25" max="100" step="5" value="${v}" data-opacity="${esc(i.key)}" style="width:180px">
      <span class="sub" data-opacity-label="${esc(i.key)}">${v}%</span></label>`;
  }).join('');
}
$('#overlay-opacity').addEventListener('input', e => {
  const key = e.target.dataset.opacity;
  if (key) $(`#overlay-opacity [data-opacity-label="${key}"]`).textContent = `${e.target.value}%`;
});
$('#overlay-opacity').addEventListener('change', e => {
  const key = e.target.dataset.opacity;
  if (key) post('/api/overlays/opacity', { key, opacity: e.target.value / 100 });
});

async function toggleOverlay(key) {
  await post('/api/overlays/toggle', { key });
  loadOverlays();
}
window.toggleOverlay = toggleOverlay;

$('#ov-lock').addEventListener('change', async e => {
  await post('/api/overlays/lock', { locked: e.target.checked });
});
async function setLockHotkey(combo) {
  const res = await post('/api/overlays/lock_hotkey', { combo });
  if (res.error) $('#ov-hotkey-status').textContent = res.error;
  else loadOverlays();
}
$('#ov-hotkey-set').addEventListener('click', () => setLockHotkey($('#ov-hotkey').value.trim()));
$('#ov-hotkey-clear').addEventListener('click', () => { $('#ov-hotkey').value = ''; setLockHotkey(''); });
$('#ov-clear').addEventListener('click', async () => {
  await post('/api/overlays/clear');
  loadOverlays();
});

// ------------------------------------------------------- overlay profiles
async function loadOverlayProfiles() {
  const names = await api('/api/overlay_profiles');
  loadAutoRules(names);
  const tbody = $('#ovp-table tbody');
  const empty = $('#ovp-empty');
  if (!names.length) { tbody.innerHTML = ''; empty.style.display = ''; return; }
  empty.style.display = 'none';
  tbody.innerHTML = names.map(name => `
    <tr>
      <td>${esc(name)}</td>
      <td>
        <button onclick="applyOverlayProfile('${esc(name)}')">Apply</button>
        <button class="rule-del" onclick="deleteOverlayProfile('${esc(name)}')">remove</button>
      </td>
    </tr>`).join('');
}

let autoRules = [];

function autoRuleLabel(r) {
  const size = r.group_size ? `${r.group_size}-player` : 'any size';
  const diff = r.difficulty ? r.difficulty[0].toUpperCase() + r.difficulty.slice(1) : 'any difficulty';
  return `${size} · ${diff}`;
}

async function loadAutoRules(profileNames) {
  autoRules = await api('/api/overlay_profiles/auto');
  $('#ovr-profile').innerHTML = profileNames.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join('');
  $('#ovr-add').disabled = !profileNames.length;
  const tbody = $('#ovr-table tbody');
  const empty = $('#ovr-empty');
  if (!autoRules.length) { tbody.innerHTML = ''; empty.style.display = ''; return; }
  empty.style.display = 'none';
  tbody.innerHTML = autoRules.map((r, i) => `
    <tr>
      <td>${esc(autoRuleLabel(r))}</td>
      <td>${esc(r.profile)}${profileNames.includes(r.profile) ? '' : ' <span class="dim">(deleted)</span>'}</td>
      <td><button class="rule-del" onclick="removeAutoRule(${i})">remove</button></td>
    </tr>`).join('');
}

async function saveAutoRules(rules) {
  await post('/api/overlay_profiles/auto', { rules });
  loadOverlayProfiles();
}

async function removeAutoRule(index) {
  await saveAutoRules(autoRules.filter((_, i) => i !== index));
}
window.removeAutoRule = removeAutoRule;

$('#ovr-add').addEventListener('click', async () => {
  const profile = $('#ovr-profile').value;
  if (!profile) return;
  const size = $('#ovr-size').value;
  await saveAutoRules([...autoRules, {
    group_size: size ? parseInt(size, 10) : null,
    difficulty: $('#ovr-diff').value || null,
    profile,
  }]);
});

async function applyOverlayProfile(name) {
  await post('/api/overlay_profiles/apply', { name });
  // The Tk thread applies the frames asynchronously (see gui.py's command
  // queue) -- give it a beat before re-reading state that depends on it.
  setTimeout(loadOverlays, 300);
}
window.applyOverlayProfile = applyOverlayProfile;

async function deleteOverlayProfile(name) {
  await post('/api/overlay_profiles/delete', { name });
  loadOverlayProfiles();
}
window.deleteOverlayProfile = deleteOverlayProfile;

$('#ovp-save').addEventListener('click', async () => {
  const name = $('#ovp-name').value.trim();
  if (!name) return;
  const btn = $('#ovp-save');
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Saving...';
  await post('/api/overlay_profiles/save', { name });
  $('#ovp-name').value = '';
  btn.textContent = original;
  btn.disabled = false;
  // Same async-apply caveat as above -- the save itself runs on the Tk
  // thread too, so the list needs a beat to reflect it.
  setTimeout(loadOverlayProfiles, 300);
});

// ---------------------------------------------------- character settings
async function loadCharacterSettings() {
  const data = await api('/api/character_settings');
  const input = $('#cs-alacrity');
  const saveBtn = $('#cs-save');
  if (data.character) {
    $('#cs-character').textContent = `Settings for: ${data.character}`;
    input.disabled = false;
    saveBtn.disabled = false;
    // Don't stomp on a value the user is actively typing mid-poll.
    if (document.activeElement !== input) input.value = data.alacrity_pct;
  } else {
    $('#cs-character').textContent = 'No character detected yet -- start watching a live log first.';
    input.disabled = true;
    saveBtn.disabled = true;
  }
}

$('#cs-save').addEventListener('click', async () => {
  const pct = parseFloat($('#cs-alacrity').value);
  if (Number.isNaN(pct) || pct < 0) return;
  const btn = $('#cs-save');
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Saving...';
  const result = await post('/api/character_settings', { alacrity_pct: pct });
  btn.textContent = result.ok ? 'Saved!' : (result.error || 'Failed');
  setTimeout(() => { btn.textContent = original; btn.disabled = false; }, 1200);
});

// ------------------------------------------------------------ import tab
function pywebviewApi() {
  if (window.pywebview && window.pywebview.api) return window.pywebview.api;
  return null;
}

$('#import-merge-btn').addEventListener('click', async () => {
  const capi = pywebviewApi();
  if (!capi) { $('#import-merge-result').textContent = 'File picker unavailable.'; return; }
  const paths = await capi.pick_files();
  if (!paths || !paths.length) return;
  $('#import-merge-result').textContent = 'Importing...';
  const result = await post('/api/import/merge', { paths });
  $('#import-merge-result').textContent = result.message || result.error || '';
});

$('#import-session-btn').addEventListener('click', async () => {
  const capi = pywebviewApi();
  if (!capi) { $('#import-session-result').textContent = 'File picker unavailable.'; return; }
  const paths = await capi.pick_files();
  if (!paths || !paths.length) return;
  $('#import-session-result').textContent = 'Importing...';
  const result = await post('/api/import/session', { paths });
  $('#import-session-result').textContent = result.message || result.error || '';
});

async function loadCleanupSettings() {
  const s = await api('/api/cleanup_settings');
  $('#cleanup-retention').value = s.retention_days || 0;
}

$('#cleanup-save').addEventListener('click', async () => {
  const retention_days = parseFloat($('#cleanup-retention').value) || 0;
  const result = await post('/api/cleanup_settings', { retention_days });
  $('#cleanup-result').textContent = result.ok ? 'Saved.' : (result.error || 'Failed');
});

$('#cleanup-now').addEventListener('click', async () => {
  $('#cleanup-result').textContent = 'Cleaning up...';
  const result = await post('/api/cleanup_now', {});
  $('#cleanup-result').textContent = result.ok
    ? `Compressed ${result.archived_count} old log file(s).`
    : (result.error || 'Failed');
});

// -------------------------------------------------------------- settings tab
// Checkbox semantics throughout the Settings tab are "checked = MUTED",
// matching the "Mute all sound" master switch it sits under. The Encounters
// tab inverts this on purpose -- there the column reads "Sound", so checked
// means audible, which is what you'd expect of a column with that heading.
const SND_LAYERS = ['timers', 'alerts', 'cooldowns', 'dots'];

async function loadAudioSettings() {
  const s = await api('/api/audio_settings');
  $('#snd-muted').checked = !!s.muted;
  const cats = s.category_muted || {};
  $('#snd-cat-boss').checked = !!cats.boss;
  $('#snd-cat-phase').checked = !!cats.phase;
  $('#snd-cat-custom').checked = !!cats.custom;
  const layers = s.layer_muted || {};
  SND_LAYERS.forEach(k => { $(`#snd-layer-${k}`).checked = !!layers[k]; });
  // A global mute makes every finer control moot -- grey them out rather
  // than leave them looking live but inert.
  $('#snd-categories').classList.toggle('disabled', !!s.muted);
  $('#snd-layers').classList.toggle('disabled', !!s.muted);
}

async function setEncounterSound(bossId, audible) {
  await post('/api/audio_settings', { encounter_muted: { [bossId]: !audible } });
}
window.setEncounterSound = setEncounterSound;

async function saveAudioSettings() {
  const layer_muted = {};
  SND_LAYERS.forEach(k => { layer_muted[k] = $(`#snd-layer-${k}`).checked; });
  await post('/api/audio_settings', {
    muted: $('#snd-muted').checked,
    category_muted: {
      boss: $('#snd-cat-boss').checked,
      phase: $('#snd-cat-phase').checked,
      custom: $('#snd-cat-custom').checked,
    },
    layer_muted,
  });
  const allMuted = $('#snd-muted').checked;
  $('#snd-categories').classList.toggle('disabled', allMuted);
  $('#snd-layers').classList.toggle('disabled', allMuted);
}

['#snd-muted', '#snd-cat-boss', '#snd-cat-phase', '#snd-cat-custom',
 ...SND_LAYERS.map(k => `#snd-layer-${k}`)].forEach(id => {
  $(id).addEventListener('change', saveAudioSettings);
});

$('#anon-btn').addEventListener('click', async () => {
  const capi = pywebviewApi();
  if (!capi) { $('#anon-result').textContent = 'File picker unavailable.'; return; }
  const path = await capi.pick_file();
  if (!path) return;
  $('#anon-result').textContent = 'Anonymizing...';
  const result = await post('/api/anonymize_log', { path });
  $('#anon-result').textContent = result.ok
    ? `Saved ${result.players_replaced} player name(s) scrubbed -> ${result.dest_path}`
    : (result.error || 'Failed');
});

// ----------------------------------------------------------- parsely tab
async function loadParselySettings() {
  const s = await api('/api/parsely_settings');
  $('#p-username').value = s.username || '';
  $('#p-password').value = '';
  $('#p-guild').value = s.guild || '';
  $('#p-guildlog').checked = !!s.guild_log;
  $('#p-visibility').value = String(s.visibility ?? 1);
}

$('#p-save').addEventListener('click', async () => {
  await post('/api/parsely_settings', {
    username: $('#p-username').value, password: $('#p-password').value,
    guild: $('#p-guild').value, guild_log: $('#p-guildlog').checked,
    visibility: parseInt($('#p-visibility').value, 10),
  });
  $('#p-status').textContent = 'Settings saved.';
});

$('#p-upload-file').addEventListener('click', async () => {
  const capi = pywebviewApi();
  if (!capi) { $('#p-status').textContent = 'File picker unavailable.'; return; }
  const path = await capi.pick_file();
  if (!path) return;
  const notes = prompt('Optional note for this upload:') || null;
  $('#p-status').textContent = 'Uploading...';
  const result = await post('/api/parsely/upload_path', { path, notes });
  $('#p-status').innerHTML = result.success
    ? parselyLinkHtml(result.link) : esc(`Upload failed: ${result.error}`);
});

// Bulk upload: the server does the work in the background (throttled, with
// backoff); this just starts it and shows where it's got to.
let bulkTimer = null;
const BULK_LABEL = { pending: 'waiting', uploading: 'uploading…', retrying: 'busy, retrying…',
                     done: 'done', failed: 'failed', skipped: 'skipped', cancelled: 'cancelled' };
async function refreshBulk() {
  const s = await api('/api/parsely/bulk');
  $('#p-bulk-cancel').style.display = s.running ? '' : 'none';
  $('#p-bulk-pick').disabled = s.running;
  if (!s.total) { $('#p-bulk-box').innerHTML = ''; return; }
  const head = s.running ? `Uploading… ${s.done} of ${s.total} done${s.failed ? `, ${s.failed} failed` : ''}`
                         : `Finished: ${s.done} of ${s.total} uploaded${s.failed ? `, ${s.failed} failed` : ''}`;
  $('#p-bulk-box').innerHTML = `<div class="sub" style="margin-bottom:6px">${esc(head)}</div>
    <div class="tw"><table><thead><tr><th style="text-align:left">Log</th><th>Status</th><th>Link / reason</th></tr></thead>
    <tbody>${s.items.map(i => `<tr><td style="text-align:left">${esc(i.name)}</td>
      <td>${esc(BULK_LABEL[i.status] || i.status)}${i.attempts > 1 ? ` (try ${i.attempts})` : ''}</td>
      <td>${i.link ? parselyLinkHtml(i.link) : esc(i.error || '')}</td></tr>`).join('')}</tbody></table></div>`;
  clearTimeout(bulkTimer);
  if (s.running) bulkTimer = setTimeout(refreshBulk, 2000);
}
$('#p-bulk-pick').addEventListener('click', async () => {
  const capi = pywebviewApi();
  if (!capi) { $('#p-status').textContent = 'File picker unavailable.'; return; }
  const paths = await capi.pick_files();
  if (!paths || !paths.length) return;
  if (!confirm(`Upload ${paths.length} log file(s) to Parsely, one at a time?`)) return;
  const res = await post('/api/parsely/bulk', { paths });
  if (res.error) { $('#p-status').textContent = res.error; return; }
  $('#p-status').textContent = '';
  refreshBulk();
});
$('#p-bulk-cancel').addEventListener('click', async () => {
  await post('/api/parsely/bulk/cancel', {});
  refreshBulk();
});

$('#p-upload-current').addEventListener('click', async () => {
  const notes = prompt('Optional note for this upload:') || null;
  $('#p-status').textContent = 'Uploading...';
  const result = await post('/api/parsely/upload_current', { notes });
  $('#p-status').innerHTML = result.success
    ? parselyLinkHtml(result.link) : esc(`Upload failed: ${result.error}`);
});

// --------------------------------------------------------- update banner
// The backend only checks GitHub once, at startup (see main.py's
// UpdateHolder) -- no need to keep polling /api/update for the rest of
// the session. Check once on load, then once more shortly after in case
// that background thread hadn't finished yet on first paint.
let updateDismissed = false;
async function checkForUpdate() {
  if (updateDismissed) return;
  try {
    const data = await api('/api/update');
    if (data.available && !updateDismissed) {
      $('#update-banner-text').textContent = `A new version is available: v${data.version}`;
      $('#update-banner-link').href = data.url;
      // Older releases (or a hand-cut one) might not have a zip attached --
      // self-update needs it, manual download from the link always works.
      $('#update-banner-apply').style.display = data.zip_url ? '' : 'none';
      $('#update-banner').style.display = '';
    }
  } catch (e) { /* silent -- an update check failing is never worth surfacing */ }
}
$('#update-banner-dismiss').addEventListener('click', () => {
  updateDismissed = true;
  $('#update-banner').style.display = 'none';
});
$('#update-banner-apply').addEventListener('click', async () => {
  const btn = $('#update-banner-apply');
  btn.disabled = true;
  const original = btn.textContent;
  btn.textContent = 'Downloading...';
  $('#update-banner-text').textContent = 'Downloading the update -- this window will restart automatically.';
  try {
    const result = await post('/api/update/apply', {});
    if (!result.success) {
      btn.disabled = false;
      btn.textContent = original;
      $('#update-banner-text').textContent = `Update failed: ${result.error}`;
    }
    else if (result.log_path) {
      // The swap runs in a helper AFTER this process exits, so nothing
      // here can report on it. Name the log up front: if the window
      // closes and nothing comes back, that file says why (it used to
      // fail completely silently).
      $('#update-banner-text').textContent =
        `Restarting... if the app doesn't reopen, see ${result.log_path}`;
    }
    // On success the app closes and relaunches on its own shortly after --
    // nothing further to do here; the page just goes away.
  } catch (e) {
    btn.disabled = false;
    btn.textContent = original;
    $('#update-banner-text').textContent = 'Update failed: could not reach the app.';
  }
});
checkForUpdate();
setTimeout(checkForUpdate, 5000);

// --------------------------------------------------------- encounters tab
// Full-schema visual editor for boss_definitions.py's Condition/BossPhase/
// BossCounter/BossTimerDef dataclasses. `encDraft` mirrors the exact JSON
// shape the backend reads/writes -- no separate frontend model -- so
// saving is just `post('/api/encounters', encDraft)`. Editing is done via
// `data-path` attributes (a dot-joined path into encDraft, e.g.
// "timers.2.trigger.conditions.0.percent") read by one delegated
// input/change/click listener on #modal-body, which the History/Rotation
// modals also use -- safe to share since those never emit data-path/
// data-action attributes (grepped for collisions before adding this).
const COND_TYPES = [
  'combat_start', 'combat_end', 'hp_below', 'ability_cast', 'effect_applied',
  'effect_removed', 'npc_appears', 'entity_death', 'timer_expires', 'timer_started',
  'timer_time_remaining', 'phase_ended', 'phase_entered', 'phase_active',
  'any_phase_change', 'counter_compare', 'counter_reaches', 'counter_changes',
  'any_of', 'all_of', 'not',
];
const COND_FIELDS = {
  combat_start: [], combat_end: [], any_phase_change: [],
  hp_below: ['percent', 'selector'],
  ability_cast: ['keyword', 'selector'],
  effect_applied: ['keyword', 'selector'],
  effect_removed: ['keyword', 'selector'],
  npc_appears: ['selector'],
  entity_death: ['selector'],
  timer_expires: ['timer_id'],
  timer_started: ['timer_id'],
  timer_time_remaining: ['timer_id', 'operator', 'value'],
  phase_ended: ['phase_id'],
  phase_entered: ['phase_id'],
  phase_active: ['phase_ids'],
  counter_compare: ['counter_id', 'operator', 'value'],
  counter_reaches: ['counter_id', 'value'],
  counter_changes: ['counter_id'],
  any_of: ['conditions'],
  all_of: ['conditions'],
  not: ['condition'],
};

let encDraft = null;
let encSourceId = null; // id being edited/customized; null while creating new

function getAtPath(path) {
  return path.split('.').reduce((o, k) => (o == null ? o : o[k]), encDraft);
}
function setAtPath(path, value) {
  const parts = path.split('.');
  let obj = encDraft;
  for (let i = 0; i < parts.length - 1; i++) obj = obj[parts[i]];
  obj[parts[parts.length - 1]] = value;
}
function removeAtPath(path) {
  const parts = path.split('.');
  const idx = Number(parts.pop());
  const arr = parts.length ? getAtPath(parts.join('.')) : encDraft;
  if (Array.isArray(arr)) arr.splice(idx, 1);
}

function encFieldValue(el) {
  let value = el.type === 'checkbox' ? el.checked : el.value;
  if (el.dataset.num) value = value === '' ? null : parseFloat(value);
  if (el.dataset.list) value = String(value).split(',').map(s => s.trim()).filter(Boolean);
  return value;
}

function renderCondField(path, cond, field) {
  const v = k => cond[k];
  if (field === 'percent') return `<label class="fld"><span>HP % below</span>
    <input type="number" step="0.1" value="${v('percent') ?? ''}" data-path="${path}.percent" data-num="1"></label>`;
  if (field === 'keyword') return `<label class="fld"><span>Keyword (substring match)</span>
    <input value="${esc(v('keyword') ?? '')}" data-path="${path}.keyword"></label>`;
  if (field === 'selector') return `<label class="fld"><span>Selector (names, comma-sep; blank = boss's own names. For npc_appears / entity_death a number is an NPC id)</span>
    <input value="${esc((v('selector') || []).join(', '))}" data-path="${path}.selector" data-list="1"></label>`;
  if (field === 'timer_id') return `<label class="fld"><span>Timer ID</span>
    <input value="${esc(v('timer_id') ?? '')}" data-path="${path}.timer_id"></label>`;
  if (field === 'phase_id') return `<label class="fld"><span>Phase ID</span>
    <input value="${esc(v('phase_id') ?? '')}" data-path="${path}.phase_id"></label>`;
  if (field === 'phase_ids') return `<label class="fld"><span>Phase IDs (comma-sep)</span>
    <input value="${esc((v('phase_ids') || []).join(', '))}" data-path="${path}.phase_ids" data-list="1"></label>`;
  if (field === 'counter_id') return `<label class="fld"><span>Counter ID</span>
    <input value="${esc(v('counter_id') ?? '')}" data-path="${path}.counter_id"></label>`;
  if (field === 'operator') return `<label class="fld"><span>Operator</span>
    <select data-path="${path}.operator">${['eq', 'ne', 'gte', 'lte', 'gt', 'lt']
      .map(op => `<option value="${op}" ${v('operator') === op ? 'selected' : ''}>${op}</option>`).join('')}</select></label>`;
  if (field === 'value') return `<label class="fld"><span>Value</span>
    <input type="number" step="0.1" value="${v('value') ?? ''}" data-path="${path}.value" data-num="1"></label>`;
  if (field === 'conditions') return `<div class="cond-children">
    ${(v('conditions') || []).map((c, i) => renderCondition(`${path}.conditions.${i}`, c)).join('')}
    <button type="button" class="cond-add-btn" data-action="add-child" data-path="${path}.conditions">+ condition</button></div>`;
  if (field === 'condition') return `<div class="cond-children">${renderCondition(`${path}.condition`, v('condition'))}</div>`;
  return '';
}

function renderCondition(path, cond, label) {
  if (!cond) {
    return `<div class="cond-empty">
      ${label ? `<span class="cond-label">${label}</span>` : ''}
      <button type="button" class="cond-add-btn" data-action="set-cond" data-path="${path}">+ condition</button>
    </div>`;
  }
  const type = cond.type || 'combat_start';
  const fields = COND_FIELDS[type] || [];
  return `<div class="cond-node">
    ${label ? `<span class="cond-label">${label}</span>` : ''}
    <div class="cond-head">
      <select class="cond-type" data-action="set-type" data-path="${path}">
        ${COND_TYPES.map(t => `<option value="${t}" ${t === type ? 'selected' : ''}>${t}</option>`).join('')}
      </select>
      <label class="cond-target"><input type="checkbox" data-action="set-target" data-path="${path}.target"
        ${cond.target === 'local_player' ? 'checked' : ''}> local player only</label>
      <button type="button" class="cond-remove" data-action="remove-cond" data-path="${path}">remove</button>
    </div>
    <div class="cond-fields">${fields.map(f => renderCondField(path, cond, f)).join('')}</div>
  </div>`;
}

function renderPhases() {
  const phases = encDraft.phases || [];
  return phases.map((p, i) => `
    <div class="enc-row">
      <div class="enc-row-head">
        <input placeholder="phase id" value="${esc(p.id ?? '')}" data-path="phases.${i}.id" style="width:130px">
        <input placeholder="Display name" value="${esc(p.name ?? '')}" data-path="phases.${i}.name" style="width:170px">
        <button type="button" class="cond-remove" data-action="remove-phase" data-path="phases.${i}">remove phase</button>
      </div>
      <div class="cond-slot">${renderCondition(`phases.${i}.start_trigger`, p.start_trigger,
        'Start trigger (blank = this is the initial phase)')}</div>
      <div class="cond-slot">
        <span class="cond-label">Extra AND-conditions</span>
        <div class="cond-children">
          ${(p.conditions || []).map((c, j) => renderCondition(`phases.${i}.conditions.${j}`, c)).join('')}
          <button type="button" class="cond-add-btn" data-action="add-child" data-path="phases.${i}.conditions">+ condition</button>
        </div>
      </div>
      <div class="cond-slot">${renderCondition(`phases.${i}.end_trigger`, p.end_trigger, 'End trigger (optional)')}</div>
    </div>`).join('') + `<button type="button" class="cond-add-btn" data-action="add-phase">+ Add Phase</button>`;
}

function renderCounters() {
  const counters = encDraft.counters || [];
  return counters.map((c, i) => `
    <div class="enc-row">
      <div class="enc-row-head">
        <input placeholder="counter id" value="${esc(c.id ?? '')}" data-path="counters.${i}.id" style="width:130px">
        <input placeholder="Display name" value="${esc(c.name ?? '')}" data-path="counters.${i}.name" style="width:170px">
        <label class="fld row"><span>Initial</span>
          <input type="number" step="1" value="${c.initial_value ?? 0}" data-path="counters.${i}.initial_value" data-num="1" style="width:60px"></label>
        <button type="button" class="cond-remove" data-action="remove-counter" data-path="counters.${i}">remove counter</button>
      </div>
      <div class="cond-slot">${renderCondition(`counters.${i}.increment_on`, c.increment_on, 'Increment on')}</div>
      <div class="cond-slot">${renderCondition(`counters.${i}.decrement_on`, c.decrement_on, 'Decrement on (optional)')}</div>
      <div class="cond-slot">${renderCondition(`counters.${i}.reset_on`, c.reset_on, 'Reset on (optional)')}</div>
    </div>`).join('') + `<button type="button" class="cond-add-btn" data-action="add-counter">+ Add Counter</button>`;
}

function renderTimers() {
  const timers = encDraft.timers || [];
  return timers.map((t, i) => `
    <div class="enc-row">
      <div class="enc-row-head">
        <input placeholder="timer id" value="${esc(t.id ?? '')}" data-path="timers.${i}.id" style="width:130px">
        <input placeholder="Label" value="${esc(t.label ?? '')}" data-path="timers.${i}.label" style="width:170px">
        <label class="fld row"><span>Seconds</span>
          <input type="number" step="0.1" value="${t.duration_seconds ?? 10}" data-path="timers.${i}.duration_seconds" data-num="1" style="width:65px"></label>
        <label class="fld row"><span>Warn before</span>
          <input type="number" step="0.1" value="${t.warn_seconds_before ?? 0}" data-path="timers.${i}.warn_seconds_before" data-num="1" style="width:65px"></label>
        <label class="fld row"><input type="checkbox" data-path="timers.${i}.voice_alert" ${t.voice_alert !== false ? 'checked' : ''}><span>Voice</span></label>
        <label class="fld row"><input type="checkbox" data-path="timers.${i}.is_alert" ${t.is_alert ? 'checked' : ''}><span>Alert style (no bar)</span></label>
        <button type="button" class="cond-remove" data-action="remove-timer" data-path="timers.${i}">remove timer</button>
      </div>
      <div class="enc-row-sub">
        <label class="fld"><span>Active in phases (comma-sep ids; blank = all)</span>
          <input value="${esc((t.phases || []).join(', '))}" data-path="timers.${i}.phases" data-list="1"></label>
        <label class="fld row"><span>Repeat every (s, optional)</span>
          <input type="number" step="0.1" value="${t.repeat_interval_seconds ?? ''}" data-path="timers.${i}.repeat_interval_seconds" data-num="1" style="width:65px"></label>
        <label class="fld row"><span>Repeat count (0 = while active)</span>
          <input type="number" step="1" value="${t.repeat_count ?? 0}" data-path="timers.${i}.repeat_count" data-num="1" style="width:60px"></label>
      </div>
      <div class="cond-slot">${renderCondition(`timers.${i}.trigger`, t.trigger, 'Trigger')}</div>
      <div class="cond-slot">
        <span class="cond-label">Extra AND-conditions</span>
        <div class="cond-children">
          ${(t.conditions || []).map((c, j) => renderCondition(`timers.${i}.conditions.${j}`, c)).join('')}
          <button type="button" class="cond-add-btn" data-action="add-child" data-path="timers.${i}.conditions">+ condition</button>
        </div>
      </div>
      <div class="cond-slot">${renderCondition(`timers.${i}.cancel_trigger`, t.cancel_trigger, 'Cancel trigger (optional)')}</div>
    </div>`).join('') + `<button type="button" class="cond-add-btn" data-action="add-timer">+ Add Timer</button>`;
}

function renderEncEditor() {
  const d = encDraft;
  $('#modal-body').innerHTML = `
    <div class="enc-editor">
      <h2>${encSourceId ? `Edit "${esc(d.name || d.id)}"` : 'New Encounter'}</h2>
      <p class="sub" id="enc-error"></p>
      <div class="stack">
        <label class="fld"><span>ID (used as the filename; lowercase, no spaces)</span>
          <input value="${esc(d.id ?? '')}" data-path="id"></label>
        <label class="fld"><span>Display Name</span><input value="${esc(d.name ?? '')}" data-path="name"></label>
        <label class="fld"><span>Boss names (comma-sep, as they appear in the log)</span>
          <input value="${esc((d.boss_names || []).join(', '))}" data-path="boss_names" data-list="1"></label>
        <label class="fld"><span>Boss NPC ids (comma-sep, optional -- preferred over names when known)</span>
          <input value="${esc((d.boss_npc_ids || []).join(', '))}" data-path="boss_npc_ids" data-list="1"></label>
      </div>
      <div class="cond-slot">${renderCondition('encounter_trigger', d.encounter_trigger,
        'Encounter trigger (optional -- alternate recognition path)')}</div>

      <h3>Phases</h3>
      <div id="enc-phases">${renderPhases()}</div>
      <h3>Counters</h3>
      <div id="enc-counters">${renderCounters()}</div>
      <h3>Timers</h3>
      <div id="enc-timers">${renderTimers()}</div>

      <div class="filters" style="margin-top:16px">
        <button id="enc-save">${encSourceId ? 'Save' : 'Create'}</button>
        <button id="enc-cancel" type="button">Cancel</button>
      </div>
    </div>`;
  $('#enc-save').addEventListener('click', saveEncounter);
  $('#enc-cancel').addEventListener('click', closeModal);
}

async function saveEncounter() {
  const result = await post('/api/encounters', encDraft);
  if (result.error) { $('#enc-error').textContent = result.error; return; }
  closeModal();
  loadEncounters();
}

function blankEncounter() {
  return { id: '', name: '', boss_names: [], boss_npc_ids: [], phases: [{ id: 'main', name: 'Main' }], counters: [], timers: [] };
}

async function loadEncounters() {
  const rows = await api('/api/encounters');
  const tbody = $('#encounters-table tbody');
  const empty = $('#encounters-empty');
  if (!Array.isArray(rows) || !rows.length) { tbody.innerHTML = ''; empty.style.display = ''; return; }
  empty.style.display = 'none';
  tbody.innerHTML = rows.map(r => `
    <tr>
      <td>${esc(r.name)}</td><td>${esc(r.id)}</td>
      <td>${r.phase_count}</td><td>${r.timer_count}</td>
      <td>${r.source === 'user' ? 'Custom' : 'Bundled'}
        ${r.bundled_changed ? `<div class="sub" style="color:var(--warning)" title="The bundled version of this fight has been updated since you customised it, so your copy is missing those fixes. Reset to the bundled version to get them -- your per-timer preferences are kept.">Bundled timers updated</div>` : ''}</td>
      <td><label class="fld row" title="Uncheck to silence every callout for this fight">
        <input type="checkbox" ${r.muted ? '' : 'checked'}
               onchange="setEncounterSound('${esc(r.id)}', this.checked)"></label></td>
      <td>
        <button class="btn-link" onclick="editTimerPrefs('${esc(r.id)}')" title="Switch individual timers off, or change their voice and warning, without copying the whole fight">Timers${r.pref_count ? ` (${r.pref_count})` : ''}</button>
        <button class="btn-link" onclick="editEncounter('${esc(r.id)}')">${r.source === 'user' ? 'Edit' : 'Customize'}</button>
        ${r.source === 'user' ? `<button class="rule-del" onclick="deleteEncounter('${esc(r.id)}')">${r.bundled_changed ? 'reset to bundled' : 'delete'}</button>` : ''}
      </td>
    </tr>`).join('');
}

async function editEncounter(id) {
  const data = await api(`/api/encounters/${encodeURIComponent(id)}`);
  if (data.error) return;
  encDraft = data;
  encSourceId = id;
  renderEncEditor();
  $('#modal').classList.add('open');
}
window.editEncounter = editEncounter;

async function deleteEncounter(id) {
  if (!confirm(`Delete your custom "${id}"? If it customized a bundled fight, the bundled version comes back. Your per-timer preferences (the "Timers" button) are kept.`)) return;
  await post('/api/encounters/delete', { id });
  loadEncounters();
}
window.deleteEncounter = deleteEncounter;

// Per-timer preferences: layered over the fight instead of copying it, so they
// survive bundled updates. Only changed fields are stored.
let prefDraft = null;
async function editTimerPrefs(id) {
  const data = await api(`/api/encounters/${encodeURIComponent(id)}/prefs`);
  if (data.error) return;
  prefDraft = { id, name: data.name, timers: data.timers };
  renderTimerPrefs();
  $('#modal').classList.add('open');
}
window.editTimerPrefs = editTimerPrefs;

function renderTimerPrefs() {
  const rows = prefDraft.timers.map((t, i) => {
    const p = t.pref || {};
    const on = p.enabled !== false;
    const voice = p.voice_alert !== undefined ? p.voice_alert : t.voice_alert !== false;
    const warn = p.warn_seconds_before !== undefined ? p.warn_seconds_before : (t.warn_seconds_before || 0);
    return `<tr>
      <td><label class="fld row"><input type="checkbox" data-pref="${i}.enabled" ${on ? 'checked' : ''}></label></td>
      <td style="text-align:left">${esc(t.label)}${t.key && t.key !== t.label ? ` <span class="sub">${esc(t.key)}</span>` : ''}</td>
      <td class="dim">${t.duration_seconds ?? ''}s</td>
      <td><label class="fld row"><input type="checkbox" data-pref="${i}.voice_alert" ${voice ? 'checked' : ''}></label></td>
      <td><input type="number" min="0" step="0.5" style="width:60px" value="${warn}" data-pref="${i}.warn_seconds_before"></td>
    </tr>`;
  }).join('');
  $('#modal-body').innerHTML = `
    <h2>Timers for "${esc(prefDraft.name)}"</h2>
    <p class="sub">Your choices here are kept apart from the fight itself, so they still apply when the
      bundled timers are updated. A timer you switch off still runs quietly in the background, so
      anything chained to it keeps working -- you just don't see or hear it.</p>
    <div class="tw"><table><thead><tr><th>Show</th><th style="text-align:left">Timer</th><th>Length</th><th>Voice</th><th>Warn at (s)</th></tr></thead>
      <tbody>${rows || '<tr><td colspan="5" class="dim">This fight has no timers.</td></tr>'}</tbody></table></div>
    <div class="filters"><button id="pref-save">Save</button></div>`;
  $('#modal-body').querySelectorAll('[data-pref]').forEach(el => el.addEventListener('change', () => {
    const [i, field] = el.dataset.pref.split('.');
    const t = prefDraft.timers[+i];
    t.pref = t.pref || {};
    if (el.type === 'checkbox') t.pref[field] = el.checked;
    else t.pref[field] = Math.max(0, parseFloat(el.value) || 0);
  }));
  $('#pref-save').addEventListener('click', saveTimerPrefs);
}

async function saveTimerPrefs() {
  // Send only what differs from the fight's own values, so a pref never
  // freezes a value that a later bundled update would have improved.
  const out = {};
  for (const t of prefDraft.timers) {
    const p = t.pref || {}, keep = {};
    if (p.enabled === false) keep.enabled = false;
    if (p.voice_alert !== undefined && p.voice_alert !== (t.voice_alert !== false)) keep.voice_alert = p.voice_alert;
    if (p.warn_seconds_before !== undefined && p.warn_seconds_before !== (t.warn_seconds_before || 0)) keep.warn_seconds_before = p.warn_seconds_before;
    if (Object.keys(keep).length) out[t.key] = keep;
  }
  await post(`/api/encounters/${encodeURIComponent(prefDraft.id)}/prefs`, { timers: out });
  $('#modal').classList.remove('open');
  loadEncounters();
}

$('#enc-new').addEventListener('click', () => {
  encDraft = blankEncounter();
  encSourceId = null;
  renderEncEditor();
  $('#modal').classList.add('open');
});

$('#modal-body').addEventListener('input', e => {
  const el = e.target;
  if (!encDraft || el.dataset.action) return;
  const path = el.dataset.path;
  if (!path) return;
  setAtPath(path, encFieldValue(el));
});
$('#modal-body').addEventListener('change', e => {
  const el = e.target;
  if (!encDraft) return;
  if (el.dataset.action === 'set-type') { setAtPath(el.dataset.path + '.type', el.value); renderEncEditor(); return; }
  if (el.dataset.action === 'set-target') { setAtPath(el.dataset.path, el.checked ? 'local_player' : null); return; }
  if (el.dataset.action) return;
  const path = el.dataset.path;
  if (path) setAtPath(path, encFieldValue(el));
});
$('#modal-body').addEventListener('click', e => {
  const btn = e.target.closest('[data-action]');
  if (!btn || !encDraft) return;
  const action = btn.dataset.action;
  const path = btn.dataset.path;
  if (action === 'remove-cond') setAtPath(path, null);
  else if (action === 'set-cond') setAtPath(path, { type: 'combat_start' });
  else if (action === 'add-child') { const arr = getAtPath(path) || []; arr.push({ type: 'combat_start' }); setAtPath(path, arr); }
  else if (action === 'add-phase') { if (!encDraft.phases) encDraft.phases = []; encDraft.phases.push({ id: '', name: '' }); }
  else if (action === 'remove-phase') removeAtPath(path);
  else if (action === 'add-counter') { if (!encDraft.counters) encDraft.counters = []; encDraft.counters.push({ id: '', name: '', initial_value: 0 }); }
  else if (action === 'remove-counter') removeAtPath(path);
  else if (action === 'add-timer') { if (!encDraft.timers) encDraft.timers = []; encDraft.timers.push({ id: '', label: '', duration_seconds: 10 }); }
  else if (action === 'remove-timer') removeAtPath(path);
  else return;
  renderEncEditor();
});

// ------------------------------------------------------------- tab poll
setInterval(refreshActiveTab, TAB_POLL_MS);

pollLive();

/* ============================================================ deep dive
   The corpus-wide view: every pull ever logged, not just this session.

   Deliberately reuses timelineChart() and renderDeathsInto() rather than
   porting a second copy -- those already render exactly this data for the
   History tab, and the only thing that differs is how a pull is addressed
   (file + line range from the index, vs a History row number). */

let ddBossId = null;
let ddPollTimer = null;

let ddRenderedAt = null;     // built_at of the index the boss table was last drawn from
// Deep Dive used to sit empty on a first visit until "Rebuild index" was
// pressed, which read as broken. With no index yet, the first visit starts
// the build itself -- once per session, so an index that fails to build
// isn't retried in a loop.
let ddAutoBuildTried = false;
let ddFirstBuild = false;

async function loadDeepDive() {
  await ddRefreshStatus();
}

async function ddRefreshStatus() {
  let st;
  try { st = await api('/api/corpus/status'); }
  catch { $('#dd-status').textContent = 'Could not read the index.'; return; }

  const bar = $('#dd-progress');
  if (st.building) {
    const p = st.progress || {};
    const pct = p.total ? Math.round(100 * p.done / p.total) : 0;
    bar.style.display = '';
    $('#dd-bar-fill').style.width = `${pct}%`;
    $('#dd-progress-text').textContent =
      `Scanning ${p.done || 0} of ${p.total || 0} logs… ${p.file || ''}`;
    $('#dd-rebuild').disabled = true;
    if (!$('#dd-bosses tbody').children.length) $('#dd-bosses-empty').style.display = 'none';
    $('#dd-status').textContent = ddFirstBuild
      ? 'Building the index for the first time. This reads every log once, so it can take a few minutes; after that only new logs are read.'
      : '';
    // Only poll while a build is actually running -- see refreshActiveTab,
    // which otherwise leaves this tab entirely static.
    clearTimeout(ddPollTimer);
    ddPollTimer = setTimeout(ddRefreshStatus, 1000);
    return;
  }

  bar.style.display = 'none';
  $('#dd-rebuild').disabled = false;
  clearTimeout(ddPollTimer);

  if (st.error) { $('#dd-status').textContent = `Index error: ${st.error}`; }
  else if (!st.built && !ddAutoBuildTried) {
    ddAutoBuildTried = true;
    try {
      await api('/api/corpus/rebuild', { method: 'POST', body: JSON.stringify({ force: false }) });
      ddFirstBuild = true;
      ddPollTimer = setTimeout(ddRefreshStatus, 300);
      return;
    } catch { /* fall through to the manual button */ }
    $('#dd-status').textContent = 'No index yet.';
    $('#dd-bosses-empty').style.display = '';
  }
  else if (!st.built) {
    $('#dd-status').textContent = 'No index yet.';
    $('#dd-bosses-empty').style.display = '';
  } else {
    const when = st.built_at ? new Date(st.built_at * 1000).toLocaleString() : 'unknown';
    $('#dd-status').textContent =
      `${fmt(st.encounters)} pulls across ${fmt(st.sessions)} sessions · built ${when}`;
    // refreshActiveTab() calls this every TAB_POLL_MS. Re-rendering the boss
    // table re-selects the open boss, which hides the pull detail the user is
    // reading -- so it vanished within two seconds of opening. Only re-render
    // when the index itself changed (a rebuild finished) or nothing is drawn yet.
    if (st.built_at === ddRenderedAt && $('#dd-bosses tbody').children.length) return;
    await ddLoadBosses();
    ddRenderedAt = st.built_at;
  }
}

async function ddLoadBosses() {
  const res = await api('/api/corpus/bosses');
  const tbody = $('#dd-bosses tbody');
  const rows = res.bosses || [];
  $('#dd-bosses-empty').style.display = rows.length ? 'none' : '';
  tbody.innerHTML = rows.map(b => `
    <tr data-boss="${esc(b.boss_id)}">
      <td>${esc(b.boss || b.boss_id)}</td>
      <td>${b.pulls}</td>
      <td>${b.kills}</td>
      <td>${b.wipes ?? 0}</td>
      <td>${b.resets ?? 0}</td>
      <td>${b.kill_pct}%</td>
      <td>${dur(b.fastest_kill)}</td>
      <td>${dur(b.median)}</td>
      <td>${dur(b.longest)}</td>
      <td>${dur(b.total_seconds)}</td>
      <td>${esc(b.last_seen || '—')}</td>
    </tr>`).join('');
  $$('#dd-bosses tbody tr').forEach(tr => {
    tr.addEventListener('click', () => ddSelectBoss(tr.dataset.boss, tr));
  });
  if (ddBossId) {
    const again = tbody.querySelector(`tr[data-boss="${CSS.escape(ddBossId)}"]`);
    if (again) ddSelectBoss(ddBossId, again);
  }
}

// What keeps happening on one boss, across every logged wipe (analysis/patterns.py).
// Counts only, each against its denominator; the server decides what is worth listing.
const pct = x => `${Math.round(x * 100)}%`;
const EVIDENCE_LABELS = { seen_cast: 'seen casting it', class_common: 'typical of the class' };

function patternsTable(head, rows) {
  return `<div class="tw"><table><thead><tr>${head.map(h => `<th>${h}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(r => `<tr>${r.map((c, i) => `<td${i === 0 ? ' class="name"' : ''}>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}

function renderPatternsInto(box, res, reload) {
  const panel = $('#dd-patterns-panel');
  if (!res.built) { panel.style.display = 'none'; return; }
  panel.style.display = '';
  const title = `Recurring on ${esc(res.boss || 'this boss')}`;
  $('#dd-patterns-title').innerHTML = title;
  if (!res.ready) {
    box.innerHTML = '<div class="rv-hint">Press Rebuild index to work out what keeps happening. The first time takes a few minutes.</div>';
    return;
  }
  const p = res.patterns;
  if (!p) {
    box.innerHTML = `<div class="rv-hint">Not enough wipes to say anything yet: ${res.wipes} with deaths logged, and patterns need at least ${res.min_wipes}.</div>`;
    return;
  }
  const anon = localStorage.getItem(REVIEW_ANON_KEY) === '1';
  // Collapsed by default (it is long, and the pull list is what this view is for), so the
  // heading carries the single most useful line.
  const top = p.causes.reduce((best, c) => (!best || c.first_deaths > best.first_deaths) ? c : best, null);
  if (top && top.first_deaths > 0) $('#dd-patterns-title').innerHTML = `${title}<span class="dim">${esc(top.ability)} is the first death in ${
    top.first_deaths} of ${top.of_wipes} wipes (${pct(top.share_of_first_deaths)})</span>`;
  let html = `<div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap">
      <span class="sub">${p.wipes} wipes and ${p.kills} kills logged.</span>
      <label class="rv-anon" style="margin-left:auto"><input type="checkbox" ${anon ? 'checked' : ''}> hide names</label></div>`;
  if (p.causes.length) html += `<h3 class="rv-sec">What keeps killing the raid</h3>` + patternsTable(
    ['Ability', 'Decisive deaths', 'Wipes affected', 'First death in', 'Usually'],
    p.causes.map(c => [esc(c.ability), c.decisive_deaths, `${c.pulls_affected} / ${c.of_wipes}`,
      `${c.first_deaths} (${pct(c.share_of_first_deaths)})`, `~${Math.round(c.median_secs_into_pull)} s in`]));
  if (p.hot_windows.length) html += `<h3 class="rv-sec">Moments where first deaths pile up</h3><ul class="rv-list">${
    p.hot_windows.map(h => `<li>${h.from_secs} to ${h.to_secs} s: ${h.first_deaths} first deaths (${pct(h.share_of_first_deaths)}), mostly ${esc(h.top_cause)} (${h.top_cause_deaths}).</li>`).join('')}</ul>`;
  if (p.players.length) html += `<h3 class="rv-sec">Dying decisively more than the raid</h3>
    <div class="rv-hint">A typical raider dies decisively in ${pct(p.raid_rate)} of the wipes they attend.</div>` + patternsTable(
    ['Player', 'Wipes', 'Rate', 'Died first', 'Most often to'],
    p.players.map(x => [esc(x.player), `${x.wipes_died_decisively} / ${x.wipes_attended}`, pct(x.rate), x.first_deaths,
      x.top_cause ? `${esc(x.top_cause)} (${x.top_cause_deaths})` : '&mdash;']));
  if (p.unused_tools.length) html += `<h3 class="rv-sec">Owned, available and unused</h3>
    <div class="rv-hint">Per the log, at the last realistic moment before a decisive death. Not a judgement that it should have been used.</div>` + patternsTable(
    ['Player', 'Defensive', 'Decisive deaths', 'Evidence'],
    p.unused_tools.map(u => [esc(u.player), esc(u.tool), `${u.decisive_deaths_unused} / ${u.of_decisive_deaths}`,
      Object.entries(u.evidence).map(([k, n]) => `${esc(EVIDENCE_LABELS[k] || k)} ${n}`).join(', ')]));
  if (!p.causes.length && !p.players.length && !p.unused_tools.length && !p.hot_windows.length)
    html += '<div class="rv-hint">Nothing recurs often enough to list yet.</div>';
  html += `<div class="rv-foot" style="margin-top:10px">${esc(p.note)}</div>`;
  box.innerHTML = html;
  $('input[type=checkbox]', box).addEventListener('change', e => {
    localStorage.setItem(REVIEW_ANON_KEY, e.target.checked ? '1' : '0');
    reload();
  });
}

async function loadPatterns(bossId) {
  const box = $('#dd-patterns-box');
  const anon = localStorage.getItem(REVIEW_ANON_KEY) === '1';
  try {
    const res = await api(`/api/corpus/patterns?boss_id=${encodeURIComponent(bossId)}${anon ? '&anonymize=1' : ''}`);
    if (bossId !== ddBossId) return;                 // a different boss was picked while this loaded
    if (res.error) { $('#dd-patterns-panel').style.display = 'none'; return; }
    renderPatternsInto(box, res, () => loadPatterns(bossId));
  } catch { $('#dd-patterns-panel').style.display = 'none'; }
}

async function ddSelectBoss(bossId, tr) {
  ddBossId = bossId;
  $$('#dd-bosses tbody tr').forEach(r => r.classList.toggle('selected', r === tr));
  $('#dd-detail-panel').style.display = 'none';
  loadPatterns(bossId);

  const res = await api(`/api/corpus/pulls?boss_id=${encodeURIComponent(bossId)}`);
  const pulls = res.pulls || [];
  $('#dd-pulls-title').textContent =
    `${tr ? tr.firstElementChild.textContent : bossId} — ${pulls.length} attempts`;
  $('#dd-pulls-panel').style.display = '';
  $('#dd-pulls tbody').innerHTML = pulls.map((p, i) => {
    const raidDps = p.duration
      ? (p.players || []).reduce((a, x) => a + (x.damage || 0), 0) / p.duration
      : 0;
    const oc = p.outcome || 'unknown';
    return `<tr data-i="${i}">
      <td>${esc(p.date || '—')}</td>
      <td>${esc((p.time || '').slice(0, 5) || '—')}</td>
      <td><span class="dd-outcome ${esc(oc)}">${esc(oc)}</span></td>
      <td>${dur(p.duration)}</td>
      <td>${p.deaths ?? '—'}</td>
      <td>${compact(raidDps)}</td>
    </tr>`;
  }).join('');
  $$('#dd-pulls tbody tr').forEach(row => {
    row.addEventListener('click', () => {
      $$('#dd-pulls tbody tr').forEach(r => r.classList.toggle('selected', r === row));
      ddShowPull(pulls[Number(row.dataset.i)]);
    });
  });
}

async function ddShowPull(pull) {
  const panel = $('#dd-detail-panel');
  panel.style.display = '';
  $('#dd-detail-title').textContent =
    `${pull.boss || 'Pull'} — ${pull.date || ''} ${(pull.time || '').slice(0, 5)}`;

  const q = `file=${encodeURIComponent(pull.file)}&start=${pull.start_line}&end=${pull.end_line}`;
  const players = (pull.players || []).slice().sort((a, b) => b.damage - a.damage);
  const totalDmg = players.reduce((a, p) => a + (p.damage || 0), 0);
  const totalHeal = players.reduce((a, p) => a + (p.healing || 0), 0);
  const d = Math.max(pull.duration || 0, 0.001);

  $('#dd-detail-summary').innerHTML = `
    <div class="tiles">
      <div class="tile"><div class="label">Outcome</div>
        <div class="value" style="font-size:16px"><span class="dd-outcome ${esc(pull.outcome || 'unknown')}">${esc(pull.outcome || 'unknown')}</span></div></div>
      <div class="tile"><div class="label">Duration</div><div class="value">${dur(pull.duration)}</div></div>
      <div class="tile"><div class="label">Raid DPS</div><div class="value">${compact(totalDmg / d)}</div></div>
      <div class="tile"><div class="label">Raid HPS</div><div class="value">${compact(totalHeal / d)}</div></div>
      <div class="tile"><div class="label">Deaths</div><div class="value">${pull.deaths ?? '—'}</div></div>
    </div>
    <div class="tw" style="margin-top:12px"><table>
      <thead><tr><th>Player</th><th>DPS</th><th>HPS</th><th>Taken</th><th>Deaths</th></tr></thead>
      <tbody>${players.map(p => `<tr>
        <td>${esc(p.name)}</td><td>${compact((p.damage || 0) / d)}</td>
        <td>${compact((p.healing || 0) / d)}</td><td>${compact(p.taken || 0)}</td>
        <td>${p.deaths ?? 0}</td></tr>`).join('')}</tbody>
    </table></div>`;

  const tlBox = $('#dd-timeline-box');
  tlBox.innerHTML = '<div class="loading">Re-reading the log…</div>';
  $('#dd-deaths-box').innerHTML = '';
  $('#dd-effects-box').innerHTML = '';
  loadReviewInto($('#dd-review-box'), `/api/corpus/review?${q}`);
  renderBurndownInto($('#dd-burndown-box'), null, `/api/corpus/burndown?${q}`);
  renderLogInto($('#dd-log-box'), params => `/api/corpus/log?${q}&${params}`);

  try {
    const tl = await api(`/api/corpus/timeline?${q}`);
    if (tl.error || !Object.keys(tl.players || {}).length) {
      tlBox.innerHTML = '<div class="empty">No timeline data for this pull.</div>';
    } else {
      timelineChart(tlBox, $('#dd-timeline-summary'), tl, pull.duration);
    }
  } catch {
    tlBox.innerHTML = '<div class="empty">Could not re-read this pull&rsquo;s log.</div>';
  }

  try {
    const deaths = await api(`/api/corpus/deaths?${q}`);
    if (deaths.reports && deaths.reports.length) {
      renderDeathsInto($('#dd-deaths-box'), deaths, null);
    }
  } catch { /* no deaths section is the correct empty state, not an error */ }

  try {
    const fx = await api(`/api/corpus/effects?${q}`);
    if (!fx.error) renderEffectsInto($('#dd-effects-box'), fx);
  } catch { /* optional section */ }
}

$('#dd-rebuild').addEventListener('click', async () => {
  $('#dd-rebuild').disabled = true;
  try { await api('/api/corpus/rebuild', { method: 'POST', body: JSON.stringify({ force: true }) }); }
  catch { $('#dd-status').textContent = 'Could not start the rebuild.'; $('#dd-rebuild').disabled = false; return; }
  ddRefreshStatus();
});
