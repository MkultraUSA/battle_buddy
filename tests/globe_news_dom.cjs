const { JSDOM } = require('jsdom');
const fs = require('node:fs');
const assert = require('node:assert/strict');
const root=__dirname+'/..';
const html=fs.readFileSync(root+'/templates/globe.html','utf8');
const script=fs.readFileSync(root+'/globe_assets/globe.js','utf8');
async function run(fail=false,stale=false) {
 const dom=new JSDOM(html,{runScripts:'outside-only',url:'http://localhost/globe/'});
 const w=dom.window, doc=w.document;
 const state={controls:{},calls:{},observed:null,requested:null};
 const globe=new Proxy({}, {get:(_,key)=>key==='controls'?()=>state.controls:(value)=>{state.calls[key]=value;return globe}});
 w.Globe=()=>()=>globe;
 w.ResizeObserver=class {constructor(fn){state.resize=fn}observe(el){state.observed=el}};
 const payload={events:[{id:'q',category:'quake',title:'QA <img src=x onerror=alert(1)>',lat:30,lon:-97,source:'usgs',magnitude:4,url:'https://example.org/event',summary:'<script>alert(1)</script>'},{id:'s',category:'wind',source:'nws',title:'QA storm',lat:20,lon:10}],count:2,updated:'2026-11-30',sources:Object.fromEntries(['usgs','nws','wfigs','ndbc','cpc','usgs_world','gdacs','hackernews','bleeping','bbc','bank_chase','bank_bank_of_america','bank_wells_fargo','bank_citibank','bank_capital_one','bank_us_bank','bank_pnc','bank_truist','bank_charles_schwab','bank_fidelity','bank_zelle','bank_paypal','bank_cash_app'].map(k=>[k,{fetched_at:stale?'2020-01-01T00:00:00Z':new Date().toISOString()}]))};
 payload.sources.cpc.status = 'El Niño Advisory';
 payload.events.push({id:'b',source:'ndbc',category:'buoy_high',lat:37,lon:-122,title:'Buoy 46026: 13.1 ft',time:new Date().toISOString(),wave_height_ft:13.12});
 payload.events.push({id:'old-b',source:'ndbc',category:'buoy_high',lat:37,lon:-122,title:'Old buoy',time:'2020-01-01T00:00:00Z'});
 payload.events.push({id:'global',source:'usgs_world',category:'quake',magnitude:6,lat:10,lon:140,title:'World quake'});
 payload.events.push({id:'gdacs',source:'gdacs',category:'quake',magnitude:6,lat:10,lon:140,title:'GDACS quake',alert_level:'red',duplicate_of:'global'});
 payload.events.push({id:'flood',source:'gdacs',category:'flood',lat:20,lon:30,title:'GDACS flood',alert_level:'orange'});
 payload.events.push({...payload.events[0], source:'usgs_world'}); // same USGS ID in CA and world
 w.fetch=async (url,options)=>{state.requested={url,options};return {ok:!fail,status:fail?503:200,json:async()=>payload}};
 w.eval(script + '\nwindow.setTestEvents = events => {allEvents = events}; window.setTestStatus = status => {sourceStatus = status};');
 await new Promise(resolve=>setTimeout(resolve,30));
 if(fail){assert.match(doc.querySelector('#updated').textContent,/Could not refresh reports: Error: HTTP 503/);dom.window.close();return;}
 assert.match(doc.querySelector('#enso-status').textContent,/ENSO: El Niño Advisory/);
 assert.equal(doc.querySelector('#enso-status').textContent.includes('stale'),stale);
 assert.match(doc.querySelector('#source-times').textContent,/NOAA CPC ENSO:/);
 assert.ok(state.calls.pointRadius({category:'buoy_high'}) > state.calls.pointRadius({category:'buoy'}));
 assert.notEqual(state.calls.pointColor({category:'buoy_high'}),state.calls.pointColor({category:'buoy'}));
 const buoyFilter=doc.querySelectorAll('#filters input')[3];
 buoyFilter.checked=false;buoyFilter.dispatchEvent(new w.Event('change'));
 assert.equal(state.calls.pointsData.some(e=>e.source==='ndbc'),false);
 buoyFilter.checked=true;buoyFilter.dispatchEvent(new w.Event('change'));
 assert.equal(state.calls.pointsData.filter(e=>e.source==='ndbc').length,1);
 assert.equal(state.requested.url,'/globe/events.json');assert.equal(state.requested.options.cache,'no-store');
 assert.equal(state.observed.id,'globe');
 for(const [width,height] of [[1440,850],[390,670],[844,260]]) {
  Object.defineProperty(doc.querySelector('#globe'),'clientWidth',{configurable:true,value:width});
  Object.defineProperty(doc.querySelector('#globe'),'clientHeight',{configurable:true,value:height});
  state.resize();assert.equal(state.calls.width,width);assert.equal(state.calls.height,height);
 }
 assert.equal(state.calls.pointsData.length,5);
 assert.equal(state.calls.pointOfView.altitude,2.5);
 assert.match(doc.querySelector('#camera').textContent,/World → California/);
 const world=doc.querySelector('#world-layer');
 assert.equal(world.checked,true);
 world.checked=true;world.dispatchEvent(new w.Event('change'));
 assert.equal(state.calls.pointsData.length,5); // CA/world ID + GDACS spatial duplicates suppressed
 assert.equal(state.calls.pointsData.some(e=>e.id==='gdacs'),false);
 assert.equal(state.calls.pointColor(payload.events.find(e=>e.id==='flood')),'#ffa638');
 assert.equal(state.calls.pointColor(payload.events.find(e=>e.id==='gdacs')),'#ff4545');
 doc.querySelector('#camera').click();assert.equal(state.calls.pointOfView.lat,37);
 assert.equal(state.calls.pointsData.length,5); // zoom preset preserves worldwide data
 doc.querySelector('#camera').click();assert.equal(state.calls.pointOfView.altitude,2.5);
 world.checked=false;world.dispatchEvent(new w.Event('change'));
 assert.equal(state.calls.pointsData.length,3);
 assert.equal(state.calls.pointOfView.altitude,2.5);assert.equal(state.controls.autoRotate,false);
 assert.equal(doc.querySelectorAll('#filters input').length,7);
 assert.equal(doc.querySelector('#stale').hidden,!stale);
 assert.ok(state.calls.pointRadius({category:'quake',magnitude:5}) > state.calls.pointRadius({category:'quake',magnitude:1}));
 doc.querySelector('#spin').click();assert.equal(state.controls.autoRotate,true);
 doc.querySelector('#spin').click();assert.equal(state.controls.autoRotate,false);
 const filter=doc.querySelector('#filters input');filter.checked=false;filter.dispatchEvent(new w.Event('change'));
 assert.equal(state.calls.pointsData.length,2);assert.equal(doc.querySelectorAll('.evrow').length,2);
 filter.checked=true;filter.dispatchEvent(new w.Event('change'));
 const row=doc.querySelector('.evrow');assert.equal(row.querySelector('img'),null);
 row.click();assert.equal(doc.querySelector('#callout').style.display,'block');
 assert.equal(doc.querySelector('#callout h2').textContent,payload.events[0].title);assert.equal(doc.querySelector('#callout script'),null);
 doc.querySelector('#close').click();assert.equal(doc.querySelector('#callout').style.display,'none');
 let bubbled=false;doc.addEventListener('click',()=>{bubbled=true},{once:true});
 row.querySelector('a').addEventListener('click',e=>e.preventDefault());row.querySelector('a').click();assert.equal(bubbled,false);
 const news = [
  {id:'news-cyber',source:'hackernews',category:'cyber',lat:48,lon:2,title:'Paris data breach',time:new Date().toISOString()},
  {id:'news-cyber',source:'bleeping',category:'cyber',lat:48,lon:2,title:'Paris data breach',time:new Date().toISOString()},
  {id:'news-bank',source:'bank_chase',category:'outage',lat:40,lon:-73,title:'Outage',time:new Date().toISOString()},
  {id:'news-bbc',source:'bbc',category:'world_news',lat:48,lon:2,title:'Paris news',time:new Date().toISOString()},
  {id:'old-bank',source:'bank_chase',category:'outage',lat:40,lon:-73,title:'Old outage',time:new Date(Date.now()-49*3600000).toISOString()},
  {id:'old-news',source:'bbc',category:'world_news',lat:40,lon:-73,title:'Old news',time:new Date(Date.now()-8*86400000).toISOString()},
 ];
 const combined = [...payload.events,...news];
 w.setTestEvents(combined);
 w.showFilters(combined);w.refreshPins(combined);
 assert.equal(state.calls.pointsData.filter(e=>e.id.startsWith('news')).length,3);
 assert.equal(state.calls.pointsData.some(e=>e.id==='old-bank'||e.id==='old-news'),false);
 assert.equal(new Set(news.slice(0,4).map(e=>state.calls.pointColor(e))).size,3);
 for(const [label,category] of [['outages','outage'],['breaches','cyber'],['BBC World','world_news']]) {
   const row=[...doc.querySelectorAll('#filters label')].find(el=>el.textContent.includes(label));
   assert.ok(row);
   assert.equal(row.querySelector('.count').textContent,'1');
   const checkbox=row.querySelector('input');checkbox.checked=false;checkbox.dispatchEvent(new w.Event('change'));
   assert.equal(state.calls.pointsData.some(e=>e.category===category),false);
   assert.equal(state.calls.pointsData.filter(e=>e.id.startsWith('news')).length,2);
   checkbox.checked=true;checkbox.dispatchEvent(new w.Event('change'));
 }
 assert.match(doc.querySelector('#legend').textContent,/Cyber \/ breach report/);
 assert.match(doc.querySelector('#source-times').textContent,/Google News · Chase:/);
 const status={...payload.sources,bank_chase:{fetched_at:new Date().toISOString(),error:'TimeoutError'}};
 w.setTestStatus(status);w.updateFreshness();
 assert.equal(doc.querySelector('#stale').hidden,false);
 assert.match(doc.querySelector('#stale').textContent,/Google News · Chase/);
 dom.window.close();
}
(async()=>{await run();await run(true);await run(false,true);console.log('PASS: news toggles/colors/legend, SHA-ID cross-source dedup, outage/news age expiry, per-bank timestamps and recent fetch error banner; World layer on/off, independent camera world/California, USGS/GDACS and CA/world dedup, GDACS alert colors, worldwide stale metadata, NOAA ENSO label/timestamp/staleness, buoy toggle/highlight/observation-age filtering, actual globe JS data URL/cache, resize callbacks (3 sizes), rotation, source filters, World defaults and California zoom preset, magnitude sizing, fresh/stale banners, event rows, callout/close, source-link propagation, escaped text, HTTP error display. DOM harness stubs WebGL; visual layout NOT verified.')})().catch(e=>{console.error(e);process.exit(1)});
