# California globe deployment plan (NOT applied)

PR218 tracks the globe page, public site menu, assets, and the replacement
`scripts/fetch_globe_events.py`. The old out-of-repo `poller.py` is retired by
this plan; it is not imported, executed or served. No production changes,
schedule installation or merge are part of this PR.

## Feed contract

- [USGS GeoJSON](https://earthquake.usgs.gov/earthquakes/feed/v1.0/geojson.php):
  union/dedup of `all_day` and `significant_week`, bounding box longitude
  -125..-114, latitude 32..42.1 (includes offshore/border vicinity). Marker
  radius grows with magnitude. This is a bounding box, not a state boundary.
- [NWS API](https://www.weather.gov/documentation/services-web-api):
  `https://api.weather.gov/alerts/active?area=CA`; actual coastal/surf/tsunami/rip
  current, flood, storm, wind, red flag/fire weather and heat alerts. Color by
  hazard type; markers use approximate polygon bounding-box centers. Null
  geometries resolve official affected-zone polygons, cached per run; multiple
  zones use the average of their centers. These are not exact hazard boundaries.
- [NIFC/WFIGS current incidents](https://services3.arcgis.com/T4QMspbfLg3qTGWY/ArcGIS/rest/services/WFIGS_Incident_Locations_Current/FeatureServer/0):
  `POOState = 'US-CA'`, wildfire category WF, no reported fire-out time. Paged
  queries; incident modification time is displayed separately from fetch time.
  Incident records can lag conditions; a current-source record is not a claim
  that flames are active at that location now.

All requests run server-side, with a 15-second timeout and a contact User-Agent
(`BattleBuddyGlobe/1.0 (https://battlebuddy.news; admin@libertas.mobi)`).
The browser requests only the shared snapshot, on load/every five minutes.
NDBC buoy measurements and optional ENSO label are omitted; coastal hazards
come from NWS. NWS hazards do not attribute a cause to El Nino.

Only one mutable artifact is written: `/var/lib/battlebuddy-globe/data/globe-events.json`
(outside the repo and web root). Write uses fsync and atomic replace; do not
mount just the inode into a container because atomic replacement changes it.
Each successful source updates `sources.<name>.fetched_at`; failure keeps that
source's prior events and time, and records an error type. A total outage keeps
last good bytes unchanged and exits nonzero. A successful empty response clears
that source's old events. No old file and a total outage leaves no file/HTTP503.
The page shows per-source fetch times and a banner if any time is missing or
older than two hours. Fetch errors are also visible. Timestamps measure retrieval,
not the age of an event; source event times and links remain in event details.

## Scheduler and app data access (review before applying)

Included units: `systemd/bb-globe-fetch.service` and `.timer`.
Proposed runtime: dedicated unprivileged `battlebuddy-globe` system user,
`/usr/bin/python3` (stdlib only), repository at `/opt/battlebuddy`, writable
StateDirectory `/var/lib/battlebuddy-globe`, ten-minute timer, eight-minute job cap.
Confirm actual checkout/Python locations and runtime account before installing.
The service is sandboxed, cannot write the repo, and writes world-readable JSON
only; do not put sensitive files in this data directory.

The deployment owner should, after review and authorization:

1. Back up the deployed app revision, nginx server block and any existing globe
   JSON outside the web root; record rollback paths. Confirm current scheduler
   inventory and stop/disable any old globe poller without deleting its data.
2. Create the dedicated system user if absent; install both reviewed units in
   `/etc/systemd/system`, run `systemd-analyze verify` on the installed units,
   then daemon-reload. Start the oneshot manually and inspect its journal and
   JSON source timestamps/counts before enabling the timer. No command here
   has been run on production.
3. Point the app's `GLOBE_EVENTS_PATH` at the output (also the default). If the app
   runs in Docker, mount the **data directory** read-only at
   `/var/lib/battlebuddy-globe/data`; the app exposes only its exact JSON file, never
   directory contents. Keep the fetcher as a host service. Confirm app user can
   read it and directory traversal works.
4. Replace the directory alias described below; validate `nginx -t` before
   reloading. Verify the app/data route before enabling
   `systemctl enable --now bb-globe-fetch.timer`. Check another successful run
   and `systemctl list-timers bb-globe-fetch.timer`.

## Required nginx cutover

Reported exposure: `/globe/disasters.db` and `/globe/poller.py` return HTTP200
under the existing directory alias. App allowlists alone cannot fix requests
nginx handles first. Replace **all** old globe directory/JSON aliases with the
following proxy locations, reusing the real site's upstream/proxy settings.
No broad filesystem alias remains; JSON goes through the explicit app route.

```nginx
location = /globe { return 308 /globe/; }
location ^~ /globe/ {
    proxy_pass http://127.0.0.1:9001;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

The app serves `/globe/`, `/globe/globe.js`, exactly four allowlisted vendor
files and `/globe/events.json` (no-store). Missing data is503. Unknown files,
`.db`, `.py`, vendor traversal and `/globe/data/` return404. Existing public CSP
is retained. Vendor bytes came unchanged from Elon's supplied production
archive; globe.gl identifies as2.46.2.

## Verification and rollback

Check page/menu/assets/data and deny-path responses through both app and nginx.
On desktop/mobile, check California camera, legend, all three source toggles,
magnitude sizing, click details/time/source links, menu wrapping and canvas
resize. Simulate missing/over-two-hour source timestamps and unavailable JSON;
check that an already-open tab updates freshness without reload. Follow official
sources for emergency instructions; this is a report display.

Rollback: stop/disable the new timer, restore prior app revision and saved data
only after checking for newer writes. Preserve restricted nginx routing or return
503 for the globe; do not restore the vulnerable directory alias. Keep source
archive/database backups outside public serving. No data deletion is needed.

Local validation evidence and current CI are in the PR description/handoff.
Graphify report/CLI are absent; no graph update was possible. Visual WebGL QA
remains a reviewer check: the earlier browser access and local Chromium launch
were blocked, so DOM-stub tests do not establish rendering quality.


### NOAA buoy and ENSO snapshot fields

The existing fetch timer also caches NOAA NDBC [latest observations](https://www.ndbc.noaa.gov/data/latest_obs/latest_obs.txt) and the NOAA CPC [ENSO alert status](https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/enso_advisory/ensodisc.shtml). No new service, keys, or browser scraping are required. NDBC events have `source: ndbc`, observation `time`, `wave_height_m`, `wave_height_ft` and `high_surf`. The coastal/offshore selection is 32.5–42°N, 125–117°W; stations with missing wave height, observations older than three hours, or timestamps more than five minutes ahead are omitted. Heights are significant wave height, not breaking surf height. Above 12 ft gets an orange, larger marker; NWS surf alerts remain a separate layer.

ENSO is metadata, not a geographic event: `sources.cpc.status`, `url`, `fetched_at`, `error`. Both sources use the existing 15-second timeout, response size cap, atomic output, per-source last-good retention and two-hour fetch staleness banner. A failed CPC parse retains the prior label and its original fetched time. The browser only reads `/globe/events.json`; its ENSO label marks old/missing data and its source timestamp appears with the other feeds. Old cached snapshots without either source show them unavailable until the fetcher succeeds.

After updating the app/fetcher through the normal deployment, run the existing fetch service and verify `sources.ndbc.fetched_at`, `sources.cpc.fetched_at` and `sources.cpc.status` in the snapshot. The NDBC layer toggle should affect only buoy markers. Confirm the ENSO label matches the CPC source, and verify observation timestamps in buoy details. Roll back by reverting the follow-up commit; the earlier frontend ignores the additional source metadata.

### Worldwide layer

The same server-side timer fetches USGS [significant past week](https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/significant_week.geojson) and [M4.5+ past day](https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_day.geojson) into `sources.usgs_world`, plus [GDACS current RSS](https://www.gdacs.org/xml/rss.xml) into `sources.gdacs`. Each source has independent `fetched_at`, `error` and count, uses the existing 15-second request timeout and last-good retention, and participates in the stale banner. The worldwide USGS source succeeds only when both feeds parse; an individual failed feed retains the previous combined source. GDACS accepts current tropical cyclones, floods, volcanoes, earthquakes, droughts and wildfires, using its green/orange/red alert colors (GDACS / European Union, CC BY 4.0). No new keys, service, client scraping or production configuration changes.

World is the initial camera and data view, with the **World** toggle checked. California remains a zoom preset with its detailed layers available; the independent camera button switches between World and California without changing layers. Worldwide USGS duplicates are collapsed by USGS ID, including overlap with California. GDACS episodes are collapsed to the newest modification per event ID. Likely USGS/GDACS earthquake matches (within 20 minutes, 150 km and one magnitude unit when known) are marked with `duplicate_of`; the page suppresses the GDACS marker only while its matching USGS event is visible. Raw source records remain in the snapshot so independent fetch failures do not destroy last-good source data. This proximity match is approximate and can miss or conflate close events; original reports remain authoritative.

After normal deployment, verify `sources.usgs_world.fetched_at` and `sources.gdacs.fetched_at`, switch the World layer on/off, switch both camera positions, and inspect GDACS alert colors and quake magnitude sizes. Simulate each worldwide source timing out and confirm original source times/data survive and become stale. Restore the preceding app revision to roll back; keep the restricted nginx routes and existing timer/data directory.
