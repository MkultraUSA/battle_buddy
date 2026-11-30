# Globe route cutover (proposed; NOT applied)

The app now owns `/globe/`, `/globe/globe.js` and an explicit allowlist of four
`/globe/vendor/` assets. The HTML uses the same links/order as `/public`, with
Disaster Globe active. The canvas and panels occupy the remaining viewport
below the wrapping site menu; ResizeObserver resizes the WebGL canvas.

Source: `Context Forge/projects/battle-buddy/globe-nav-2026-11-29/globe-static-from-prod-2026-11-30.tgz`,
provided by Elon on 2026-11-30, copied from `/var/www/disaster-globe`.
The bundled globe.gl identifies itself as version 2.46.2. Vendor bytes are unchanged.
The page's only data request was relative `events.json`; it now explicitly
requests `/globe/events.json` without caching. `poller.py` keeps writing the
existing `/var/www/disaster-globe/events.json`. Do not move or commit the poller,
`disasters.db`, or `events.json`.

## Security and proposed nginx replacement

Elon reports `/globe/disasters.db` and `/globe/poller.py` currently return HTTP
200. The existing directory-wide nginx alias exposes more than the page needs.
Merging the app routes alone does **not** fix that exposure: nginx's alias
would continue to bypass Flask. A deployment owner must replace the existing
`/globe/` alias with the following rules in the correct server block, after
Kevin approves the deployment. This PR applies no nginx or production changes.

```nginx
# Replace the old directory-wide /globe/ alias; do not leave both rules active.
location = /globe {
    return 308 /globe/;
}

# The sole mutable public file. Exact match: no directory-wide alias.
location = /globe/events.json {
    alias /var/www/disaster-globe/events.json;
    default_type application/json;
    add_header Cache-Control "no-store" always;
    add_header X-Content-Type-Options "nosniff" always;
}

# Use the site's existing Flask upstream/proxy settings if different.
location ^~ /globe/ {
    proxy_pass http://127.0.0.1:9001;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

Flask returns 404 for unknown globe paths, including the database, poller and
non-allowlisted vendor paths. Its existing public Content-Security-Policy also
covers these routes; the globe's inline JS and link handler were moved to an
external script without weakening that policy.

For a deployment without the nginx exact JSON location, set `GLOBE_EVENTS_PATH`
to the existing JSON file readable by the app. The app defaults to
`/var/www/disaster-globe/events.json`; it serves only that file, never its
parent directory. Container deployments need a **read-only single-file mount**
or an existing shared data mount if using this fallback. Nginx's exact-file
alias needs no app mount. A missing app data file returns 503, not sample data.

## Approved deployment checks and rollback

1. Back up the active nginx server block and record the deployed app revision
   before changes. Inspect all active matching locations and reuse the actual
   app upstream; the snippet is proposed, not a verified production config.
2. Deploy the reviewed app revision first. Before cutover, verify the page and
   assets directly against the app upstream; leave the poller/data in place.
3. Replace the alias, run `nginx -t`, then reload only after it passes.
4. Check `/globe/` and all five assets return 200; `/globe/events.json` returns
   current JSON with no-store; `/globe` redirects to `/globe/`.
5. Check `/globe/disasters.db`, `/globe/poller.py`, arbitrary files and vendor
   traversal paths return 404. Check menu links, active state, globe rotation,
   filters, event list/source links/callouts, and resizing on desktop/mobile.
6. If app rollback is necessary, restore the prior app revision. Retain the
   restricted globe routing (503 is safer than exposing the data directory),
   or use a reviewed temporary rule that returns 503 for `/globe/` while
   preserving the exact JSON rule. Do not blindly restore the vulnerable alias.

No host login, poller change, data import, nginx edit, merge or deployment is
part of this implementation task.

## Implementation validation

- `python -m ruff check .` passes using the repository's pinned Ruff 0.15.12.
- `python -m pytest -o addopts='' tests/test_globe_routes.py -q`: 16 passed.
- `node --check globe_assets/globe.js` passes; local DOM execution checks the
  actual script's data URL/cache, resize callbacks at three sizes, rotation,
  filters, list/callouts, source-link propagation, escaping and HTTP errors.
  This harness stubs WebGL and does not prove visual layout/rendering.
- Vendor files compare byte-for-byte with the supplied archive.
- Desktop/mobile visual QA remains required: the connected Browser tool needs
  unavailable approval; local Chromium launch is denied by macOS Mach-port
  permissions. No screenshot or WebGL-rendering pass is claimed.
- Broader public regression selection: 94 passed, 26 failed during app import
  because the isolated local environment lacks `faster_whisper`. These are not
  asserted as passing; review the PR's full CI run in its dependency environment.
- `graphify-out/GRAPH_REPORT.md` is absent and `graphify update .` cannot run
  because the CLI is not installed. No graph artifacts were changed.
