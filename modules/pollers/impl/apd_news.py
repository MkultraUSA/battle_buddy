"""
modules/pollers/impl/apd_news.py
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
APD Press Release poller — polls Google News RSS for APD press releases
(homicides, shootings, stabbings) and Austin traffic fatality news.

NOTE: austintexas.gov/news is behind Incapsula CDN which hard-blocks the
Some VPS/cloud IP ranges may be blocked. Do NOT attempt to scrape austintexas.gov
directly from this server — it will always return 403. Google News RSS
aggregates APD press releases from KXAN, KVUE, AAS, etc. with no bot-detect.

Migrated from modules/pollers.py (apd_news_thread) as part of the
SOA / BasePoller refactor.

For each new article the poller:
  - Deduplicates against the ``apd_seen`` DB table (persistent across restarts).
    An article is recorded in ``apd_seen`` only *after* its processing outcome
    is handled, so an article whose processing raises is never lost: it stays
    unseen and the next cycle retries it (the cycle is reported as failed so
    BasePoller backs off). Deliberate skips (headline keyword, missing/stale
    pubDate) are handled outcomes and are marked seen.
  - Filters headlines by keyword list (_APD_HEADLINE_KW).
  - Resolves the real article URL (source RSS → Google CSE → Google /articles/).
  - Optionally fetches the article body via the Pi5 residential-IP fetch agent.
  - Extracts address from article body and geocodes it.
  - Determines the incident type (itype) from the headline.
  - Tries to match the article to a recent radio-detected incident in the DB.
  - If matched: stores the article link and posts a "press coverage" message to Talk.
  - If unmatched: creates a new incident record, posts to Talk, sends DM alerts,
    and places an ATAK marker when coordinates are available.
  - Records each article in a durable identity ledger (``apd_article_identity``)
    keyed by the stable RSS ``article['link']``, *before* the first side effect.
    The ledger maps that link to the resolved URL the work was recorded with and
    to the incident it produced, so a failure *after* the incident/article-link
    insert (seed write, DB error) leaves the article unseen, and the next cycle's
    retry still finds the prior incident/link/seed even when the URL resolver now
    returns a *different* URL: it never inserts a second incident or article
    link, never re-sends the alert and never re-posts to Talk. It only completes
    the side effects that are themselves idempotent (the seed append, which
    dedupes on the article URL). Failures *before* the ledger is written are
    unaffected — nothing is recorded, so the article is retried from scratch.

A secondary sub-poll fetches Austin traffic fatality news and links articles
to existing radio incidents (no new incident creation on no-match).

Circular-import safety: all imports from modules.config, modules.incident_engine,
modules.geocoding, and modules.pollers (send_dm_alert) are deferred inside
run() so this module is safely importable before application config is
initialised (e.g. during tests).
"""

from __future__ import annotations

import base64
import datetime
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email import utils as _email_utils

from modules.pollers.base import BasePoller

logger = logging.getLogger("APDNewsPoller")

# ---------------------------------------------------------------------------
# Module-level constants — literal copies; do NOT import from modules.config
# at load time to avoid circular imports during bootstrap.
# ---------------------------------------------------------------------------

APD_NEWS_URL: str = (
    "https://news.google.com/rss/search"
    "?q=APD+Austin+%22press+release%22+(homicide+OR+shooting+OR+stabbing)"
    "&hl=en-US&gl=US&ceid=US:en"
)
APD_NEWS_INTERVAL: float = 300.0  # poll every 5 minutes

# Broader Google News search for Austin traffic fatalities
TRAFFIC_NEWS_URL: str = (
    "https://news.google.com/rss/search"
    "?q=Austin+Texas+(fatal+crash+OR+pedestrian+killed+OR+hit-and-run)"
    "&hl=en-US&gl=US&ceid=US:en"
)

_ARTICLE_MAX_AGE_SECS: float = 72 * 3600  # reject articles older than 72 h

# Maps article event type → compatible radio incident itypes for matching
_NEWS_ITYPE_COMPAT: dict[str, set] = {
    "SHOOTING":        {"SHOOTING", "OFFICER DOWN", "WEAPONS"},
    "STABBING":        {"STABBING", "WEAPONS"},
    "HOMICIDE":        {"SHOOTING", "STABBING", "OFFICER DOWN", "WEAPONS"},
    "WEAPONS":         {"WEAPONS", "SHOOTING", "STABBING"},
    "CRASH/COLLISION": {"CRASH/COLLISION", "FATAL CRASH", "PEDESTRIAN INCIDENT"},
    "FATAL CRASH":     {"CRASH/COLLISION", "FATAL CRASH", "PEDESTRIAN INCIDENT"},
    "STRUCTURE FIRE":  {"STRUCTURE FIRE", "FIRE DISPATCH"},
}

# Source site RSS feeds reachable from VPS — used to resolve real article URLs
_APD_SOURCE_RSS: dict[str, str] = {
    "kxan.com":          "https://www.kxan.com/news/local/feed/",
    "kvue.com":          "https://www.kvue.com/feeds/syndication/rss/news/local/",
    "austincurrent.org": "https://austincurrent.org/feed/",
}

_APD_HEADLINE_KW: list[str] = [
    "homicide", "shooting", "shot", "stabbing", "robbery",
    "assault", "death", "body", "fatal", "critical", "officer",
    "arrest", "suspect", "murder", "aggravated",
]

_ARTICLE_STOP_WORDS: frozenset[str] = frozenset({
    "a", "an", "the", "and", "or", "in", "on", "at", "of", "to", "is", "was",
    "are", "were", "for", "with", "that", "this", "from", "by", "has", "have",
    "had", "been", "will", "be", "it", "its", "as", "up", "out", "after",
    "police", "apd", "austin", "texas", "tx", "officer", "officers",
    "department", "says", "said", "according", "report", "reported",
    "investigation", "man", "woman", "near", "over", "into", "between",
    "one", "two", "three", "new", "s", "no", "not", "they", "he", "she",
    "his", "her",
})


# ---------------------------------------------------------------------------
# Module-level lock (guards DB dedup operations shared across both sub-polls)
# ---------------------------------------------------------------------------
_APD_NEWS_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Pure helper functions — no module-level config imports
# ---------------------------------------------------------------------------

_HOMICIDE_JSON_LOCK = threading.Lock()

# Seed filename and the env var that relocates it. The path itself is resolved
# per call by _homicide_seed_path() so tests can redirect it without reloading
# this module, and so a sandbox/review clone can never touch the production
# seed at /opt/battlebuddy/homicides_2026.json.
_HOMICIDE_SEED_ENV = "HOMICIDE_SEED_PATH"


class HomicideSeedError(RuntimeError):
    """Raised when the curated homicide seed cannot be read or written.

    The seed is the authoritative area-wide homicide dataset, so an
    unreadable, corrupt, or unwritable seed is a deployment fault that must
    surface as a failed poll cycle. It is never treated as an empty seed:
    silently recreating the file would overwrite the curated history and
    silently reset the canonical count to 1.
    """


def _homicide_seed_path() -> str:
    """Resolve the homicide seed path (call-time) via the shared contract.

    Delegates to ``modules.config.resolve_homicide_seed_path`` — the single
    source of truth for the HOMICIDE_SEED_PATH / BATTLE_BUDDY_DATA_DIR /
    BATTLE_BUDDY_HOME precedence — so the writer can never resolve a different
    file than the readers (modules.homicide_count, the public API, the audio
    receiver's metrics). Whitespace-only env values are treated as unset at
    every level because the shared resolver strips them. The import is deferred
    for the same circular-import reason as the rest of this module's config
    access, and the resolver is called per call rather than snapshotted at
    import time, so a redirected sandbox picks the change up on the next write.

    With no env override the production default is unchanged:
    ``/opt/battlebuddy/homicides_2026.json``.
    """
    from modules.config import resolve_homicide_seed_path  # noqa: PLC0415

    return resolve_homicide_seed_path()


def _load_homicide_seed(path: str) -> list[dict]:
    """Load and validate the homicide seed, raising HomicideSeedError on fault.

    A missing or malformed seed is an explicit failure, never an empty list.
    """
    if not os.path.exists(path):
        raise HomicideSeedError(
            f"homicide seed not found at {path!r}; set {_HOMICIDE_SEED_ENV} or "
            f"BATTLE_BUDDY_HOME to the deployment data directory"
        )
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise HomicideSeedError(f"homicide seed at {path!r} is unreadable: {exc}") from exc
    if not isinstance(data, list):
        raise HomicideSeedError(
            f"homicide seed at {path!r} must be a JSON list, got {type(data).__name__}"
        )
    return data


_URL_TRACK_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "dclid", "msclkid", "yclid", "igshid", "si",
    "ref", "ref_src", "cmpid", "ncid",
})


def _normalize_url(url: str) -> str:
    """Normalize a news URL for duplicate comparison.

    Lowercases scheme/host, strips the fragment, common tracking parameters
    and a trailing slash on non-root paths. Unparseable URLs are lowercased.
    """
    url = (url or "").strip()
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url.lower()
    query = [
        (k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _URL_TRACK_PARAMS
    ]
    path = parts.path
    if len(path) > 1:
        path = path.rstrip("/")
    return urllib.parse.urlunsplit((
        parts.scheme.lower(), parts.netloc.lower(), path,
        urllib.parse.urlencode(query), "",
    ))


def _normalize_seed_text(value: object) -> str:
    """Collapse whitespace and case for seed date/victim/address comparison."""
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


_SEED_PLACEHOLDER_RE = re.compile(r"(?:unknown|unidentified)\b")


def _seed_victim_is_known(normalized_victim: str) -> bool:
    """A victim is usable as a dedupe key only when named (seed uses
    'Unknown', 'Unidentified …' and '' for unidentified cases — never
    dedupe on those)."""
    return bool(normalized_victim) and not _SEED_PLACEHOLDER_RE.match(normalized_victim)


def _seed_address_is_specific(normalized_address: str) -> bool:
    """An address is usable as a dedupe key only when it names a real
    location ('' and 'Unknown'/'Unidentified …' are placeholders)."""
    return bool(normalized_address) and not _SEED_PLACEHOLDER_RE.match(normalized_address)


def _append_homicide_json(
    *,
    inc_id: int,
    date: str,
    address: str,
    victim: str,
    summary: str,
    url: str,
    lat: float | None,
    lon: float | None,
) -> None:
    """Append a new confirmed homicide to the seed file (thread-safe).

    Enforces the canonical area-wide homicide counting policy:
    - ``url`` must be a non-empty string (the source press-release link).
      Entries without a URL are logged and dropped — they cannot be verified.
    - Deduplication, in order:
      1. normalized URL match (first entry for a URL wins);
      2. same ``date`` AND a known (non-placeholder) normalized ``victim``;
      3. same ``date`` AND a specific (non-placeholder) ``address``, only
         when at least one side's victim is a placeholder — two named
         victims at the same address are two cases.
      Date alone is never a dedupe key.
    """
    if not url:
        logger.info("[apd-news] homicide append skipped: empty url")
        return
    path = _homicide_seed_path()
    with _HOMICIDE_JSON_LOCK:
        data = _load_homicide_seed(path)
        norm_url = _normalize_url(url)
        victim_key = _normalize_seed_text(victim)
        address_key = _normalize_seed_text(address)
        for h in data:
            if _normalize_url(str(h.get("url") or "")) == norm_url:
                logger.info(
                    "[apd-news] homicide append skipped: duplicate url %s", url
                )
                return
            if str(h.get("date") or "") != str(date):
                continue
            h_victim = _normalize_seed_text(h.get("victim"))
            if _seed_victim_is_known(victim_key) and h_victim == victim_key:
                logger.info(
                    "[apd-news] homicide append skipped: same date+victim "
                    "(%s, %s)", date, victim,
                )
                return
            h_address = _normalize_seed_text(h.get("address"))
            if (address_key and _seed_address_is_specific(address_key)
                    and h_address == address_key
                    and not (_seed_victim_is_known(victim_key)
                             and _seed_victim_is_known(h_victim))):
                logger.info(
                    "[apd-news] homicide append skipped: same date+address "
                    "(%s, %s)", date, address,
                )
                return
        n = max((h.get("n", 0) for h in data), default=0) + 1
        entry = {"n": n, "date": date, "address": address,
                 "victim": victim, "summary": summary, "url": url}
        if lat is not None:
            entry["lat"] = lat
        if lon is not None:
            entry["lon"] = lon
        data.append(entry)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(data, f, indent=4)
            os.replace(tmp, path)
        except OSError as exc:
            raise HomicideSeedError(f"homicide seed at {path!r} is unwritable: {exc}") from exc
        logger.info("[apd-news] homicide #%d appended to JSON: %s", n, summary[:80])


def _apd_parse_rss(xml_text: str) -> list[dict]:
    """Parse Google News RSS feed; return list of {title, link, source_url, pub_ts}."""
    items: list[dict] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.warning("[apd-news] RSS parse error: %s", exc)
        return []
    channel = root.find("channel")
    if channel is None:
        return []
    seen: set[str] = set()
    for item in channel.findall("item"):
        title_el = item.find("title")
        link_el  = item.find("link")
        if title_el is None or link_el is None:
            continue
        title      = (title_el.text or "").strip()
        link       = (link_el.text or "").strip()
        source_el  = item.find("source")
        source_url = source_el.get("url", "") if source_el is not None else ""
        pub_ts: float | None = None
        pub_el = item.find("pubDate")
        if pub_el is not None and pub_el.text:
            try:
                parsed = _email_utils.parsedate_tz(pub_el.text.strip())
                if parsed:
                    pub_ts = float(_email_utils.mktime_tz(parsed))
            except Exception:
                pass
        if title and link and link not in seen:
            seen.add(link)
            items.append({
                "title":      title,
                "link":       link,
                "source_url": source_url,
                "pub_ts":     pub_ts,
            })
    return items


def _resolve_article_url(
    source_url: str,
    title: str,
    gnews_link: str,
    google_cse_api_key: str,
    google_cse_id: str,
) -> str:
    """
    Try to resolve the real article URL via the source site's RSS feed.
    Falls back to Google Custom Search API then to a browser-accessible
    Google News /articles/ URL.
    """
    from urllib.parse import urlparse as _urlparse

    # Strip "- Publisher Name" suffix that Google News appends to titles
    clean  = title.rsplit(" - ", 1)[0].lower().strip()
    domain = re.sub(r"^www\.", "", _urlparse(source_url).netloc)
    rss_url = _APD_SOURCE_RSS.get(domain)

    # Tier 1: source site RSS feed
    if rss_url and len(clean) > 20:
        try:
            req      = urllib.request.Request(rss_url, headers={"User-Agent": "BattleBuddy/2.0"})
            xml_text = urllib.request.urlopen(req, timeout=10).read().decode("utf-8", errors="replace")
            root     = ET.fromstring(xml_text)
            ch       = root.find("channel")
            if ch is not None:
                for item in ch.findall("item"):
                    t_el = item.find("title")
                    l_el = item.find("link")
                    if t_el is None or l_el is None:
                        continue
                    if clean[:40] in (t_el.text or "").lower():
                        real_url = (l_el.text or "").strip()
                        if real_url:
                            logger.debug("[apd-news] resolved via source RSS: %s", real_url)
                            return real_url
        except Exception as exc:
            logger.debug("[apd-news] source RSS lookup failed (%s): %s", domain, exc)

    # Tier 2: Google Custom Search API
    if google_cse_api_key and google_cse_id:
        query_title = title.rsplit(" - ", 1)[0]
        from urllib.parse import urlparse as _up2
        src_domain  = re.sub(r"^www\.", "", _up2(source_url).netloc) if source_url else ""
        site_filter = f"site:{src_domain} " if src_domain else ""
        cse_params  = urllib.parse.urlencode({
            "key": google_cse_api_key,
            "cx":  google_cse_id,
            "q":   f'{site_filter}"{query_title[:80]}"',
            "num": "1",
        })
        cse_url = f"https://www.googleapis.com/customsearch/v1?{cse_params}"
        try:
            cse_req  = urllib.request.Request(cse_url, headers={"User-Agent": "BattleBuddy/2.0"})
            cse_resp = urllib.request.urlopen(cse_req, timeout=10).read().decode("utf-8")
            items    = json.loads(cse_resp).get("items", [])
            if items:
                cse_link = items[0].get("link", "")
                if cse_link.startswith("http"):
                    logger.debug("[apd-news] resolved via Google CSE: %s", cse_link)
                    return cse_link
        except Exception as exc:
            logger.debug("[apd-news] Google CSE lookup failed: %s", exc)

    # Fallback: /rss/articles/ → /articles/ (browser-accessible)
    return re.sub(r"[?&]oc=\d+", "", gnews_link.replace("/rss/articles/", "/articles/")).rstrip("?&")


def _pi_fetch(url: str, pi_fetch_url: str, pi_fetch_token: str, referer: str = "") -> dict:
    """Fetch a URL via the Pi5 fetch agent (residential IP, browser headers).

    Returns a dict with keys ``url``, ``address``, ``summary``, ``text`` on
    success, or ``{}`` if the agent is unavailable.
    """
    if not (pi_fetch_url and pi_fetch_token):
        return {}
    payload = json.dumps({"url": url, "referer": referer}).encode()
    req = urllib.request.Request(
        f"{pi_fetch_url}/fetch",
        data=payload,
        headers={
            "Authorization": f"Bearer {pi_fetch_token}",
            "Content-Type":  "application/json",
        },
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        data = json.loads(resp.read().decode("utf-8"))
        if data.get("status") != 200:
            return {}
        raw_text = data.get("text", "")
        # Strip HTML tags and normalize whitespace
        text = re.sub(r"<[^>]+>", " ", raw_text)
        text = re.sub(r"\s+", " ", text).strip()
        # Also strip JSON-like structured data fragments that leak from Google News
        text = re.sub(r'"[A-Z]{2,4}"\s*,\s*true\s*,\s*\[[^\]]*\]', " ", text)
        text = re.sub(r'"[A-Z][a-z]+\d*"\s*:\s*\d+', " ", text)
        text = re.sub(r'"[a-z_]+"\s*:\s*"[^"]*"', " ", text)
        text = re.sub(r"\s+", " ", text).strip()

        addr_m = re.search(
            r"(\d{1,6}(?:\s+block\s+of)?\s+[A-Z][a-zA-Z0-9 ,.'-]+(?:Street|St|Avenue|Ave|"
            r"Drive|Dr|Road|Rd|Lane|Ln|Boulevard|Blvd|Way|Court|Ct|Circle|Cir|"
            r"Parkway|Pkwy|Highway|Hwy|Loop|Trail|Trl|Pass|Place|Pl|"
            r"Cove|Path|Run|Row|Terrace|Terr|Center|Ctr|Plaza|Square|Sq|"
            r"Bridge|Brg|Expressway|Expy|Freeway|Fwy|Turnpike|Tpke|"
            r"Bend|Creek|Crossing|Xing|Hollow|Landing|Manor|Meadow|"
            r"Orchard|Pine|Point|Ridge|Spring|Trace|Valley|View|Vista)"
            r"(?:\s+(?:NW|NE|SW|SE|N|S|E|W))?)",
            text,
        )
        address = addr_m.group(1).strip() if addr_m else None

        # Try to extract body from "Case Number" pattern (APD format)
        body_m = re.search(r"Case Number[:\s]+(.*?)(?:Tips|Contact|Crime Stoppers)", text, re.DOTALL)
        if body_m:
            summary = body_m.group(0)[:400].strip()
        elif len(text) > 500:
            # Skip first 200 chars (often nav/header junk), take next 400
            summary = text[200:600].strip()
        else:
            summary = text[:400].strip()

        return {
            "url":     data.get("final_url", url),
            "address": address,
            "summary": summary,
            "text":    text,
        }
    except Exception as exc:
        logger.debug("[pi-fetch] %s failed: %s", url[:60], exc)
        return {}


def _apd_fetch_article(
    url: str,
    pi_fetch_url: str,
    pi_fetch_token: str,
) -> dict:
    """Fetch a news article URL, extract address and description.

    Tries the Pi5 residential-IP fetch agent first; falls back to direct fetch.
    Returns a dict with optional keys ``url``, ``address``, ``summary``.
    """
    # Try residential Pi fetch first (bypasses datacenter IP blocks)
    pi_result = _pi_fetch(url, pi_fetch_url, pi_fetch_token)
    if pi_result:
        # If we got an address from the fetch agent, return immediately
        if pi_result.get("address"):
            return pi_result
        # If we got text but no address, try extracting address from the
        # raw text again (the fetch agent may return clean text that our
        # regex can match on a second pass with different patterns)
        text = pi_result.get("text", "")
        if text:
            # Try alternate address patterns in the text
            # Look for addresses in APD press release format
            import re as _re
            addr_m2 = _re.search(
                r"(\d{1,6}(?:\s+block\s+of)?\s+[A-Z][a-zA-Z0-9 ,.'-]+(?:Street|St|Avenue|Ave|Drive|Dr|"
                r"Road|Rd|Lane|Ln|Boulevard|Blvd|Way|Court|Ct|Circle|Cir|Parkway|Pkwy|Highway|Hwy|"
                r"Loop|Trail|Trl|Pass|Crossing|Xing|Place|Pl|Cove|Path|Run|Row|Terrace|Terr|"
                r"Center|Ctr|Plaza|Square|Sq|Bridge|Brg|Expressway|Expy|Freeway|Fwy|"
                r"Turnpike|Tpke|Bend|Creek|Hollow|Landing|Manor|Meadow|Orchard|Pine|"
                r"Point|Ridge|Spring|Trace|Valley|View|Vista)"
                r"(?:\s+(?:NW|NE|SW|SE|N|S|E|W))?)",
                text,
            )
            if addr_m2:
                pi_result["address"] = addr_m2.group(1).strip()
                return pi_result
        # If we have a summary but no address, still use the pi result
        # (better than failing on direct fetch which is always blocked)
        if pi_result.get("summary"):
            return pi_result
        # Pi fetch returned something but it's empty/useless, fall through
    # Fallback: direct fetch from VPS (usually blocked, kept as last resort)

    # Fallback: direct fetch from VPS
    try:
        req  = urllib.request.Request(
            url,
            headers={"User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )},
        )
        resp      = urllib.request.urlopen(req, timeout=15)
        final_url = resp.url
        html      = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        logger.warning("[apd-news] article fetch failed %s: %s", url, exc)
        return {}

    # Strip tags for text extraction
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)

    addr_m = re.search(
        r"(\d{1,6}(?:\s+block\s+of)?\s+[A-Z][a-zA-Z0-9 ,.'-]+(?:Street|St|Avenue|Ave|Drive|Dr|"
        r"Road|Rd|Lane|Ln|Boulevard|Blvd|Way|Court|Ct|Circle|Cir|Parkway|Pkwy|Highway|Hwy|"
        r"Loop|Trail|Trl|Pass|Crossing|Xing|Place|Pl|"
        r"Cove|Path|Run|Row|Terrace|Terr|Center|Ctr|Plaza|Square|Sq|"
        r"Bridge|Brg|Expressway|Expy|Freeway|Fwy|Turnpike|Tpke|"
        r"Bend|Creek|Hollow|Landing|Manor|Meadow|Orchard|Pine|"
        r"Point|Ridge|Spring|Trace|Valley|View|Vista)"
        r"(?:\s+(?:NW|NE|SW|SE|N|S|E|W))?)",
        text,
    )
    address = addr_m.group(1).strip() if addr_m else None

    # Try APD press release format first
    body_m = re.search(r"Case Number[:\s]+(.*?)(?:Tips|Contact|Crime Stoppers)", text, re.DOTALL)
    if body_m:
        summary = body_m.group(0)[:400].strip()
    elif len(text) > 500:
        # Skip first 200 chars (often nav/header), take next 400
        summary = text[200:600].strip()
    else:
        summary = text[:400].strip()

    return {"url": final_url, "address": address, "summary": summary}


def _article_itype_from_title(title: str) -> str:
    """Determine the incident type (itype) from a news article headline."""
    t = title.lower()

    if "homicide" in t or "murder" in t:
        # Filter false positives: historical articles, wrong-year, non-Austin
        false_positive_patterns = [
            r"\b(19|20)\d{2}\b",           # year references (1980, 2023, etc.)
            r"\bcold\s*case\b",             # cold case
            r"\bhistorical\b",               # historical
            r"\bsolve[sd]?\b",               # "solved", "solves" (past cases)
            r"\bidentified\b",               # "identified" (often cold cases)
            r"\bofficer.{0,20}(shot|killed)", # officer-involved shooting
            r"\bindict",                      # indictment (legal, not new homicide)
        ]
        is_false_positive = any(re.search(p, t) for p in false_positive_patterns)

        # Also check for explicit 2026 references (good signal)
        is_current = bool(re.search(r"\b2026\b", t))

        if not is_false_positive or is_current:
            return "HOMICIDE"
        # Fall through to other classifications for false positives

    if "fatal" in t and any(w in t for w in ("crash", "accident", "hit", "pedestrian", "collision")):
        return "FATAL CRASH"
    if "shooting" in t or " shot" in t:
        return "SHOOTING"
    if "stab" in t:
        return "STABBING"
    if "robbery" in t or "aggravated assault" in t:
        return "WEAPONS"
    if "crash" in t or "collision" in t or "pedestrian" in t:
        return "CRASH/COLLISION"
    return "SHOOTING"


def _match_article_to_incident(
    title: str,
    article_itype: str,
    article_ts: float,
    db_path: str,
) -> tuple[int | None, float]:
    """Try to match a news article to a recent radio-detected incident.

    Searches incidents from the 48-hour window preceding the article.
    Returns ``(incident_id, score)`` or ``(None, 0)``.
    """
    compat       = _NEWS_ITYPE_COMPAT.get(article_itype, {article_itype})
    placeholders = ",".join("?" * len(compat))
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        f"SELECT id, itype, description, location, ts_start FROM incidents "
        f"WHERE ts_start >= ? AND ts_start <= ? "
        f"AND itype IN ({placeholders}) "
        f"AND description NOT LIKE '%APD Press Release%' "
        f"ORDER BY ts_start DESC LIMIT 20",
        [article_ts - 48 * 3600, article_ts + 3600, *compat],
    ).fetchall()
    conn.close()
    if not rows:
        return None, 0

    title_lower = title.lower()
    highways    = set(re.findall(r"\b(?:i-?|ih-?|hwy\s*|fm\s*|us-?|sh-?|tx-?)\d+\b", title_lower))
    streets     = set(re.findall(
        r"[a-z]+ (?:street|st|avenue|ave|drive|dr|road|rd|lane|ln|boulevard|blvd"
        r"|way|parkway|pkwy|highway|loop|trail|pass)\b",
        title_lower,
    ))
    words = {
        w for w in re.findall(r"[a-z0-9]+", title_lower)
        if len(w) > 3 and w not in _ARTICLE_STOP_WORDS
    }
    location_tokens = highways | streets
    best_id, best_score = rows[0][0], 0.5

    for inc_id, itype, desc, location, _ts_start in rows:
        score    = 0.5
        if itype == article_itype:
            score += 0.5
        combined = ((desc or "") + " " + (location or "")).lower()
        for token in location_tokens:
            if token in combined:
                score += 2.0
        for w in words:
            if re.search(r"\b" + re.escape(w) + r"\b", combined):
                score += 0.3
        if score > best_score:
            best_score = score
            best_id    = inc_id

    # Single candidate: accept it (itype already filtered)
    if len(rows) == 1:
        return rows[0][0], max(best_score, 1.0)
    return (best_id, best_score) if best_score >= 1.0 else (None, 0)


def _prior_article_work(db_path: str, url: str) -> tuple[bool, int]:
    """Return ``(already_recorded, incident_id)`` for an article in the DB.

    ``already_recorded`` is True when a previous cycle got far enough to
    commit this article's work; ``incident_id`` is the incident it is recorded
    against (0 when the record carries no incident, e.g. an orphaned link row).

    Both durable markers an interrupted article can leave behind are checked:
    the ``incident_articles`` row, and ``incidents.article_url`` (written by the
    same helper, so it exists even if the link row never landed).

    This is the *recovery* lookup, not the primary idempotency guard: the guard
    is ``apd_article_identity``, which is keyed by the stable RSS link and is
    consulted first (see the ledger section below). It is still needed for the
    two windows the ledger cannot answer by itself — an article processed before
    the ledger existed, and a claim whose insert landed but whose ledger commit
    did not. In both cases the caller adopts the found work instead of repeating
    it, so a second incident, a second link and a second alert are never created.
    """
    if not url:
        return False, 0
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT incident_id FROM incident_articles WHERE url=? ORDER BY id LIMIT 1",
            (url,),
        ).fetchone()
        if row is not None:
            return True, int(row[0] or 0)
        row = conn.execute(
            "SELECT id FROM incidents WHERE article_url=? ORDER BY id LIMIT 1",
            (url,),
        ).fetchone()
        if row is not None and row[0]:
            return True, int(row[0])
    finally:
        conn.close()
    return False, 0


# ---------------------------------------------------------------------------
# Durable article identity ledger
# ---------------------------------------------------------------------------
# Keyed by the stable Google News RSS link (``article['link']``), which does not
# change for the life of a press release. The *resolved* article URL is not
# stable: the source-RSS tier, the Google CSE tier and the Google News
# /articles/ fallback can each hand back a different URL on a later cycle (feed
# rotation, CSE reshuffle, a tier that has since started failing), so a guard
# keyed on the resolved URL silently misses and the retry inserts a second
# incident, a second article link, a second alert, a second Talk post and a
# second seed entry for the same press release.
#
# The ledger records the identity -> (resolved URL, incident, seed) association
# before the first side effect, and is read by the RSS link the feed actually
# gives us. ``apd_seen`` keeps its own, different contract: it is still written
# only *after* an article's outcome is known, so a failure before the ledger is
# written leaves nothing recorded and the article is retried from scratch.

_IDENTITY_CLAIMED = "claimed"
_IDENTITY_COMMITTED = "committed"

_IDENTITY_DDL = """
    CREATE TABLE IF NOT EXISTS apd_article_identity (
        rss_link     TEXT PRIMARY KEY,
        resolved_url TEXT NOT NULL DEFAULT '',
        source       TEXT NOT NULL DEFAULT 'apd_pr',
        itype        TEXT NOT NULL DEFAULT '',
        address      TEXT NOT NULL DEFAULT '',
        lat          REAL,
        lon          REAL,
        incident_id  INTEGER,
        state        TEXT NOT NULL DEFAULT 'claimed',
        first_ts     REAL,
        updated_ts   REAL
    );
    CREATE INDEX IF NOT EXISTS idx_apd_article_identity_incident
        ON apd_article_identity(incident_id)
        WHERE incident_id IS NOT NULL;
"""

_IDENTITY_COLUMNS = (
    "rss_link", "resolved_url", "source", "itype", "address",
    "lat", "lon", "incident_id", "state", "first_ts", "updated_ts",
)

# apd_seen (schema.sql:225) is created here too, not only by schema.sql, so a
# fresh database that never ran the schema bootstrap does not crash the news
# poller's first cycle with "no such table: apd_seen".
_SEEN_DDL = """
    CREATE TABLE IF NOT EXISTS apd_seen (
        url TEXT PRIMARY KEY,
        ts  REAL NOT NULL
    );
"""


def _identity_is_recorded(identity: dict | None) -> bool:
    """True when the ledger says this article's outcome is already durable.

    A committed row is the authoritative answer even when it carries no incident
    id: that is the recorded form of an article whose incident could not be
    determined (an orphaned link row), and re-processing it would duplicate the
    link.
    """
    if not identity:
        return False
    return identity.get("state") == _IDENTITY_COMMITTED or bool(identity.get("incident_id"))


def _lookup_article_identity(db_path: str, rss_link: str) -> dict | None:
    """Return the ledger row for *rss_link*, or None when it is not recorded.

    Read-only, and the one lookup that decides whether an article has been
    processed before: it needs no network, so a retry of a fully processed
    article costs a single indexed query.
    """
    if not rss_link:
        return None
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            f"SELECT {', '.join(_IDENTITY_COLUMNS)} FROM apd_article_identity "
            f"WHERE rss_link=?",
            (rss_link,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return dict(zip(_IDENTITY_COLUMNS, row))


def _claim_article_identity(
    db_path: str,
    *,
    rss_link: str,
    resolved_url: str,
    source: str,
    itype: str,
    address: str = "",
    lat: float | None = None,
    lon: float | None = None,
    ts: float | None = None,
) -> tuple[dict, bool]:
    """Record the article's identity association; return ``(row, claimed_now)``.

    ``INSERT OR IGNORE`` on the primary key makes the claim idempotent and safe
    against a concurrent poller: the row that ends up in the table is returned
    as-is. ``claimed_now`` is True only when this call created the row, so a
    caller can tell "I am the first attempt" from "an earlier attempt already
    claimed this article and may have got as far as its insert".

    The recorded values (resolved URL, itype, address, coordinates) are the
    association for this press release and are deliberately not overwritten by a
    later attempt: the first URL the work was recorded with is the one the
    incident, the link row and the seed entry all carry.
    """
    now = time.time() if ts is None else ts
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO apd_article_identity "
            "(rss_link, resolved_url, source, itype, address, lat, lon, "
            " state, first_ts, updated_ts) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rss_link, resolved_url or "", source or "", itype or "",
             address or "", lat, lon, _IDENTITY_CLAIMED, now, now),
        )
        claimed_now = cur.rowcount == 1
        row = conn.execute(
            f"SELECT {', '.join(_IDENTITY_COLUMNS)} FROM apd_article_identity "
            f"WHERE rss_link=?",
            (rss_link,),
        ).fetchone()
        conn.commit()
    finally:
        conn.close()
    return dict(zip(_IDENTITY_COLUMNS, row)), claimed_now


def _commit_article_identity(
    db_path: str,
    rss_link: str,
    incident_id: int | None,
) -> dict:
    """Mark the article's outcome durable and return the committed row.

    Called once the incident and the article link are both stored, so from here
    on a retry takes the recorded path. The commit is its own statement: if the
    process dies between the link insert and this update, the still-claimed row
    plus the link row is enough for the retry to adopt the work instead of
    repeating it (see the recovery branch in ``_process_apd_article``).
    """
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE apd_article_identity SET incident_id=?, state=?, updated_ts=? "
            "WHERE rss_link=?",
            (incident_id or None, _IDENTITY_COMMITTED, time.time(), rss_link),
        )
        conn.commit()
        row = conn.execute(
            f"SELECT {', '.join(_IDENTITY_COLUMNS)} FROM apd_article_identity "
            f"WHERE rss_link=?",
            (rss_link,),
        ).fetchone()
    finally:
        conn.close()
    return dict(zip(_IDENTITY_COLUMNS, row))


def _resume_recorded_seed_append(identity: dict, article: dict) -> None:
    """Complete the one side effect a recorded article can still be missing.

    A recorded article never re-inserts an incident or link, never re-alerts and
    never re-posts, so an interrupted seed append is the only outcome left to
    finish. It is keyed by the resolved URL recorded in the ledger — not by the
    URL this attempt happens to resolve — so a retry completes the original
    entry instead of adding a second one for the same press release. The append
    itself dedupes on that URL, so repeating it is free.

    Everything it needs is in the ledger, so no resolver call, article fetch or
    geocode is required to finish the interrupted write.
    """
    if (identity.get("itype") or "") != "HOMICIDE":
        return
    resolved_url = identity.get("resolved_url") or ""
    if not resolved_url:
        return
    ts = article.get("pub_ts") or time.time()
    _append_homicide_json(
        inc_id=int(identity.get("incident_id") or 0),
        date=datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d'),
        address=identity.get("address") or "",
        victim="",
        summary=article.get("title", "").rsplit(" - ", 1)[0],
        url=resolved_url,
        lat=identity.get("lat"),
        lon=identity.get("lon"),
    )


def _store_article_link(
    incident_id: int | None,
    ts: float,
    headline: str,
    url: str,
    source: str,
    snippet: str,
    score: float,
    db_path: str,
) -> None:
    """Insert a row into incident_articles and update incidents.article_url."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO incident_articles "
        "(incident_id, ts, headline, url, source, snippet, match_score) "
        "VALUES (?,?,?,?,?,?,?)",
        (incident_id, ts, headline, url, source, (snippet or "")[:300], score),
    )
    if incident_id:
        conn.execute(
            "UPDATE incidents SET article_url=? WHERE id=? AND article_url IS NULL",
            (url, incident_id),
        )
    conn.commit()
    conn.close()


def _post_to_talk(
    message: str,
    room_tokens: list[str],
    talk_base: str,
    talk_user: str,
    talk_pass: str,
    log_tag: str = "apd-news",
) -> None:
    """Post *message* to each Talk room token in *room_tokens*."""
    payload = json.dumps({"message": message}).encode()
    creds   = base64.b64encode(f"{talk_user}:{talk_pass}".encode()).decode()
    headers = {
        "Authorization":  f"Basic {creds}",
        "OCS-APIRequest": "true",
        "Content-Type":   "application/json",
    }
    if not talk_base:
        logger.warning("[%s] Talk post skipped: TALK_BASE missing", log_tag)
        return
    for room in room_tokens:
        if not room:
            logger.warning("[%s] Talk post skipped: room token missing", log_tag)
            continue
        req = urllib.request.Request(
            f"{talk_base}/chat/{room}",
            data=payload,
            headers=headers,
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=10)
        except Exception as exc:
            logger.warning("[%s] Talk post failed: %s", log_tag, exc)


# ---------------------------------------------------------------------------
# BasePoller subclass
# ---------------------------------------------------------------------------

class APDNewsFetchError(RuntimeError):
    """Raised when one or more news feeds fail to fetch in a single cycle.

    Both feeds are always attempted so a single upstream outage cannot starve
    the other feed of a cycle. Whatever succeeded is processed and committed
    first, then this aggregate is raised so BasePoller records the failure and
    backs off instead of reporting a clean cycle.

    Attributes
    ----------
    errors : tuple[tuple[str, BaseException], ...]
        ``(feed_name, exception)`` pairs for every feed that failed, in the
        order they were attempted.
    """

    def __init__(self, errors: list[tuple[str, BaseException]]) -> None:
        self.errors: tuple[tuple[str, BaseException], ...] = tuple(errors)
        detail = "; ".join(f"{name}: {exc}" for name, exc in self.errors)
        super().__init__(
            f"{len(self.errors)} news feed(s) failed this cycle: {detail}"
        )


class APDNewsArticleError(RuntimeError):
    """Raised when one or more new articles could not be processed this cycle.

    Articles are only recorded in ``apd_seen`` after their processing outcome
    is safely handled, so a failure here leaves the affected URLs unseen and
    the next cycle retries exactly those articles. The aggregate is raised
    after the whole feed has been attempted (and every article that did
    succeed has been committed) so BasePoller records the cycle as failed and
    backs off instead of reporting a clean cycle over silently dropped
    articles.

    Attributes
    ----------
    errors : tuple[tuple[str, BaseException], ...]
        ``(article_url, exception)`` pairs for every article that failed.
    """

    def __init__(self, errors: list[tuple[str, BaseException]]) -> None:
        self.errors: tuple[tuple[str, BaseException], ...] = tuple(errors)
        detail = "; ".join(f"{url}: {exc}" for url, exc in self.errors)
        super().__init__(
            f"{len(self.errors)} article(s) failed processing and stay unseen "
            f"for retry: {detail}"
        )


def _mark_seen(db_path: str, urls: list[str]) -> None:
    """Record *urls* in ``apd_seen`` once their outcome is safely handled.

    Called only after an article has been processed or deliberately skipped, so
    a crash or raised error earlier in the cycle leaves the article unseen and
    the next cycle picks it up again. Never called with an empty list.
    """
    if not urls:
        return
    conn = sqlite3.connect(db_path)
    try:
        conn.executemany(
            "INSERT OR IGNORE INTO apd_seen (url, ts) VALUES (?,?)",
            [(url, time.time()) for url in urls],
        )
        conn.commit()
    finally:
        conn.close()


def _select_unseen(db_path: str, articles: list[dict]) -> list[dict]:
    """Return the parsed articles whose ``link`` is not in ``apd_seen``.

    Read-only: articles are marked seen by :func:`_mark_seen` after their
    outcome is known, never before processing starts.
    """
    conn = sqlite3.connect(db_path)
    try:
        existing = {row[0] for row in conn.execute("SELECT url FROM apd_seen")}
    finally:
        conn.close()
    return [a for a in articles if a.get("link") not in existing]


class APDNewsPoller(BasePoller):
    """Poll Google News RSS for APD press releases every 5 minutes.

    State is held entirely in instance variables — no module-level mutable
    globals — so multiple instances can coexist safely (useful in tests).

    Instance variables
    ------------------
    _lock : threading.Lock
        Guards the ``apd_seen`` DB dedup set shared between the APD sub-poll
        and the traffic sub-poll within a single run() call.
    _schema_db_path : str | None
        DB path whose identity ledger has already been created by this
        instance, so ``ensure_schema`` runs once per database, not per cycle.
    """

    NAME: str     = "apd_news"
    INTERVAL: float = APD_NEWS_INTERVAL

    def __init__(self) -> None:
        super().__init__(interval=int(self.INTERVAL))
        self._lock = threading.Lock()
        self._schema_db_path: str | None = None
        # Startup visibility: which seed file is wired in and how many entries
        # it holds. A seed load failure is logged as a warning and does not
        # raise — the per-cycle HomicideSeedError behaviour is unchanged.
        try:
            _seed_path = _homicide_seed_path()
            _seed_entries = len(_load_homicide_seed(_seed_path))
        except HomicideSeedError as exc:
            logger.warning("[apd-news] startup: homicide seed not loaded: %s", exc)
        else:
            logger.info(
                "[apd-news] started: interval=%ss seed=%s entries=%d",
                int(self.INTERVAL), _seed_path, _seed_entries,
            )

    @staticmethod
    def ensure_schema(db_path: str) -> None:
        """Create the durable identity ledger and the apd_seen dedup set.

        Migration-safe by construction: two idempotent ``CREATE TABLE IF NOT
        EXISTS`` statements (plus the ledger index) on the poller's own path,
        so an existing production database gains the tables on its next cycle
        — no ALTER, no schema rewrite, and not one existing row touched. The
        same DDL is in schema.sql, so a fresh database built from the schema
        is identical.
        """
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(_IDENTITY_DDL)
            conn.executescript(_SEEN_DDL)
            conn.commit()
        finally:
            conn.close()

    def diagnostics(self) -> str:
        """Return a human-readable status string for health checks and tests."""
        return f"APDNewsPoller(interval={self.interval}s)"

    # ------------------------------------------------------------------
    # BasePoller interface
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Perform one full poll cycle: APD press releases + traffic fatalities.

        Each feed is polled independently and both are always attempted, so a
        failing feed cannot stop the other one from being processed. Failures
        are collected and re-raised together as APDNewsFetchError after both
        feeds have run, which lets BasePoller see the cycle as failed (and
        back off) rather than silently reporting success.
        """
        # Lazy imports — avoids circular dependency at module load time
        from modules.config import (  # noqa: PLC0415
            DB_PATH,
            GOOGLE_CSE_API_KEY,
            GOOGLE_CSE_ID,
            PI_FETCH_TOKEN,
            PI_FETCH_URL,
            TALK_BASE,
            TALK_PASS,
            TALK_ROOMS,
            TALK_USER,
        )
        from modules.geocoding import _geocode_address  # noqa: PLC0415
        from modules.incident_engine import _atak_post_marker  # noqa: PLC0415

        feed_errors: list[tuple[str, BaseException]] = []

        # ---- APD press release sub-poll ----------------------------------
        try:
            self._poll_apd_press_releases(
                db_path=DB_PATH,
                talk_base=TALK_BASE,
                talk_user=TALK_USER,
                talk_pass=TALK_PASS,
                talk_rooms=TALK_ROOMS,
                google_cse_api_key=GOOGLE_CSE_API_KEY,
                google_cse_id=GOOGLE_CSE_ID,
                pi_fetch_url=PI_FETCH_URL,
                pi_fetch_token=PI_FETCH_TOKEN,
                geocode_fn=_geocode_address,
                atak_post_fn=_atak_post_marker,
            )
        except Exception as exc:
            logger.warning("[apd-news] sub-poll failed: %s", exc)
            feed_errors.append(("apd-news", exc))

        # ---- Traffic fatality news sub-poll ------------------------------
        try:
            self._poll_traffic_news(
                db_path=DB_PATH,
                google_cse_api_key=GOOGLE_CSE_API_KEY,
                google_cse_id=GOOGLE_CSE_ID,
                pi_fetch_url=PI_FETCH_URL,
                pi_fetch_token=PI_FETCH_TOKEN,
                geocode_fn=_geocode_address,
            )
        except Exception as exc:
            logger.warning("[traffic-news] sub-poll failed: %s", exc)
            feed_errors.append(("traffic-news", exc))

        if feed_errors:
            raise APDNewsFetchError(feed_errors)

    # ------------------------------------------------------------------
    # Private sub-pollers
    # ------------------------------------------------------------------

    def _poll_apd_press_releases(
        self,
        *,
        db_path: str,
        talk_base: str,
        talk_user: str,
        talk_pass: str,
        talk_rooms: dict,
        google_cse_api_key: str,
        google_cse_id: str,
        pi_fetch_url: str,
        pi_fetch_token: str,
        geocode_fn,
        atak_post_fn,
    ) -> None:
        """Fetch and process APD press release articles from Google News RSS.

        Raises on fetch failure, and on :class:`APDNewsArticleError` when any
        new article failed processing; run() aggregates either so the traffic
        sub-poll still runs before the cycle is reported as failed. Articles
        are marked seen only after their outcome is handled, so every URL
        reported in the aggregate is retried by the next cycle.
        """
        try:
            req = urllib.request.Request(
                APD_NEWS_URL,
                headers={
                    "User-Agent": "BattleBuddy/2.0",
                    "Accept":     "application/rss+xml, application/xml, text/xml",
                },
            )
            xml_text = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="replace")
        except Exception as exc:
            logger.warning("[apd-news] fetch error: %s", exc)
            raise

        articles = _apd_parse_rss(xml_text)

        # Migration-safe schema guard: the identity ledger is created here (once
        # per database) instead of requiring a manual migration, so the retry
        # contract below is available on an existing deployment from its very
        # first cycle after the upgrade.
        if self._schema_db_path != db_path:
            self.ensure_schema(db_path)
            self._schema_db_path = db_path

        # Dedup against DB — persistent across restarts. Read-only: an article
        # is written to apd_seen by _mark_seen() *after* its outcome is known,
        # so a failure below leaves it unseen and the next cycle retries it.
        with self._lock:
            new_articles = _select_unseen(db_path, articles)

        handled: list[str] = []
        failures: list[tuple[str, BaseException]] = []
        for article in new_articles:
            link = article["link"]
            try:
                self._process_apd_article(
                    article,
                    db_path=db_path,
                    talk_base=talk_base,
                    talk_user=talk_user,
                    talk_pass=talk_pass,
                    talk_rooms=talk_rooms,
                    google_cse_api_key=google_cse_api_key,
                    google_cse_id=google_cse_id,
                    pi_fetch_url=pi_fetch_url,
                    pi_fetch_token=pi_fetch_token,
                    geocode_fn=geocode_fn,
                    atak_post_fn=atak_post_fn,
                )
            except HomicideSeedError:
                # Deployment fault, not a per-article problem: every remaining
                # article would fail identically. Commit what was already
                # handled, then let it fail the cycle without marking the rest.
                with self._lock:
                    _mark_seen(db_path, handled)
                raise
            except Exception as exc:
                # Deliberately NOT marked seen: the article keeps its place in
                # the next cycle's unseen set so nothing is lost.
                logger.warning(
                    "[apd-news] FAILED (stays unseen, retried next cycle): %s — %s",
                    link, exc,
                )
                failures.append((link, exc))
                continue
            handled.append(link)

        with self._lock:
            _mark_seen(db_path, handled)

        if failures:
            raise APDNewsArticleError(failures)

    def _process_apd_article(
        self,
        article: dict,
        *,
        db_path: str,
        talk_base: str,
        talk_user: str,
        talk_pass: str,
        talk_rooms: dict,
        google_cse_api_key: str,
        google_cse_id: str,
        pi_fetch_url: str,
        pi_fetch_token: str,
        geocode_fn,
        atak_post_fn,
    ) -> None:
        """Process one unseen press-release article.

        Returns normally when the article's outcome is decided — either it was
        linked/created as an incident, or it was deliberately skipped (headline
        keyword filter, missing or stale pubDate). Both outcomes are "handled"
        and the caller records the article in apd_seen. Any exception means the
        outcome is *not* known, so the caller leaves the article unseen.

        Processing is idempotent by the *stable* RSS link: the identity ledger
        (see :func:`_claim_article_identity`) is keyed by ``article['link']`` and
        written before the first side effect, so a retry whose resolver returns a
        different URL still finds the incident, the link and the seed entry of
        the interrupted attempt. It then inserts nothing, alerts nobody, posts
        nothing, and only re-attempts the URL-deduped seed append.
        """
        # Lazy import — avoids circular dependency
        from modules.pollers import send_dm_alert  # noqa: PLC0415

        title_lower = article["title"].lower()
        if not any(kw in title_lower for kw in _APD_HEADLINE_KW):
            logger.info("[news] SKIP apd_pr (headline): %s", article["title"])
            return

        rss_link = article["link"]

        # Fast path for an article this poller already recorded. The ledger is
        # keyed by the RSS link, so this finds the work even when the resolver
        # would now return a different URL — and it needs no network at all.
        identity = _lookup_article_identity(db_path, rss_link)
        if _identity_is_recorded(identity):
            logger.info(
                "[apd-news] IDEMPOTENT: '%s' already recorded (incident %s) — "
                "skipping re-insert, re-alert and re-post",
                article["title"], identity.get("incident_id") or "?",
            )
            _resume_recorded_seed_append(identity, article)
            return

        logger.info("[apd-news] NEW: %s", article["title"])
        url    = _resolve_article_url(
            article.get("source_url", ""), article["title"], article["link"],
            google_cse_api_key, google_cse_id,
        )
        detail  = _apd_fetch_article(url, pi_fetch_url, pi_fetch_token)
        address = detail.get("address")
        summary = detail.get("summary", article["title"])

        # Fallback: extract address from article title when fetch fails
        if not address:
            import re as _t_re
            _SUFFIX = (
                r"Street|St|Avenue|Ave|Drive|Dr|Road|Rd|Lane|Ln|Boulevard|Blvd|Way|"
                r"Court|Ct|Circle|Cir|Parkway|Pkwy|Highway|Hwy|Loop|Trail|Trl|Pass|"
                r"Place|Pl|Cove|Path|Run|Row|Terrace|Terr|Center|Ctr|Plaza|Square|Sq|"
                r"Bridge|Brg|Bend|Creek|Hollow|Landing|Manor|Meadow|Orchard|Pine|"
                r"Point|Ridge|Spring|Trace|Valley|View|Vista|Expressway|Expy|Freeway|Fwy|"
                r"Turnpike|Tpke"
            )
            # Pass 1: address with street number (e.g., "8201 Tuscany Way")
            _t_addr = _t_re.search(
                r"(\d{1,6}(?:\s+block\s+of)?\s+[A-Z][a-zA-Z0-9 ,.'-]*?(?:" + _SUFFIX + r"))"
                r"(?:\s+(?:NW|NE|SW|SE|N|S|E|W))?\b",
                article["title"],
            )
            # Pass 2: street name without number (e.g., "on Tuscany Way")
            if not _t_addr:
                _t_addr = _t_re.search(
                    r"(?:on|at|near|in|of)\s+"
                    r"((?:[A-Z][a-z]*\s+){0,3}[A-Z][a-zA-Z0-9 ,.'-]*?(?:" + _SUFFIX + r"))"
                    r"(?:\s+(?:NW|NE|SW|SE|N|S|E|W))?\b",
                    article["title"],
                )
            if _t_addr:
                address = _t_addr.group(1).strip().rstrip(" -.,;")
                if "," not in address and "Austin" not in address:
                    address = address + ", Austin, TX"

        lat: float | None = None
        lon: float | None = None
        if address:
            coords = geocode_fn(address)
            if coords:
                lat, lon = coords

        itype  = _article_itype_from_title(article["title"])
        pub_ts = article.get("pub_ts")

        if not pub_ts:
            logger.info("[news] SKIP apd_pr (no pub_ts): %s", article["title"])
            return
        age = time.time() - pub_ts
        if age > _ARTICLE_MAX_AGE_SECS:
            logger.info("[news] SKIP apd_pr (stale %.1fh): %s", age / 3600, article["title"])
            return

        ts   = pub_ts
        desc = f"[APD Press Release] {article['title']}. {summary[:200]}"

        # Rollout fallback: an article processed *before* this ledger existed has
        # no identity row, so its recorded work is found by the URL that attempt
        # resolved. Adopt it into the ledger rather than inserting it a second
        # time, which also gives those articles the stable identity from here on.
        already_recorded, prior_inc_id = _prior_article_work(db_path, url)
        if already_recorded:
            _claim_article_identity(
                db_path,
                rss_link=rss_link,
                resolved_url=url,
                source="apd_pr",
                itype=itype,
                address=address or "",
                lat=lat,
                lon=lon,
                ts=ts,
            )
            identity = _commit_article_identity(db_path, rss_link, prior_inc_id or None)
            logger.info(
                "[apd-news] IDEMPOTENT: '%s' already recorded (incident %s) — "
                "adopted into the identity ledger, skipping re-insert and re-alert",
                article["title"], prior_inc_id or "?",
            )
            _resume_recorded_seed_append(identity, article)
            return

        # Claim the identity *before* the first side effect. From here on the
        # article is durably identified by its RSS link, so an interruption in
        # the middle of the insert is recognisable on the retry.
        identity, claimed_now = _claim_article_identity(
            db_path,
            rss_link=rss_link,
            resolved_url=url,
            source="apd_pr",
            itype=itype,
            address=address or "",
            lat=lat,
            lon=lon,
            ts=ts,
        )
        if _identity_is_recorded(identity):
            # Committed between the lookup above and this claim.
            _resume_recorded_seed_append(identity, article)
            return

        # The ledger's URL is this article's identity: on a retry of a claim an
        # earlier attempt left behind, the first URL the work was recorded with
        # wins, so a resolver that now returns something different can never
        # fork one press release into two incidents / two seed entries.
        url = identity.get("resolved_url") or url

        if not claimed_now:
            # An earlier attempt claimed this article and died before its outcome
            # was committed. Its insert may still have landed (the link row and
            # the incident both carry the recorded URL), so adopt that work
            # instead of inserting a second one — and commit the outcome, so the
            # next cycle is a plain no-op.
            found, inc_id = _prior_article_work(db_path, url)
            if found:
                identity = _commit_article_identity(db_path, rss_link, inc_id or None)
                logger.info(
                    "[apd-news] IDEMPOTENT: '%s' insert found for the claimed "
                    "identity (incident %s) — adopted, skipping re-insert and re-alert",
                    article["title"], inc_id or "?",
                )
                _resume_recorded_seed_append(identity, article)
                return

        matched_id, match_score = _match_article_to_incident(
            article["title"], itype, ts, db_path
        )

        if matched_id:
            # Article matches a radio incident — link and notify
            _store_article_link(
                matched_id, ts, article["title"], url,
                "apd_pr", summary[:300], match_score, db_path,
            )
            _commit_article_identity(db_path, rss_link, matched_id)
            if itype == "HOMICIDE":
                _append_homicide_json(
                    inc_id=matched_id,
                    date=datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d'),
                    address=address or "",
                    victim="",
                    summary=article["title"].rsplit(" - ", 1)[0],
                    url=url,
                    lat=lat,
                    lon=lon,
                )
            logger.info(
                "[apd-news] LINKED: '%s' → incident %s (score=%.1f)",
                article["title"], matched_id, match_score,
            )
            loc_str = f" @ {address}" if address else ""
            msg = (
                f"\U0001f4f0 [PRESS COVERAGE] Radio incident #{matched_id} now in the news\n"
                f"\U0001f4f0 {article['title']}\n"
                f"\U0001f517 {url}\n"
                f"\U0001f4cd{loc_str}"
            )
            _post_to_talk(
                msg,
                [talk_rooms["apd"], talk_rooms["incidents"]],
                talk_base, talk_user, talk_pass,
                log_tag="apd-news",
            )
        else:
            # No radio match — create a new incident from the press release
            conn = sqlite3.connect(db_path)
            cur  = conn.execute(
                "INSERT INTO incidents "
                "(ts_start, ts_updated, itype, description, agencies, "
                "tgids, location, lat, lon, article_url, status) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,'active')",
                (ts, ts, itype, desc, '["APD"]', "[]", address, lat, lon, url),
            )
            inc_id = cur.lastrowid
            conn.commit()
            conn.close()

            _store_article_link(inc_id, ts, article["title"], url, "apd_pr",
                                summary[:300], 0.0, db_path)

            # Outcome is durable from here: the identity now points at the
            # incident, so a later retry (even one that resolves a different
            # URL) re-runs nothing below and only finishes the seed append.
            _commit_article_identity(db_path, rss_link, inc_id)

            if itype == "HOMICIDE":
                _append_homicide_json(
                    inc_id=inc_id,
                    date=datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d'),
                    address=address or "",
                    victim="",
                    summary=article["title"].rsplit(" - ", 1)[0],
                    url=url,
                    lat=lat,
                    lon=lon,
                )

            loc_str = f" @ {address}" if address else ""
            msg = (
                f"\U0001f6a8 [APD PRESS RELEASE] {article['title']}\n"
                f"\U0001f517 {url}\n"
                f"\U0001f4cd{loc_str}\n"
                f"{summary[:300]}"
            )
            _post_to_talk(
                msg,
                [talk_rooms["apd"], talk_rooms["incidents"]],
                talk_base, talk_user, talk_pass,
                log_tag="apd-news",
            )
            threading.Thread(
                target=send_dm_alert,
                args=(itype, desc, address, "APD", "APD"),
                daemon=True,
            ).start()

            if lat is not None and lon is not None:
                threading.Thread(
                    target=atak_post_fn,
                    args=(inc_id, lat, lon, itype, address, desc),
                    daemon=True,
                ).start()

    def _poll_traffic_news(
        self,
        *,
        db_path: str,
        google_cse_api_key: str,
        google_cse_id: str,
        pi_fetch_url: str,
        pi_fetch_token: str,
        geocode_fn,
    ) -> None:
        """Fetch Austin traffic fatality news and link to existing radio incidents.

        Raises on fetch failure, and on :class:`APDNewsArticleError` when any
        new article failed processing; run() aggregates either so the
        press-release sub-poll still runs before the cycle is reported as
        failed. Same seen-set contract as the press-release sub-poll: mark
        seen only after the outcome is handled, so a failure is retried.
        """
        try:
            treq = urllib.request.Request(
                TRAFFIC_NEWS_URL,
                headers={
                    "User-Agent": "BattleBuddy/2.0",
                    "Accept":     "application/rss+xml, application/xml, text/xml",
                },
            )
            txml_text = urllib.request.urlopen(treq, timeout=15).read().decode("utf-8", errors="replace")
        except Exception as exc:
            logger.warning("[traffic-news] fetch error: %s", exc)
            raise

        tarticles = _apd_parse_rss(txml_text)

        # Read-only dedup; _mark_seen() runs after each outcome is handled.
        with self._lock:
            t_new = _select_unseen(db_path, tarticles)

        t_handled: list[str] = []
        t_failures: list[tuple[str, BaseException]] = []
        for ta in t_new:
            link = ta["link"]
            try:
                self._process_traffic_article(
                    ta,
                    db_path=db_path,
                    google_cse_api_key=google_cse_api_key,
                    google_cse_id=google_cse_id,
                    pi_fetch_url=pi_fetch_url,
                    pi_fetch_token=pi_fetch_token,
                    geocode_fn=geocode_fn,
                )
            except Exception as exc:
                logger.warning(
                    "[traffic-news] FAILED (stays unseen, retried next cycle): %s — %s",
                    link, exc,
                )
                t_failures.append((link, exc))
                continue
            t_handled.append(link)

        with self._lock:
            _mark_seen(db_path, t_handled)

        if t_failures:
            raise APDNewsArticleError(t_failures)

    def _process_traffic_article(
        self,
        ta: dict,
        *,
        db_path: str,
        google_cse_api_key: str,
        google_cse_id: str,
        pi_fetch_url: str,
        pi_fetch_token: str,
        geocode_fn,
    ) -> None:
        """Link one unseen traffic-fatality article to a radio incident.

        Returns normally when the outcome is decided — linked to a matching
        incident, or deliberately skipped (no fatality keyword, missing or
        stale pubDate, no matching radio incident). Any exception means the
        outcome is unknown, so the caller leaves the article unseen.
        """
        ttitle = ta["title"].lower()
        if not any(kw in ttitle for kw in ("fatal", "killed", "pedestrian", "hit-and-run", "deadly")):
            logger.info("[news] SKIP traffic-news (headline): %s", ta["title"])
            return

        turl      = _resolve_article_url(
            ta.get("source_url", ""), ta["title"], ta["link"],
            google_cse_api_key, google_cse_id,
        )
        art_itype = (
            "FATAL CRASH"
            if any(w in ttitle for w in ("fatal", "killed", "dead", "deadly"))
            else "CRASH/COLLISION"
        )
        tts = ta.get("pub_ts")
        if not tts:
            logger.info("[news] SKIP traffic-news (no pub_ts): %s", ta["title"])
            return
        age = time.time() - tts
        if age > _ARTICLE_MAX_AGE_SECS:
            logger.info("[news] SKIP traffic-news (stale %.1fh): %s", age / 3600, ta["title"])
            return

        t_inc_id, t_score = _match_article_to_incident(ta["title"], art_itype, tts, db_path)
        if not t_inc_id:
            logger.info("[news] SKIP traffic-news (no radio match): %s", ta["title"])
            return

        t_detail  = _apd_fetch_article(turl, pi_fetch_url, pi_fetch_token)
        t_snippet = t_detail.get("summary", "")
        t_address = t_detail.get("address")

        if t_address:
            t_coords = geocode_fn(t_address)
            if t_coords:
                conn_ta = sqlite3.connect(db_path)
                conn_ta.execute(
                    "UPDATE incidents SET location=?, lat=?, lon=? "
                    "WHERE id=? AND (location IS NULL OR location='')",
                    (t_address, t_coords[0], t_coords[1], t_inc_id),
                )
                conn_ta.commit()
                conn_ta.close()

        _store_article_link(t_inc_id, tts, ta["title"], turl,
                            "traffic-news", t_snippet, t_score, db_path)
        logger.info(
            "[traffic-news] LINKED: '%s' → incident %s (score=%.1f)%s",
            ta["title"], t_inc_id, t_score,
            f" addr={t_address}" if t_address else "",
        )
