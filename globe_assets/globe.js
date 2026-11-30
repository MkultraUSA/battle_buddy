const CATS = {
  quake:    { label: 'Earthquake',    color: '#ffb347' },
  storm:    { label: 'Storm / Cyclone', color: '#b07cff' },
  flood:    { label: 'Flood',         color: '#4fa8ff' },
  fire:     { label: 'Wildfire',      color: '#ff6b4a' },
  volcano:  { label: 'Volcano',       color: '#ff3d5e' },
  hack:     { label: 'Cyber Attack',  color: '#41e8c0' },
  bank:     { label: 'Bank Outage',   color: '#f7c948' },
  wave:     { label: 'High Waves',    color: '#3dd6ff' },
  plane:    { label: 'Plane Crash',   color: '#ff4fd8' },
  ship:     { label: 'Ship Crash',    color: '#2ee6a8' },
  plantfire:{ label: 'Plant Fire',    color: '#ff8a3d' },
  chemical: { label: 'Chemical Spill', color: '#c8f04a' },
  drought:  { label: 'Drought',       color: '#d9c36a' },
};
const enabled = Object.fromEntries(Object.keys(CATS).map(k => [k, true]));
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const safeUrl = u => { const s = String(u || ''); return /^(https?:)?\/\//i.test(s) ? s.replace(/"/g, '%22') : '#'; };
let spinning = true;
const globeEl = document.getElementById('globe');

const globe = Globe({ animateIn: false })(globeEl)
  .globeImageUrl('/globe/vendor/earth-night.jpg')
  .bumpImageUrl('/globe/vendor/earth-topology.png')
  .backgroundImageUrl('/globe/vendor/night-sky.png')
  .backgroundColor('rgba(5,7,13,1)')
  .atmosphereColor('#4a7fc9')
  .atmosphereAltitude(0.18)
  .pointOfView({ lat: 22, lng: -30, altitude: 2.4 });

// Measure the content area, including after the navigation wraps on mobile.
const resizeGlobe = () => {
  globe.width(globeEl.clientWidth).height(globeEl.clientHeight);
};
new ResizeObserver(resizeGlobe).observe(globeEl);
resizeGlobe();

globe.controls().autoRotate = true;
globe.controls().autoRotateSpeed = 0.35;
globe.controls().enableDamping = true;

document.getElementById('spin').onclick = () => {
  spinning = !spinning;
  globe.controls().autoRotate = spinning;
  document.getElementById('spin').textContent = spinning ? '⟳ auto-rotate: on' : '⟳ auto-rotate: off';
};


function showFilters(events) {
  const counts = {};
  events.forEach(e => counts[e.category] = (counts[e.category] || 0) + 1);
  const box = document.getElementById('filters');
  box.innerHTML = '';
  Object.keys(CATS).forEach(k => {
    if (!counts[k]) return;
    const row = document.createElement('div');
    row.className = 'catrow';
    row.innerHTML = `<input type="checkbox" checked data-cat="${k}">
      <div class="dot" style="background:${CATS[k].color};color:${CATS[k].color}"></div>
      <span>${CATS[k].label}</span><div class="count">${counts[k]}</div>`;
    row.querySelector('input').onchange = ev => {
      enabled[k] = ev.target.checked;
      refreshPins(events);
    };
    box.appendChild(row);
  });
}

let allEvents = [];
function refreshPins(events) {
  const shown = events.filter(e => enabled[e.category]);
  globe.pointsData(shown)
    .pointLat(d => +d.lat)
    .pointLng(d => +d.lon)
    .pointAltitude(d => 0.012)
    .pointRadius(d => (String(d.severity || '').length >= 6 ? 0.42 : 0.3))
    .pointColor(d => (CATS[d.category] || {}).color || '#ffffff')
    .pointLabel(d => esc((CATS[d.category] || {}).label + ': ' + d.title));
  buildEventList(shown);
}
globe.onPointClick(d => showCallout(d));

function showCallout(d) {
  const cat = CATS[d.category] || { label: d.category, color: '#ff00ff' };
  const t = d.time ? new Date(d.time).toLocaleString() : '';
  document.getElementById('c-body').innerHTML = `
    <span class="badge" style="background:${cat.color}22;color:${cat.color};border:1px solid ${cat.color}55">${esc(cat.label)}</span>
    <h2>${esc(d.title)}</h2>
    <div class="desc">${esc(d.summary || '')}</div>
    <div class="coords">📍 ${(+d.lat).toFixed(2)}, ${(+d.lon).toFixed(2)}</div>
    <div class="meta">${t ? '🕒 ' + t + '<br>' : ''}source: ${esc(d.source)}
    ${d.url ? `<br><a href="${safeUrl(d.url)}" target="_blank" rel="noopener">read the original →</a>` : ''}</div>`;
  document.getElementById('callout').style.display = 'block';
}
function buildEventList(shown) {
  const order = Object.keys(CATS);
  const rows = document.getElementById('evrows');
  rows.innerHTML = '';
  shown.slice().sort((a, b) => {
    const ca = order.indexOf(a.category), cb = order.indexOf(b.category);
    return ca !== cb ? ca - cb : (b.severity || '').localeCompare(a.severity || '');
  }).forEach(e => {
    const c = (CATS[e.category] || {}).color || '#fff';
    const row = document.createElement('div');
    row.className = 'evrow'; row.dataset.eid = e.id;
    row.innerHTML = `<div class="dot" style="background:${c}"></div>
      <span class="evtitle">${esc(e.title)}</span>` +
      (e.url ? `<a class="srclink" href="${safeUrl(e.url)}" target="_blank" rel="noopener">↗</a>` : '');
    const sourceLink = row.querySelector('.srclink');
    if (sourceLink) sourceLink.addEventListener('click', ev => ev.stopPropagation());
    rows.appendChild(row);
  });
  const cnt = document.querySelector('#eventlist .cnt');
  if (cnt) cnt.textContent = shown.length;
}
document.addEventListener('click', ev => {
  const t = ev.target.closest('.pin, .evrow');
  if (!t) return;
  const e = allEvents.find(x => x.id === t.dataset.eid);
  if (!e) return;
  showCallout(e);
  globe.pointOfView({ lat: +e.lat, lng: +e.lon, altitude: 1.5 }, 700);
});
document.getElementById('close').onclick = () => document.getElementById('callout').style.display = 'none';

function buildTotal(hist) {
  const w = 220, h = 46, pad = 3;
  if (!hist.length) return;
  const max = Math.max(1, ...hist.map(d => d.total));
  const x = i => pad + i * (w - 2 * pad) / Math.max(1, hist.length - 1);
  const y = c => h - pad - (c / max) * (h - 2 * pad - 4);
  let line = `M ${x(0)} ${y(hist[0].total)}`;
  for (let i = 1; i < hist.length; i++) {
    const mx = (x(i - 1) + x(i)) / 2;
    line += ` Q ${x(i - 1)} ${y(hist[i - 1].total)} ${mx} ${(y(hist[i - 1].total) + y(hist[i].total)) / 2} T ${x(i)} ${y(hist[i].total)}`;
  }
  const area = line + ` L ${x(hist.length - 1)} ${h - pad} L ${x(0)} ${h - pad} Z`;
  const svg = document.getElementById('spark2svg');
  svg.innerHTML = `<path d="${area}" fill="rgba(120,232,180,0.14)"></path>
    <path d="${line}" fill="none" stroke="#41e8c0" stroke-width="1.6" stroke-linejoin="round"></path>
    <circle cx="${x(hist.length - 1)}" cy="${y(hist[hist.length - 1].total)}" r="2.4" fill="#41e8c0"></circle>`;
}

function buildSpark(events) {
  const DAYS = 14;
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const buckets = Array(DAYS).fill(0);
  events.forEach(e => {
    if (!e.time) return;
    const t = new Date(e.time);
    if (isNaN(t)) return;
    const day = Math.floor((today - new Date(t.getFullYear(), t.getMonth(), t.getDate())) / 86400000);
    if (day >= 0 && day < DAYS) buckets[DAYS - 1 - day] += 1;
  });
  const w = 220, h = 46, pad = 3;
  const max = Math.max(1, ...buckets);
  const x = i => pad + i * (w - 2 * pad) / (DAYS - 1);
  const y = c => h - pad - (c / max) * (h - 2 * pad - 4);
  let line = `M ${x(0)} ${y(buckets[0])}`;
  for (let i = 1; i < DAYS; i++) {
    const mx = (x(i - 1) + x(i)) / 2;
    line += ` Q ${x(i - 1)} ${y(buckets[i - 1])} ${mx} ${(y(buckets[i - 1]) + y(buckets[i])) / 2} T ${x(i)} ${y(buckets[i])}`;
  }
  const area = line + ` L ${x(DAYS - 1)} ${h - pad} L ${x(0)} ${h - pad} Z`;
  const svg = document.getElementById('sparksvg');
  svg.innerHTML = `<path d="${area}" fill="rgba(159,195,255,0.16)"></path>
    <path d="${line}" fill="none" stroke="#9fc3ff" stroke-width="1.6" stroke-linejoin="round"></path>
    <circle cx="${x(DAYS - 1)}" cy="${y(buckets[DAYS - 1])}" r="2.4" fill="#9fc3ff"></circle>`;
}

fetch('/globe/events.json', { cache: 'no-store' }).then(r => {
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}).then(d => {
  allEvents = d.events;
  showFilters(allEvents);
  refreshPins(allEvents);
  buildSpark(allEvents);
  buildTotal(d.history || []);
  document.getElementById('updated').textContent =
    d.count + ' active events · updated ' + new Date(d.updated).toLocaleString();
}).catch(err => {
  document.getElementById('updated').textContent = 'failed to load events: ' + err;
});
