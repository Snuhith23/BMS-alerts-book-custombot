let pinConfigured = false;
let prefsData = {};
let reqsData = {};
let pollTimer = null;

if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add('hidden'), 3200);
}

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

async function apiFetch(url, opts = {}) {
  const r = await fetch(url, opts);
  if (r.status === 401) {
    showAuth(true);
    throw new Error('Unauthorized');
  }
  return r.json();
}

function showAuth(configured) {
  pinConfigured = configured;
  document.getElementById('appShell').classList.add('hidden');
  document.getElementById('authScreen').classList.remove('hidden');
  document.getElementById('authTitle').textContent = configured ? 'Unlock BMS Bot' : 'Create Dashboard PIN';
  document.getElementById('authSub').textContent = configured
    ? 'Enter your PIN to access controls and configs.'
    : 'First-time setup: choose a PIN (4+ digits) to protect remote access.';
  document.getElementById('authErr').textContent = '';
}

async function submitPin() {
  const pin = document.getElementById('pinInput').value.trim();
  const endpoint = pinConfigured ? '/api/login' : '/api/setup-pin';
  const r = await fetch(endpoint, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pin }),
  });
  const data = await r.json();
  if (!data.ok) {
    document.getElementById('authErr').textContent = data.error || 'Failed';
    return;
  }
  document.getElementById('pinInput').value = '';
  enterApp();
}

async function logout() {
  await fetch('/api/logout', { method: 'POST' });
  clearInterval(pollTimer);
  showAuth(true);
}

async function checkAuth() {
  const res = await fetch('/api/auth').then((r) => r.json());
  if (res.authenticated) {
    enterApp();
  } else {
    showAuth(res.pinConfigured);
  }
}

async function enterApp() {
  document.getElementById('authScreen').classList.add('hidden');
  document.getElementById('appShell').classList.remove('hidden');
  await Promise.all([loadStatus(), loadConfigs(), loadLogs()]);
  clearInterval(pollTimer);
  pollTimer = setInterval(() => {
    loadStatus();
    if (!document.getElementById('tab-logs').classList.contains('hidden')) loadLogs();
  }, 5000);
}

function switchTab(name, btn) {
  document.querySelectorAll('.tab-panel').forEach((p) => p.classList.add('hidden'));
  document.getElementById('tab-' + name).classList.remove('hidden');
  document.querySelectorAll('nav.bottom-nav button').forEach((b) => b.classList.remove('active'));
  btn.classList.add('active');
  if (name === 'logs') loadLogs();
}

async function loadStatus() {
  try {
    const st = await apiFetch('/api/status');
    const badge = document.getElementById('statusBadge');
    badge.textContent = st.running ? (st.pid ? `RUNNING (${st.pid})` : 'RUNNING') : 'STOPPED';
    badge.className = 'pill ' + (st.running ? 'pill-run' : 'pill-stop');
    document.getElementById('lastPollLbl').textContent = st.lastLogTime ? `Last log: ${st.lastLogTime.split('T')[1]}` : '';
    renderHolds(st.bookedSessions || {});
    renderShows(st.seenShows || {});
  } catch (e) {}
}

function renderHolds(booked) {
  const entries = Object.entries(booked);
  const el = document.getElementById('holdsList');
  if (!entries.length) {
    el.innerHTML = '<p class="muted">No booking attempts yet.</p>';
    return;
  }
  el.innerHTML = entries
    .slice()
    .reverse()
    .map(([k, v]) => {
      const stateCls = v.ok ? (v.expired ? 'pill-p2' : 'pill-run') : 'pill-stop';
      const stateTxt = v.ok ? (v.expired ? 'EXPIRED' : 'HELD') : esc(v.stage || 'FAILED');
      const seats = (v.seats || []).join(', ') || 'None';
      const link = v.orderUrl ? `<a href="${esc(v.orderUrl)}" target="_blank" style="color:var(--accent);font-size:.8rem;">Order Link</a>` : '';
      return `<div class="subcard">
        <div class="row-between">
          <strong>${esc(v.theatre)} • ${esc(v.date)} @ ${esc(v.time)}</strong>
          <span class="pill ${stateCls}">${stateTxt}</span>
        </div>
        <div class="muted" style="margin-top:4px;">Seats: ${esc(seats)} • ${esc(v.timestamp || '')} ${link}</div>
      </div>`;
    })
    .join('');
}

function renderShows(seen) {
  const el = document.getElementById('showsList');
  const blocks = [];
  for (const [watchId, datesMap] of Object.entries(seen)) {
    for (const [date, sessMap] of Object.entries(datesMap || {})) {
      const shows = Object.values(sessMap || {});
      if (!shows.length) continue;
      shows.sort((a, b) => (a.tier || 9) - (b.tier || 9));
      const rows = shows
        .map((s) => {
          const t = s.tier || 4;
          const avail = s.avail === '0' ? 'Sold Out' : 'Available';
          return `<div class="row-between" style="padding:4px 0;border-top:1px solid #1e293b;font-size:.8rem;">
            <span><span class="pill pill-p${t}">P${t}</span> ${esc(s.screen || s.dimension)} • <strong>${esc(s.time)}</strong></span>
            <span class="muted">${avail}</span>
          </div>`;
        })
        .join('');
      blocks.push(`<div class="subcard"><div style="margin-bottom:6px;"><strong>${esc(watchId)}</strong> • ${esc(date)}</div>${rows}</div>`);
    }
  }
  el.innerHTML = blocks.length ? blocks.join('') : '<p class="muted">No shows tracked yet.</p>';
}

async function apiAction(url, body) {
  try {
    const res = await apiFetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    toast(res.message || (res.ok ? 'Done!' : 'Failed'));
    loadStatus();
  } catch (e) {}
}

async function runDryPoll() {
  const out = document.getElementById('dryPollOut');
  out.classList.remove('hidden');
  out.textContent = 'Running live dry poll (takes ~5-10s)...';
  try {
    const res = await apiFetch('/api/watcher/dry-run', { method: 'POST', body: '{}' });
    out.textContent = res.output || res.message || 'Done.';
  } catch (e) {
    out.textContent = 'Dry poll failed.';
  }
}

async function testAlerts() {
  try {
    const res = await apiFetch('/api/notify/test', { method: 'POST', body: '{}' });
    toast(`Test Alert -> Discord: ${res.discord} | ntfy: ${res.ntfy}`);
  } catch (e) {}
}

async function loadConfigs() {
  try {
    const data = await apiFetch('/api/config');
    prefsData = data.preferences || {};
    reqsData = data.requirements || {};
    populateForms();
  } catch (e) {}
}

function populateForms() {
  const m = reqsData.movie || {};
  const b = reqsData.booking || {};
  const w = reqsData.watcher || {};
  const sm = w.seatMonitor || {};
  const ap = w.adaptivePolling || {};
  const firstWatch = (reqsData.watches || [])[0] || {};
  const dates = firstWatch.dates || Object.keys(reqsData.datePriority || {});

  document.getElementById('reqMovieName').value = m.name || '';
  document.getElementById('reqMoviePattern').value = m.namePattern || '';
  document.getElementById('reqSeatCount').value = b.seatCount || 4;
  document.getElementById('reqMaxAuto').value = b.maxAutoBookings || 5;
  document.getElementById('reqDates').value = dates.join(',');
  const p1Date = Object.keys(reqsData.datePriority || {}).find((d) => reqsData.datePriority[d] === 1) || dates[0] || '';
  document.getElementById('reqPrimaryDate').value = p1Date;
  document.getElementById('reqAutoBook').checked = b.autoBookOnMatch !== false;
  document.getElementById('reqAutoTiers').value = (b.autoBookTiers || [1, 2, 3]).join(',');
  document.getElementById('reqSeatMonN').value = sm.everyNPolls || 3;
  document.getElementById('reqPeakSec').value = ap.peakIntervalSeconds || 120;
  document.getElementById('reqOffPeakSec').value = ap.offPeakIntervalSeconds || 300;

  renderWatchesEditor();
  renderProfilesEditor();

  const c = prefsData.contact || {};
  const notif = prefsData.notifications || {};
  const disc = notif.discord || {};
  const ntfy = notif.ntfy || {};
  const br = prefsData.browser || {};
  document.getElementById('prefEmail').value = c.email || '';
  document.getElementById('prefPhone').value = c.phone || '';
  document.getElementById('prefDiscordUrl').value = disc.webhookUrl || '';
  document.getElementById('prefNtfyTopic').value = ntfy.topic || '';
  document.getElementById('prefDiscordEn').checked = !!disc.enabled;
  document.getElementById('prefNtfyEn').checked = !!ntfy.enabled;
  document.getElementById('prefUseChrome').checked = br.useChromeProfile !== false;
}

function renderWatchesEditor() {
  const cont = document.getElementById('watchesContainer');
  const watches = reqsData.watches || [];
  cont.innerHTML = watches.map((w, idx) => {
    const sp = (w.screenPriorities || [])[0] || {};
    return `<div class="subcard watch-item" data-idx="${idx}">
      <div class="row-between" style="margin-bottom:8px;">
        <strong>Theatre #${idx + 1} (${esc((w.theatre && w.theatre.code) || '')})</strong>
        <button class="btn-red btn-sm" onclick="removeWatch(${idx})">Remove</button>
      </div>
      <div class="grid">
        <div><label>BMS Theatre URL</label><input class="w-url" value="${esc(w.theatreUrl || '')}" onchange="autoParseWatchUrl(this)"></div>
        <div><label>Display Name</label><input class="w-name" value="${esc((w.theatre && w.theatre.name) || '')}"></div>
        <div><label>Theatre Code</label><input class="w-code" value="${esc((w.theatre && w.theatre.code) || '')}"></div>
        <div><label>City</label><input class="w-city" value="${esc((w.theatre && w.theatre.city) || 'HYD')}"></div>
        <div><label>Slug</label><input class="w-slug" value="${esc((w.theatre && w.theatre.slug) || '')}"></div>
        <div><label>Top Screen Rank (1-4)</label><input class="w-rank" type="number" min="1" max="4" value="${sp.rank || 1}"></div>
        <div><label>Screen Pattern Regex</label><input class="w-spat" value="${esc(w.screenPattern || sp.screenPattern || '')}"></div>
        <div><label>Linked Seat Profile ID</label><input class="w-prof" value="${esc(sp.profile || '')}"></div>
      </div>
    </div>`;
  }).join('');
}

async function autoParseWatchUrl(inputEl) {
  const url = inputEl.value.trim();
  if (!url) return;
  try {
    const res = await apiFetch('/api/parse-url?url=' + encodeURIComponent(url));
    const p = res.parsed || {};
    if (p.code) {
      const box = inputEl.closest('.watch-item');
      box.querySelector('.w-code').value = p.code;
      box.querySelector('.w-city').value = p.city;
      box.querySelector('.w-slug').value = p.slug;
      if (!box.querySelector('.w-name').value) box.querySelector('.w-name').value = p.name;
      toast(`Parsed ${p.city} / ${p.code}`);
    }
  } catch (e) {}
}

function addWatch() {
  collectWatchesFromDom();
  reqsData.watches = reqsData.watches || [];
  reqsData.watches.push({
    id: 'theatre-' + (reqsData.watches.length + 1),
    enabled: true,
    label: 'New Theatre',
    theatreUrl: '',
    theatre: { code: '', slug: '', name: '', city: 'HYD' },
    dates: [],
    screenPriorities: [{ rank: 1, tag: 'Top Screen', profile: '' }, { rank: 4, tag: 'Other Screen' }],
    onlyAvailable: false,
    alertOn: { newDate: true, newShowtime: true },
  });
  renderWatchesEditor();
}

function removeWatch(idx) {
  collectWatchesFromDom();
  reqsData.watches.splice(idx, 1);
  renderWatchesEditor();
}

function collectWatchesFromDom() {
  const dates = document.getElementById('reqDates').value.split(',').map((s) => s.trim()).filter(Boolean);
  const items = Array.from(document.querySelectorAll('.watch-item'));
  if (!items.length) return;
  reqsData.watches = items.map((box, idx) => {
    const prev = (reqsData.watches || [])[idx] || {};
    const code = box.querySelector('.w-code').value.trim().toUpperCase();
    const name = box.querySelector('.w-name').value.trim();
    const city = box.querySelector('.w-city').value.trim().toUpperCase();
    const slug = box.querySelector('.w-slug').value.trim();
    const rank = parseInt(box.querySelector('.w-rank').value || '1', 10);
    const spat = box.querySelector('.w-spat').value.trim();
    const prof = box.querySelector('.w-prof').value.trim();
    const spList = Array.isArray(prev.screenPriorities) && prev.screenPriorities.length ? [...prev.screenPriorities] : [{ rank: 1, tag: name }];
    spList[0] = { ...spList[0], rank, profile: prof || spList[0].profile || '', screenPattern: spat || spList[0].screenPattern || '' };
    return {
      ...prev,
      id: prev.id || `${code.toLowerCase()}-${idx + 1}`,
      enabled: true,
      label: `${document.getElementById('reqMovieName').value.trim()} @ ${name}`,
      theatreUrl: box.querySelector('.w-url').value.trim(),
      theatre: { code, slug, name, city },
      dates: dates.length ? dates : (prev.dates || []),
      screenPattern: spat,
      screenPriorities: spList,
    };
  });
}

function buildSeatPreviewHtml(p) {
  const prefRows = new Set((p.rows || []).map((r) => r.toUpperCase()));
  const alt = p.alternativeRange || {};
  const altRows = new Set((alt.rows || []).map((r) => r.toUpperCase()));
  const allRows = Array.from(new Set([...(alt.rows || []), ...(p.rows || [])])).slice(0, 7);
  if (!allRows.length) return '';
  const pMin = (p.seatRange || {}).min || 15;
  const pMax = (p.seatRange || {}).max || 25;
  const aMin = (alt.seatRange || {}).min || pMin;
  const aMax = (alt.seatRange || {}).max || pMax;
  const cRow = ((p.mainCenter || {}).row || '').toUpperCase();
  const cSeats = new Set((p.mainCenter || {}).seats || []);
  const startN = Math.max(1, Math.min(pMin, aMin));
  const endN = Math.max(pMax, aMax);

  return '<div class="seat-preview">' + allRows.map((r) => {
    let cells = '';
    for (let n = startN; n <= endN; n++) {
      let cls = 'seat-box';
      if (r === cRow && cSeats.has(n)) cls += ' seat-center';
      else if (prefRows.has(r) && n >= pMin && n <= pMax) cls += ' seat-pref';
      else if (altRows.has(r) && n >= aMin && n <= aMax) cls += ' seat-alt';
      cells += `<span class="${cls}">${n}</span>`;
    }
    return `<div class="seat-row"><span class="seat-row-lbl">${esc(r)}</span>${cells}</div>`;
  }).join('') + '<div class="muted" style="margin-top:4px;">Green = Center | Blue = Preferred Range | Amber = Alternative Range</div></div>';
}

function renderProfilesEditor() {
  const cont = document.getElementById('profilesContainer');
  const profiles = prefsData.screenProfiles || {};
  cont.innerHTML = Object.entries(profiles).map(([pid, p]) => {
    const sr = p.seatRange || {};
    const mc = p.mainCenter || {};
    const alt = p.alternativeRange || {};
    const asr = alt.seatRange || {};
    return `<div class="subcard profile-item" data-pid="${esc(pid)}">
      <div class="row-between" style="margin-bottom:8px;">
        <strong>${esc(p.label || pid)} <span class="muted">(${esc(pid)})</span></strong>
        <button class="btn-red btn-sm" onclick="removeProfile('${esc(pid)}')">Remove</button>
      </div>
      <div class="grid">
        <div><label>Label</label><input class="p-label" value="${esc(p.label || '')}"></div>
        <div><label>Theatre Code</label><input class="p-code" value="${esc(p.theatreCode || '')}"></div>
        <div><label>Preferred Rows</label><input class="p-rows" value="${esc((p.rows || []).join(','))}" oninput="refreshProfilePreview(this)"></div>
        <div><label>Zone</label><input class="p-zone" value="${esc(p.zone || 'GOLD')}"></div>
        <div><label>Pref Seat Min</label><input class="p-min" type="number" value="${sr.min || 15}" oninput="refreshProfilePreview(this)"></div>
        <div><label>Pref Seat Max</label><input class="p-max" type="number" value="${sr.max || 25}" oninput="refreshProfilePreview(this)"></div>
        <div><label>Main/Center Row</label><input class="p-crow" value="${esc(mc.row || '')}" oninput="refreshProfilePreview(this)"></div>
        <div><label>Main/Center Seats</label><input class="p-cseats" value="${esc((mc.seats || []).join(','))}" oninput="refreshProfilePreview(this)"></div>
        <div><label>Alt Rows</label><input class="p-arows" value="${esc((alt.rows || []).join(','))}" oninput="refreshProfilePreview(this)"></div>
        <div><label>Alt Range (min-max)</label><input class="p-arange" value="${asr.min || 10}-${asr.max || 30}" oninput="refreshProfilePreview(this)"></div>
      </div>
      <div class="p-preview">${buildSeatPreviewHtml(p)}</div>
    </div>`;
  }).join('');
}

function readSingleProfileFromBox(box) {
  const [amin, amax] = box.querySelector('.p-arange').value.split('-').map((x) => parseInt(x.trim(), 10));
  const pid = box.getAttribute('data-pid');
  const prev = (prefsData.screenProfiles || {})[pid] || {};
  return {
    ...prev,
    label: box.querySelector('.p-label').value.trim(),
    theatreCode: box.querySelector('.p-code').value.trim().toUpperCase(),
    zone: box.querySelector('.p-zone').value.trim().toUpperCase() || 'GOLD',
    rows: box.querySelector('.p-rows').value.split(',').map((s) => s.trim().toUpperCase()).filter(Boolean),
    seatRange: { min: parseInt(box.querySelector('.p-min').value || '1', 10), max: parseInt(box.querySelector('.p-max').value || '30', 10) },
    mainCenter: {
      row: box.querySelector('.p-crow').value.trim().toUpperCase(),
      seats: box.querySelector('.p-cseats').value.split(',').map((s) => parseInt(s.trim(), 10)).filter((n) => !isNaN(n)),
    },
    alternativeRange: {
      rows: box.querySelector('.p-arows').value.split(',').map((s) => s.trim().toUpperCase()).filter(Boolean),
      seatRange: { min: isNaN(amin) ? 10 : amin, max: isNaN(amax) ? 30 : amax },
    },
  };
}

function refreshProfilePreview(el) {
  const box = el.closest('.profile-item');
  box.querySelector('.p-preview').innerHTML = buildSeatPreviewHtml(readSingleProfileFromBox(box));
}

function collectProfilesFromDom() {
  const boxes = Array.from(document.querySelectorAll('.profile-item'));
  if (!boxes.length) return;
  const out = {};
  boxes.forEach((box) => {
    out[box.getAttribute('data-pid')] = readSingleProfileFromBox(box);
  });
  prefsData.screenProfiles = out;
}

function addProfile() {
  collectProfilesFromDom();
  const id = 'screen-' + (Object.keys(prefsData.screenProfiles || {}).length + 1);
  prefsData.screenProfiles = prefsData.screenProfiles || {};
  prefsData.screenProfiles[id] = {
    label: 'New Screen Profile',
    theatreCode: '',
    screenPattern: '.*',
    zone: 'GOLD',
    rows: ['I', 'H', 'J'],
    seatRange: { min: 15, max: 25 },
    mainCenter: { row: 'I', seats: [19, 20] },
    alternativeRange: { rows: ['I', 'H', 'J', 'G', 'K'], seatRange: { min: 10, max: 30 } },
  };
  renderProfilesEditor();
}

function removeProfile(pid) {
  collectProfilesFromDom();
  delete prefsData.screenProfiles[pid];
  renderProfilesEditor();
}

async function saveConfigs() {
  collectWatchesFromDom();
  collectProfilesFromDom();

  reqsData.movie = {
    name: document.getElementById('reqMovieName').value.trim(),
    namePattern: document.getElementById('reqMoviePattern').value.trim(),
  };
  reqsData.booking = {
    ...(reqsData.booking || {}),
    seatCount: parseInt(document.getElementById('reqSeatCount').value || '4', 10),
    maxAutoBookings: parseInt(document.getElementById('reqMaxAuto').value || '5', 10),
    autoBookOnMatch: document.getElementById('reqAutoBook').checked,
    autoBookTiers: document.getElementById('reqAutoTiers').value.split(',').map((s) => parseInt(s.trim(), 10)).filter((n) => !isNaN(n)),
  };
  reqsData.watcher = {
    ...(reqsData.watcher || {}),
    seatMonitor: { ...((reqsData.watcher || {}).seatMonitor || {}), everyNPolls: parseInt(document.getElementById('reqSeatMonN').value || '3', 10) },
    adaptivePolling: {
      ...((reqsData.watcher || {}).adaptivePolling || {}),
      enabled: true,
      peakIntervalSeconds: parseInt(document.getElementById('reqPeakSec').value || '120', 10),
      offPeakIntervalSeconds: parseInt(document.getElementById('reqOffPeakSec').value || '300', 10),
    },
  };
  const dates = document.getElementById('reqDates').value.split(',').map((s) => s.trim()).filter(Boolean);
  const p1 = document.getElementById('reqPrimaryDate').value.trim();
  const dp = {};
  dates.forEach((d) => { dp[d] = d === p1 ? 1 : 2; });
  reqsData.datePriority = dp;

  prefsData.contact = {
    email: document.getElementById('prefEmail').value.trim(),
    phone: document.getElementById('prefPhone').value.trim(),
  };
  prefsData.notifications = {
    discord: { ...((prefsData.notifications || {}).discord || {}), enabled: document.getElementById('prefDiscordEn').checked, webhookUrl: document.getElementById('prefDiscordUrl').value.trim() },
    ntfy: { ...((prefsData.notifications || {}).ntfy || {}), server: 'https://ntfy.sh', enabled: document.getElementById('prefNtfyEn').checked, topic: document.getElementById('prefNtfyTopic').value.trim() },
  };
  prefsData.browser = { ...(prefsData.browser || {}), useChromeProfile: document.getElementById('prefUseChrome').checked };

  try {
    const res = await apiFetch('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ preferences: prefsData, requirements: reqsData }),
    });
    toast(res.message || 'Saved!');
  } catch (e) {}
}

async function loadLogs() {
  try {
    const res = await apiFetch('/api/logs?limit=150');
    const filter = document.getElementById('logFilter').value;
    let lines = res.lines || [];
    if (filter === 'ALERT') lines = lines.filter((l) => /ALERT|REOPENED|UPGRADE|RELEASED|SEATS HELD|Discord|ntfy/i.test(l));
    else if (filter === 'BOOK') lines = lines.filter((l) => /\[BOOK\]|SEAT-MON|Auto-booking|order-summary/i.test(l));
    else if (filter === 'ERROR') lines = lines.filter((l) => /WARNING|ERROR|FAILED/i.test(l));
    const box = document.getElementById('logBox');
    box.textContent = lines.length ? lines.join('\n') : '(No matching log lines)';
    box.scrollTop = box.scrollHeight;
  } catch (e) {}
}

checkAuth();
