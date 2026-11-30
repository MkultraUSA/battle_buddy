const CATS = {
  quake: { label: 'Earthquake (size = magnitude)', color: '#ffb347' },
  wave: { label: 'Surf / coastal hazard', color: '#3dd6ff' },
  buoy: { label: 'Buoy wave height', color: '#46e0bc' },
  buoy_high: { label: 'Buoy waves >12 ft (not a surf warning)', color: '#ff7043' },
  flood: { label: 'Flood', color: '#4fa8ff' },
  winter: { label: 'Winter storm', color: '#b07cff' },
  wind: { label: 'Wind / severe weather', color: '#e6ddff' },
  fire_weather: { label: 'Fire weather', color: '#f7c948' },
  heat: { label: 'Heat', color: '#ff4fd8' },
  fire: { label: 'Wildfire', color: '#ff6b4a' },
};
const SOURCES = { usgs: 'USGS earthquakes', nws: 'NWS CA alerts', wfigs: 'NIFC / WFIGS wildfires', ndbc: 'NOAA NDBC buoy waves' };
const STATUS_SOURCES = { ...SOURCES, cpc: 'NOAA CPC ENSO' };
const enabled = Object.fromEntries(Object.keys(SOURCES).map(k => [k, true]));
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const safeUrl = u => { const s = String(u || ''); return /^(https?:)?\/\//i.test(s) ? s.replace(/"/g, '%22') : '#'; };
let spinning = false;
const globeEl = document.getElementById('globe');

const globe = Globe({ animateIn: false })(globeEl)
  .globeImageUrl('/globe/vendor/earth-night.jpg')
  .bumpImageUrl('/globe/vendor/earth-topology.png')
  .backgroundImageUrl('/globe/vendor/night-sky.png')
  .backgroundColor('rgba(5,7,13,1)')
  .atmosphereColor('#4a7fc9')
  .atmosphereAltitude(0.18)
  .pointOfView({ lat: 37, lng: -119.5, altitude: 1.1 });

// Measure the content area, including after the navigation wraps on mobile.
const resizeGlobe = () => {
  globe.width(globeEl.clientWidth).height(globeEl.clientHeight);
};
new ResizeObserver(resizeGlobe).observe(globeEl);
resizeGlobe();

globe.controls().autoRotate = false;
globe.controls().autoRotateSpeed = 0.35;
globe.controls().enableDamping = true;

document.getElementById('spin').onclick = () => {
  spinning = !spinning;
  globe.controls().autoRotate = spinning;
  document.getElementById('spin').textContent = spinning ? '⟳ auto-rotate: on' : '⟳ auto-rotate: off';
};


function currentObservation(e) {
  const t = Date.parse(e.time);
  return e.source !== 'ndbc' || (Number.isFinite(t) && Date.now() - t <= 3 * 3600000 && t <= Date.now() + 300000);
}

function showFilters(events) {
  const box = document.getElementById('filters');
  box.innerHTML = '';
  Object.entries(SOURCES).forEach(([key, label]) => {
    const row = document.createElement('label');
    row.className = 'catrow';
    row.innerHTML = `<input type="checkbox" ${enabled[key] ? 'checked' : ''}> <span>${label}</span><span class="count">${events.filter(e => e.source === key && currentObservation(e)).length}</span>`;
    row.querySelector('input').onchange = ev => {
      enabled[key] = ev.target.checked;
      refreshPins(allEvents);
    };
    box.appendChild(row);
  });
  document.getElementById('legend').innerHTML = Object.values(CATS).map(c =>
    `<div class="catrow"><span class="dot" style="background:${c.color}"></span><span>${c.label}</span></div>`).join('');
}

let allEvents = [];
function refreshPins(events) {
  const shown = events.filter(e => enabled[e.source] && currentObservation(e));
  globe.pointsData(shown)
    .pointLat(d => +d.lat)
    .pointLng(d => +d.lon)
    .pointAltitude(d => 0.012)
    .pointRadius(d => d.category === 'quake' ? Math.max(0.05, Math.min(0.65, (Number(d.magnitude) + 1) * 0.065)) : d.category === 'buoy_high' ? 0.22 : 0.12)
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
    <div class="meta">${t ? '🕒 ' + t + '<br>' : ''}source: ${esc(SOURCES[d.source] || d.source)}${d.expires ? '<br>expires: ' + esc(new Date(d.expires).toLocaleString()) : ''}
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

let sourceStatus = {};
let loadFailed = false;
function updateFreshness() {
  const stale = Object.keys(STATUS_SOURCES).filter(key => {
    const t = Date.parse(sourceStatus[key]?.fetched_at);
    return !Number.isFinite(t) || Date.now() - t > 2 * 3600000 || t > Date.now() + 300000;
  });
  const banner = document.getElementById('stale');
  banner.hidden = stale.length === 0 && !loadFailed;
  banner.textContent = loadFailed ? 'Data refresh unavailable. Last loaded reports shown; check official sources.' : stale.length ? 'Stale or unavailable data: ' + stale.map(k => STATUS_SOURCES[k]).join(', ') + '. Last known reports shown; check official sources.' : '';
  const cpc = sourceStatus.cpc;
  document.getElementById('enso-status').textContent = 'ENSO: ' + (cpc?.status || 'unavailable') +
    (stale.includes('cpc') ? ' (stale or unavailable)' : cpc?.error ? ' (latest fetch failed)' : '');
  document.getElementById('source-times').textContent = Object.keys(STATUS_SOURCES).map(k =>
    STATUS_SOURCES[k] + ': ' + (sourceStatus[k]?.fetched_at ? new Date(sourceStatus[k].fetched_at).toLocaleString() : 'never fetched') +
    (sourceStatus[k]?.error ? ' (latest fetch failed)' : '')).join(' · ');
}
async function loadEvents() {
  try {
    const r = await fetch('/globe/events.json', { cache: 'no-store' });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const d = await r.json();
    if (!Array.isArray(d.events) || !d.sources) throw new Error('Invalid feed');
    loadFailed = false;
    allEvents = d.events;
    sourceStatus = d.sources;
    showFilters(allEvents);
    refreshPins(allEvents);
    document.getElementById('updated').textContent = allEvents.length + ' reports · snapshot ' + new Date(d.updated).toLocaleString();
    updateFreshness();
  } catch (err) {
    loadFailed = true;
    document.getElementById('updated').textContent = 'Could not refresh reports: ' + err;
    // A failed page refresh must remain visible even if the prior snapshot is young.
    const banner = document.getElementById('stale');
    banner.hidden = false;
    banner.textContent = 'Data refresh unavailable. Last loaded reports shown; check official sources.';
  }
}
loadEvents();
setInterval(loadEvents, 5 * 60000); // Only our JSON snapshot; no browser requests to upstream feeds.
setInterval(() => { updateFreshness(); showFilters(allEvents); refreshPins(allEvents); }, 60000);
