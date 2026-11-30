const CATS = {
  outage: { label: 'Bank / network outage report', color: '#ffee58' },
  cyber: { label: 'Cyber / breach report', color: '#ff5f9e' },
  world_news: { label: 'World news (approximate location)', color: '#a8e6cf' },
  quake: { label: 'Earthquake (size = magnitude)', color: '#ffb347' },
  wave: { label: 'Surf / coastal hazard', color: '#3dd6ff' },
  buoy: { label: 'Buoy wave height', color: '#46e0bc' },
  buoy_high: { label: 'Buoy waves >12 ft (not a surf warning)', color: '#ff7043' },
  flood: { label: 'Flood', color: '#4fa8ff' },
  winter: { label: 'Winter storm', color: '#b07cff' },
  wind: { label: 'Wind / severe weather', color: '#e6ddff' },
  fire_weather: { label: 'Fire weather', color: '#f7c948' },
  heat: { label: 'Heat', color: '#ff4fd8' },
  cyclone: { label: 'Tropical cyclone', color: '#ad8cff' },
  volcano: { label: 'Volcano', color: '#e77bff' },
  drought: { label: 'Drought', color: '#d8be75' },
  fire: { label: 'Wildfire', color: '#ff6b4a' },
};
const SOURCES = { usgs: 'USGS earthquakes', nws: 'NWS CA alerts', wfigs: 'NIFC / WFIGS wildfires', ndbc: 'NOAA NDBC buoy waves', outage: 'Bank / network outages (news)', cyber: 'Hacks / breaches (news)', world_news: 'BBC World news' };
const WORLD_SOURCES = { usgs_world: 'USGS worldwide quakes', gdacs: 'GDACS current events' };
const ALERT_COLORS = { green: '#52d273', orange: '#ffa638', red: '#ff4545' };
const eventColor = d => d.source === 'gdacs' ? ALERT_COLORS[d.alert_level] || '#ffffff' : (CATS[d.category] || {}).color || '#ffffff';
const NEWS_SOURCES = {
  bank_chase: "Google News · Chase",
  bank_bank_of_america: "Google News · Bank of America",
  bank_wells_fargo: "Google News · Wells Fargo",
  bank_citibank: "Google News · Citibank",
  bank_capital_one: "Google News · Capital One",
  bank_us_bank: "Google News · US Bank",
  bank_pnc: "Google News · PNC",
  bank_truist: "Google News · Truist",
  bank_charles_schwab: "Google News · Charles Schwab",
  bank_fidelity: "Google News · Fidelity",
  bank_zelle: "Google News · Zelle",
  bank_paypal: "Google News · PayPal",
  bank_cash_app: "Google News · Cash App",
  hackernews: "The Hacker News",
  bleeping: "BleepingComputer",
  bbc: "BBC World",
};
const STATUS_SOURCES = { ...Object.fromEntries(Object.entries(SOURCES).filter(([k]) => !['outage', 'cyber', 'world_news'].includes(k))), ...WORLD_SOURCES, ...NEWS_SOURCES, cpc: 'NOAA CPC ENSO' };
const layerFor = e => NEWS_SOURCES[e.source] ? e.category : e.source;
const enabled = Object.fromEntries(Object.keys(SOURCES).map(k => [k, true]));
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const safeUrl = u => { const s = String(u || ''); return /^(https?:)?\/\//i.test(s) ? s.replace(/"/g, '%22') : '#'; };
let spinning = false;
let worldEnabled = true;
let worldCamera = true;
const globeEl = document.getElementById('globe');

const globe = Globe({ animateIn: false })(globeEl)
  .globeImageUrl('/globe/vendor/earth-night.jpg')
  .bumpImageUrl('/globe/vendor/earth-topology.png')
  .backgroundImageUrl('/globe/vendor/night-sky.png')
  .backgroundColor('rgba(5,7,13,1)')
  .atmosphereColor('#4a7fc9')
  .atmosphereAltitude(0.18)
  .pointOfView({ lat: 20, lng: 0, altitude: 2.5 });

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


document.getElementById('world-layer').onchange = ev => {
  worldEnabled = ev.target.checked;
  showFilters(allEvents);
  refreshPins(allEvents);
};
document.getElementById('camera').onclick = () => {
  worldCamera = !worldCamera;
  globe.pointOfView(worldCamera ? { lat: 20, lng: 0, altitude: 2.5 } : { lat: 37, lng: -119.5, altitude: 1.1 }, 900);
  document.getElementById('camera').textContent = worldCamera ? 'Camera: World → California' : 'Camera: California → World';
};

function visibleEvents(events) {
  const candidates = events.filter(e => (WORLD_SOURCES[e.source] ? worldEnabled : enabled[layerFor(e)]) && currentObservation(e));
  const usgsIds = new Set(candidates.filter(e => e.source === 'usgs' || e.source === 'usgs_world').map(e => e.id));
  const seen = new Set();
  return candidates.filter(e => {
    if (e.duplicate_of && usgsIds.has(e.duplicate_of)) return false;
    if (seen.has(e.id)) return false;
    seen.add(e.id);
    return true;
  });
}

function currentObservation(e) {
  const t = Date.parse(e.time);
  if (NEWS_SOURCES[e.source]) {
    const maxAge = e.category === 'outage' ? 48 * 3600000 : 7 * 86400000;
    return Number.isFinite(t) && Date.now() - t <= maxAge && t <= Date.now() + 300000;
  }
  return e.source !== 'ndbc' || (Number.isFinite(t) && Date.now() - t <= 3 * 3600000 && t <= Date.now() + 300000);
}

function showFilters(events) {
  const box = document.getElementById('filters');
  box.innerHTML = '';
  Object.entries(SOURCES).forEach(([key, label]) => {
    const row = document.createElement('label');
    row.className = 'catrow';
    row.innerHTML = `<input type="checkbox" ${enabled[key] ? 'checked' : ''}> <span>${label}</span><span class="count">${new Set(events.filter(e => layerFor(e) === key && currentObservation(e)).map(e => e.id)).size}</span>`;
    row.querySelector('input').onchange = ev => {
      enabled[key] = ev.target.checked;
      refreshPins(allEvents);
    };
    box.appendChild(row);
  });
  document.getElementById('legend').innerHTML = [...Object.values(CATS), ...Object.entries(ALERT_COLORS).map(([level, color]) => ({label: 'GDACS ' + level + ' alert', color}))].map(c =>
    `<div class="catrow"><span class="dot" style="background:${c.color}"></span><span>${c.label}</span></div>`).join('');
}

let allEvents = [];
function refreshPins(events) {
  const shown = visibleEvents(events);
  globe.pointsData(shown)
    .pointLat(d => +d.lat)
    .pointLng(d => +d.lon)
    .pointAltitude(d => 0.012)
    .pointRadius(d => d.category === 'quake' ? Math.max(0.05, Math.min(0.65, (Number(d.magnitude) + 1) * 0.065)) : d.category === 'buoy_high' ? 0.22 : 0.12)
    .pointColor(eventColor)
    .pointLabel(d => esc((CATS[d.category] || {}).label + ': ' + d.title));
  buildEventList(shown);
}
globe.onPointClick(d => showCallout(d));

function showCallout(d) {
  const cat = { ...(CATS[d.category] || { label: d.category }), color: eventColor(d) };
  if (d.alert_level) cat.label += ' · GDACS ' + d.alert_level + ' alert';
  const t = d.time ? new Date(d.time).toLocaleString() : '';
  document.getElementById('c-body').innerHTML = `
    <span class="badge" style="background:${cat.color}22;color:${cat.color};border:1px solid ${cat.color}55">${esc(cat.label)}</span>
    <h2>${esc(d.title)}</h2>
    <div class="desc">${esc(d.summary || '')}</div>
    <div class="coords">📍 ${(+d.lat).toFixed(2)}, ${(+d.lon).toFixed(2)}</div>
    <div class="meta">${t ? '🕒 ' + t + '<br>' : ''}source: ${esc(STATUS_SOURCES[d.source] || d.source)}${d.expires ? '<br>expires: ' + esc(new Date(d.expires).toLocaleString()) : ''}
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
    const c = eventColor(e);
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
    return sourceStatus[key]?.error || !Number.isFinite(t) || Date.now() - t > 2 * 3600000 || t > Date.now() + 300000;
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
