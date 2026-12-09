#!/usr/bin/env python3
"""
scripts/scout_race_week.py
--------------------------------------------------------------------------------
honda.cat — Race-Week High-Frequency Live Coverage Engine

Monitors active `raceWeekSpotlights` entries in `scripts/sources_config.json`
during race weeks (pre-race, qualifying day, race day, post-race):
  - Zero-cost `--check-active` mode (stdlib only) so CI short-circuits when no
    race week spotlight is active.
  - Stage 0 (Zero-LLM): polls circuit official result pages (all sessions:
    practice, qualifying, hourly interim, final overall & class sheets),
    official event pages, official X timelines, and Yahoo! Realtime X search.
  - Stage 1 (Gemini 3.8 Flash + Google Search): triages genuine updates,
    prevents duplicates, and emits a structured race-week brief JSON for
    `generate_articles.py --mode race_week`.
--------------------------------------------------------------------------------
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    from dotenv import load_dotenv

    load_dotenv()
    load_dotenv(Path.home() / ".env")
except ImportError:
    pass

ROOT_DIR = SCRIPT_DIR.parent
SOURCES_CONFIG_PATH = SCRIPT_DIR / "sources_config.json"
STATE_JSON_PATH = ROOT_DIR / "src" / "data" / "race_week_state.json"
ARTICLES_DIR = ROOT_DIR / "src" / "data" / "articles"

JST = dt.timezone(dt.timedelta(hours=9))
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

SESSION_PRIORITY = {
    "final_overall": 5,
    "final_class": 4,
    "interim_hourly": 3,
    "qualifying": 2,
    "practice": 1,
    "other": 0,
}

RACE_WEEK_TRIAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "shouldPublish",
        "rejectionReason",
        "updateKey",
        "updateType",
        "headlineJa",
        "headlineEn",
        "featuredCat",
        "summaryAngleJa",
        "officialSourceUrls",
        "selectedTweetIds",
        "verifiedFactsDossier",
    ],
    "properties": {
        "shouldPublish": {"type": "boolean"},
        "rejectionReason": {"type": "string"},
        "updateKey": {
            "type": "string",
            "description": "Stable unique kebab-case key for this update e.g. 2026-12-12-hsr8h-qualifying-flash",
        },
        "updateType": {
            "type": "string",
            "enum": [
                "final_results_flash",
                "race_progress_flash",
                "qualifying_flash",
                "pre_race_buzz",
                "paddock_sns_flash",
            ],
        },
        "headlineJa": {"type": "string"},
        "headlineEn": {"type": "string"},
        "featuredCat": {"type": "string", "enum": ["suzuka", "naomi"]},
        "summaryAngleJa": {"type": "string"},
        "officialSourceUrls": {"type": "array", "items": {"type": "string"}},
        "selectedTweetIds": {"type": "array", "items": {"type": "string"}},
        "verifiedFactsDossier": {"type": "string"},
    },
}


def now_jst() -> dt.datetime:
    return dt.datetime.now(JST)


def load_spotlights() -> list[dict[str, Any]]:
    if not SOURCES_CONFIG_PATH.exists():
        return []
    cfg = json.loads(SOURCES_CONFIG_PATH.read_text(encoding="utf-8"))
    return cfg.get("raceWeekSpotlights") or []


def get_active_spotlights(
    ref_date: dt.date,
    spotlight_id: str | None = None,
    include_inactive_on_id: bool = False,
) -> list[dict[str, Any]]:
    spotlights = load_spotlights()
    if spotlight_id:
        matches = [s for s in spotlights if s.get("id") == spotlight_id]
        if include_inactive_on_id:
            return matches
        spotlights = matches

    active: list[dict[str, Any]] = []
    for sp in spotlights:
        try:
            start_d = dt.date.fromisoformat(str(sp["activeFrom"])[:10])
            end_d = dt.date.fromisoformat(str(sp["activeUntil"])[:10])
        except Exception:
            continue
        if start_d <= ref_date <= end_d:
            active.append(sp)
    return active


def resolve_phase(spotlight: dict[str, Any], ref_date: dt.date) -> str:
    try:
        qual_d = dt.date.fromisoformat(str(spotlight.get("qualifyingDate") or spotlight.get("raceDate"))[:10])
        race_d = dt.date.fromisoformat(str(spotlight.get("raceDate") or qual_d.isoformat())[:10])
    except Exception:
        return "race_day"

    if ref_date < qual_d:
        return "pre_race"
    if qual_d <= ref_date < race_d:
        return "qualifying_day"
    if ref_date == race_d:
        return "race_day"
    return "post_race"


def load_state() -> dict[str, Any]:
    if not STATE_JSON_PATH.exists():
        return {"version": "1.0", "lastScoutedAt": None, "spotlights": {}}
    try:
        data = json.loads(STATE_JSON_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid state JSON")
        data.setdefault("version", "1.0")
        data.setdefault("lastScoutedAt", None)
        data.setdefault("spotlights", {})
        return data
    except Exception:
        return {"version": "1.0", "lastScoutedAt": None, "spotlights": {}}


def save_state(state: dict[str, Any]) -> None:
    STATE_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_JSON_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _get_spotlight_state(state: dict[str, Any], spotlight_id: str) -> dict[str, Any]:
    spots = state.setdefault("spotlights", {})
    sp_state = spots.setdefault(
        spotlight_id,
        {
            "seenResultPdfs": [],
            "seenTweetIds": [],
            "seenOfficialHashes": {},
            "dailyPublishedCount": {},
            "lastPublishedAt": None,
            "publishedUpdates": [],
        },
    )
    sp_state.setdefault("seenResultPdfs", [])
    sp_state.setdefault("seenTweetIds", [])
    sp_state.setdefault("seenOfficialHashes", {})
    sp_state.setdefault("dailyPublishedCount", {})
    sp_state.setdefault("lastPublishedAt", None)
    sp_state.setdefault("publishedUpdates", [])
    return sp_state


def _fetch_text_clean(url: str, timeout: int = 12) -> str:
    import circuit_results_fetcher  # noqa: E402

    _, raw_html = circuit_results_fetcher._fetch_html(url, timeout=timeout)
    cleaned = re.sub(r"<script\b[^>]*>.*?</script>", " ", raw_html, flags=re.S | re.I)
    cleaned = re.sub(r"<style\b[^>]*>.*?</style>", " ", cleaned, flags=re.S | re.I)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(re.sub(r"\s+", " ", cleaned)).strip()
    return cleaned


def _search_yahoo_realtime_all(query: str, max_entries: int = 12) -> list[dict[str, Any]]:
    """Query Yahoo! Realtime Search without mtype=image so both text and photo posts are captured."""
    import urllib.parse
    import x_photo_finder  # noqa: E402

    q = urllib.parse.quote(query)
    url = f"https://search.yahoo.co.jp/realtime/search?p={q}"
    raw_html = ""
    try:
        import requests  # type: ignore

        resp = requests.get(
            url,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "ja,en-US;q=0.9,en;q=0.8"},
            timeout=12,
        )
        if resp.status_code == 200:
            raw_html = resp.text
    except ImportError:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "ja,en-US;q=0.9,en;q=0.8"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw_html = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return []

    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', raw_html)
    if not m:
        return []
    try:
        nd = json.loads(m.group(1))
    except Exception:
        return []

    entries = (
        nd.get("props", {})
        .get("pageProps", {})
        .get("pageData", {})
        .get("timeline", {})
        .get("entry", [])
    )
    if not isinstance(entries, list):
        return []

    results: list[dict[str, Any]] = []
    for e in entries[:max_entries]:
        tid = str(e.get("id") or "").strip()
        sn = str(e.get("screenName") or "").strip()
        name = str(e.get("name") or sn).strip()
        if not tid or not sn or not tid.isdigit() or e.get("possiblySensitive"):
            continue
        raw_text = x_photo_finder._clean_tweet_text(e.get("displayText") or e.get("displayTextBody") or "")
        if x_photo_finder._is_noise_post(raw_text, sn, name):
            continue
        results.append({"id": tid, "screenName": sn})
    return results


def verify_race_week_tweet(status_id: str) -> dict[str, Any] | None:
    """Verify a candidate tweet via syndication API (supports both photo and text-only posts)."""
    import x_photo_finder  # noqa: E402

    sid = str(status_id or "").strip()
    if not sid.isdigit():
        return None

    url = f"https://cdn.syndication.twimg.com/tweet-result?id={sid}&lang=ja&token=x"
    sdata: dict[str, Any] | None = None

    for attempt in range(3):
        try:
            time.sleep(0.25 * (attempt + 1))
            try:
                import requests  # type: ignore

                resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=10)
                if resp.status_code in (404, 410):
                    return None
                if resp.status_code == 429:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if resp.status_code != 200:
                    continue
                sdata = resp.json()
                break
            except ImportError:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if resp.status != 200:
                        continue
                    sdata = json.loads(resp.read().decode("utf-8"))
                    break
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                return None
            if exc.code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            return None
        except Exception:
            if attempt == 2:
                return None

    if not sdata or not isinstance(sdata, dict):
        return None

    user = sdata.get("user")
    raw_text = sdata.get("text")
    if not isinstance(user, dict) or not raw_text:
        return None

    screen_name = str(user.get("screen_name") or "").strip()
    account_name = str(user.get("name") or screen_name).strip()
    cleaned_text = x_photo_finder._clean_tweet_text(raw_text)
    if not screen_name or x_photo_finder._is_noise_post(cleaned_text, screen_name, account_name):
        return None

    low_blob = f"{cleaned_text} {screen_name} {account_name}".lower()
    has_4w = any(kw.lower() in low_blob for kw in x_photo_finder.FOUR_WHEEL_EXCLUSION_KEYWORDS)
    has_2w = any(
        kw in low_blob
        for kw in ("hsr", "ミニバイク", "8耐", "8時間耐久", "バイク", "二輪", "grom", "sp50", "sp100", "sf100", "st125")
    )
    if has_4w and not has_2w:
        return None

    media_urls: list[str] = []
    for p in sdata.get("photos", []) or []:
        u = p.get("url") if isinstance(p, dict) else None
        if u and u.startswith("https://pbs.twimg.com/") and u not in media_urls:
            media_urls.append(u)
    if not media_urls:
        for m in sdata.get("mediaDetails", []) or []:
            if isinstance(m, dict) and m.get("type") == "photo":
                u = m.get("media_url_https") or m.get("media_url")
                if u and u.startswith("https://pbs.twimg.com/") and u not in media_urls:
                    media_urls.append(u)

    created_raw = str(sdata.get("created_at") or "")
    pub_date = created_raw[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", created_raw) else dt.date.today().isoformat()

    return {
        "statusId": str(sdata.get("id_str") or sid),
        "screenName": screen_name,
        "accountName": account_name,
        "url": f"https://x.com/{screen_name}",
        "postUrl": f"https://x.com/{screen_name}/status/{sdata.get('id_str') or sid}",
        "publishedDate": pub_date,
        "rawText": cleaned_text,
        "mediaUrls": media_urls[:4],
        "likesCount": int(sdata.get("favorite_count") or 0),
        "rtCount": int(sdata.get("conversation_count") or 0),
    }


def _select_priority_pdfs(new_pdfs: list[dict[str, Any]], max_pdfs: int = 4) -> list[dict[str, Any]]:
    """Select up to `max_pdfs` most informative unseen PDFs (finals > latest hourly > qualifying > practice)."""
    if len(new_pdfs) <= max_pdfs:
        return sorted(new_pdfs, key=lambda p: SESSION_PRIORITY.get(p.get("sessionType", "other"), 0), reverse=True)

    finals = [p for p in new_pdfs if p.get("sessionType") in ("final_overall", "final_class")]
    interims = [p for p in new_pdfs if p.get("sessionType") == "interim_hourly"]
    quals = [p for p in new_pdfs if p.get("sessionType") == "qualifying"]
    others = [p for p in new_pdfs if p.get("sessionType") not in ("final_overall", "final_class", "interim_hourly", "qualifying")]

    def _hour_num(item: dict[str, Any]) -> int:
        m = re.search(r"(\d+)\s*時間", str(item.get("label") or ""))
        return int(m.group(1)) if m else 0

    interims.sort(key=_hour_num, reverse=True)
    ordered = finals + interims[:2] + quals + others
    # Fill remaining slots from remaining interims if space permits
    for item in interims[2:]:
        if len(ordered) >= max_pdfs:
            break
        if item not in ordered:
            ordered.append(item)
    return ordered[:max_pdfs]


def _is_tweet_relevant_to_spotlight(tweet: dict[str, Any], spotlight: dict[str, Any]) -> bool:
    official_handles = {h.lstrip("@").lower() for h in (spotlight.get("xHandles") or [])}
    if tweet.get("screenName", "").lower() in official_handles:
        return True

    text_low = str(tweet.get("rawText") or "").lower()
    tokens = [
        str(spotlight.get("shortTagJa") or "").lower(),
        "hsr",
        "8時間耐久",
        "8耐",
        "ドリームsunday",
        "j・trip",
        "j-trip",
        "jtrip",
        "ミニバイク",
        "sp50",
        "sp100",
        "sf100",
        "st125",
    ]
    return any(tok and tok in text_low for tok in tokens)


def collect_race_week_signals(
    spotlight: dict[str, Any],
    sp_state: dict[str, Any],
    ref_date: dt.date,
) -> dict[str, Any]:
    """Stage 0: Collect unseen official PDFs, official web diffs, and verified X posts."""
    import circuit_results_fetcher  # noqa: E402
    import x_photo_finder  # noqa: E402

    seen_pdfs = set(sp_state.get("seenResultPdfs") or [])
    seen_tweets = set(str(x) for x in (sp_state.get("seenTweetIds") or []))
    seen_hashes = dict(sp_state.get("seenOfficialHashes") or {})

    # 1. Official result PDFs (ms-event.net)
    all_sessions: list[dict[str, Any]] = []
    result_url = str(spotlight.get("resultPageUrl") or "").strip()
    if result_url:
        try:
            all_sessions = circuit_results_fetcher.fetch_ms_event_all_sessions(
                result_url=result_url,
                match_dates=spotlight.get("matchDates") or [],
                match_keywords=spotlight.get("matchKeywords") or [],
            )
        except Exception as exc:
            print(f"   ⚠️ ms-event fetch failed: {exc}")

    new_pdfs = [s for s in all_sessions if s.get("url") and s["url"] not in seen_pdfs]

    # 2. Official event web pages
    changed_pages: list[dict[str, str]] = []
    latest_hashes: dict[str, str] = {}
    for page_url in spotlight.get("eventPageUrls") or []:
        try:
            txt = _fetch_text_clean(page_url, timeout=12)
            if not txt:
                continue
            digest = hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16]
            latest_hashes[page_url] = digest
            if seen_hashes.get(page_url) != digest:
                changed_pages.append(
                    {
                        "url": page_url,
                        "hash": digest,
                        "excerpt": txt[:1800],
                    }
                )
        except Exception as exc:
            print(f"   ⚠️ Event page fetch skipped for {page_url}: {exc}")

    # 3. X timelines + Yahoo! Realtime Search (prioritizing #HSR8耐 and other priorityHashtags)
    active_from = dt.date.fromisoformat(str(spotlight["activeFrom"])[:10])
    cutoff_date = active_from - dt.timedelta(days=7)
    priority_tags = [
        str(h).lstrip("#").lower()
        for h in (spotlight.get("priorityHashtags") or [spotlight.get("shortTagJa") or ""])
        if str(h).strip()
    ]

    candidate_ids: list[str] = []
    seen_cand_ids: set[str] = set()

    def _push_candidate(sid_raw: Any) -> None:
        sid = str(sid_raw or "").strip()
        if sid and sid not in seen_tweets and sid not in seen_cand_ids:
            seen_cand_ids.add(sid)
            candidate_ids.append(sid)

    for query in spotlight.get("xSearchQueries") or []:
        is_priority_q = any(pt in query.lower() for pt in priority_tags)
        max_hits = 25 if is_priority_q else 12
        try:
            hits_all = _search_yahoo_realtime_all(query, max_entries=max_hits)
            hits_img = x_photo_finder._search_yahoo_realtime(query, max_entries=max_hits) if (is_priority_q or not hits_all) else []
            for h in hits_all + hits_img:
                _push_candidate(h.get("id") or h.get("status_id"))
        except Exception as exc:
            print(f"   ⚠️ Yahoo realtime skipped for `{query}`: {exc}")

    for handle in spotlight.get("xHandles") or []:
        try:
            timeline = x_photo_finder.fetch_syndication_timeline(handle)
            for tw in timeline[:8]:
                _push_candidate(tw.get("id"))
        except Exception as exc:
            print(f"   ⚠️ X timeline skipped for @{handle}: {exc}")

    verified_tweets: list[dict[str, Any]] = []
    inspected_tweet_ids: list[str] = []
    for sid in candidate_ids[:36]:
        inspected_tweet_ids.append(sid)
        tw = verify_race_week_tweet(sid)
        if not tw:
            continue
        pub_s = str(tw.get("publishedDate") or "")[:10]
        try:
            if pub_s and dt.date.fromisoformat(pub_s) < cutoff_date:
                continue
        except Exception:
            pass
        if not _is_tweet_relevant_to_spotlight(tw, spotlight):
            continue
        raw_low = str(tw.get("rawText") or "").lower()
        tw["matchesPriorityHashtag"] = any(pt in raw_low for pt in priority_tags)
        verified_tweets.append(tw)

    verified_tweets.sort(
        key=lambda t: (
            1 if t.get("matchesPriorityHashtag") else 0,
            1 if t.get("mediaUrls") else 0,
            t.get("publishedDate", ""),
            t.get("likesCount", 0),
        ),
        reverse=True,
    )

    return {
        "newPdfs": new_pdfs,
        "changedPages": changed_pages,
        "latestHashes": latest_hashes,
        "verifiedTweets": verified_tweets,
        "inspectedTweetIds": inspected_tweet_ids,
    }


def _load_recent_race_week_articles(spotlight: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not ARTICLES_DIR.exists():
        return items
    sched_id = spotlight.get("scheduleEventId")
    short_tag = str(spotlight.get("shortTagJa") or "").lower()
    for path in sorted(ARTICLES_DIR.glob("*.json"), reverse=True)[:30]:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        match = False
        if sched_id and sched_id in (doc.get("scheduleEventIds") or []):
            match = True
        elif short_tag and short_tag in json.dumps(doc.get("tags") or [], ensure_ascii=False).lower():
            match = True
        elif "hsr" in str(doc.get("slug") or "").lower() and doc.get("publishedAt", "") >= str(spotlight.get("activeFrom") or ""):
            match = True
        if match:
            items.append(
                {
                    "id": doc.get("id"),
                    "publishedAt": doc.get("publishedAt"),
                    "titleJa": (doc.get("locales") or {}).get("ja", {}).get("title"),
                    "updateType": (doc.get("breakingMeta") or {}).get("eventType"),
                }
            )
    return items


def triage_race_week_update(
    spotlight: dict[str, Any],
    sp_state: dict[str, Any],
    signals: dict[str, Any],
    pdf_transcriptions: list[str],
    selected_pdfs: list[dict[str, Any]],
    phase: str,
    today_str: str,
    manual_hint: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Stage 1: Run Gemini 3.8 Flash + Google Search to decide whether & how to publish a live update."""
    from google import genai  # noqa: E402

    client = genai.Client()
    recent_articles = _load_recent_race_week_articles(spotlight)
    published_updates = (sp_state.get("publishedUpdates") or [])[:15]
    has_pdf_results = bool(selected_pdfs and pdf_transcriptions)

    hint_block = (
        f"MANUAL PRIORITY HINT FROM EDITOR:\n{manual_hint}\n\n"
        if manual_hint
        else ""
    )

    priority_hashtags_str = ", ".join(spotlight.get("priorityHashtags") or [f"#{spotlight.get('shortTagJa', 'HSR8耐')}"])
    prompt = (
        f"Today's date is {today_str} (JST). Current Race-Week Phase: `{phase}`.\n"
        f"Target Spotlight Event: {spotlight['titleJa']} ({spotlight['titleEn']})\n"
        f"Circuit: {spotlight['circuitJa']}\n"
        f"Qualifying Date: {spotlight.get('qualifyingDate')} | Race Date: {spotlight.get('raceDate')}\n"
        f"Priority Monitored Hashtags: {priority_hashtags_str}\n\n"
        f"{hint_block}"
        "You are the Race-Week Live Desk Chief for `honda.cat`.\n"
        "Decide whether the newly collected official timing PDFs, official web changes, and/or real-time X posts warrant publishing a new race-week article right now.\n\n"
        "DECISION & QUALITY RULES:\n"
        "1. OFFICIAL RESULT PDFs ALWAYS PUBLISH: If `NEW OFFICIAL RESULT PDFs` are provided below, set `shouldPublish: true` (unless the exact same session was already covered in `ALREADY PUBLISHED UPDATES`), preserve ALL exact class names, rider/team names, machine models, lap counts, total times, gaps, and best laps in `verifiedFactsDossier`, and pick:\n"
        "   - `final_results_flash` + `featuredCat: 'suzuka'` if `final_overall` or `final_class` is present.\n"
        "   - `race_progress_flash` + `featuredCat: 'naomi'` if `interim_hourly` (1時間〜7時間経過) is present.\n"
        "   - `qualifying_flash` + `featuredCat: 'suzuka'` if `qualifying` or `practice` is present.\n"
        f"2. SNS / PRE-RACE / PADDOCK UPDATES (NO NEW PDFs): Actively prioritize entrant, team, and paddock posts carrying {priority_hashtags_str} (`matchesPriorityHashtag: true`). Set `shouldPublish: true` ONLY if the new X posts or official web updates contain genuinely new, concrete race-week news (e.g., team entry/machine prep announcements, sponsor booth info, weather/track conditions, live paddock reports, qualifying/race action) NOT already covered in `ALREADY PUBLISHED UPDATES`. Avoid trivial filler or duplicate angles. Pick `pre_race_buzz` or `paddock_sns_flash` and `featuredCat: 'naomi'` (or `'suzuka'` for circuit overview).\n"
        "3. ZERO HALLUCINATION: Use ONLY facts confirmed in the PDF transcriptions, official pages, verified X posts, or Google Search official results. Cite exact `selectedTweetIds` from `VERIFIED NEW X POSTS`.\n"
        f"4. UNIQUE KEY: `updateKey` must be descriptive kebab-case (e.g. `{today_str}-hsr8h-qualifying-flash`) and NOT match any existing key in `ALREADY PUBLISHED UPDATES`.\n\n"
        f"ALREADY PUBLISHED UPDATES (STATE):\n{json.dumps(published_updates, ensure_ascii=False, indent=2)}\n\n"
        f"RECENT PUBLISHED ARTICLES ON SITE:\n{json.dumps(recent_articles, ensure_ascii=False, indent=2)}\n\n"
        f"NEW OFFICIAL RESULT PDFs ({len(selected_pdfs)}):\n{json.dumps(selected_pdfs, ensure_ascii=False, indent=2)}\n\n"
        f"EXTRACTED OFFICIAL PDF TRANSCRIPTIONS:\n{chr(10).join(pdf_transcriptions) or '(None yet)'}\n\n"
        f"OFFICIAL EVENT PAGE CHANGES ({len(signals.get('changedPages') or [])}):\n{json.dumps(signals.get('changedPages') or [], ensure_ascii=False)}\n\n"
        f"VERIFIED NEW X POSTS ({len(signals.get('verifiedTweets') or [])}):\n{json.dumps(signals.get('verifiedTweets') or [], ensure_ascii=False)}"
    )

    interaction = client.interactions.create(
        model="gemini-3.8-flash",
        input=prompt,
        tools=[{"type": "google_search"}],
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": RACE_WEEK_TRIAGE_SCHEMA,
        },
    )
    decision = json.loads(interaction.output_text)

    # Deterministic override: never drop verified new official result PDFs unless already published
    existing_keys = {str(u.get("updateKey") or "").lower() for u in published_updates}
    if has_pdf_results and not decision.get("shouldPublish"):
        if str(decision.get("updateKey") or "").lower() not in existing_keys:
            decision["shouldPublish"] = True
            decision["rejectionReason"] = ""

    if force and not decision.get("shouldPublish"):
        decision["shouldPublish"] = True
        decision["rejectionReason"] = ""

    return decision


def mark_update_published(
    brief: dict[str, Any],
    article_id: str,
    today_jst_str: str,
) -> None:
    """Persist published race-week update and seen PDFs/tweets/hashes in race_week_state.json."""
    state = load_state()
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    state["lastScoutedAt"] = now_iso

    spotlight_id = str(brief.get("spotlightId") or "")
    sp_state = _get_spotlight_state(state, spotlight_id)

    seen_pdfs = set(sp_state.get("seenResultPdfs") or [])
    for p in brief.get("newPdfItems") or []:
        u = p.get("url") if isinstance(p, dict) else p
        if isinstance(u, str) and u:
            seen_pdfs.add(u)
    sp_state["seenResultPdfs"] = sorted(seen_pdfs)

    seen_tweets = set(str(x) for x in (sp_state.get("seenTweetIds") or []))
    for tid in brief.get("newTweetIds") or []:
        if tid:
            seen_tweets.add(str(tid))
    sp_state["seenTweetIds"] = sorted(seen_tweets)[-500:]

    hashes = sp_state.setdefault("seenOfficialHashes", {})
    for u, h in (brief.get("officialHashes") or {}).items():
        if u and h:
            hashes[u] = h

    daily = sp_state.setdefault("dailyPublishedCount", {})
    daily[today_jst_str] = int(daily.get(today_jst_str, 0)) + 1
    sp_state["lastPublishedAt"] = now_iso

    updates = sp_state.setdefault("publishedUpdates", [])
    updates.insert(
        0,
        {
            "updateKey": brief.get("updateKey"),
            "updateType": brief.get("updateType"),
            "headlineJa": brief.get("headlineJa"),
            "articleId": article_id,
            "publishedDate": today_jst_str,
            "publishedAt": now_iso,
            "pdfUrls": [p.get("url") for p in (brief.get("newPdfItems") or []) if isinstance(p, dict) and p.get("url")],
            "tweetIds": list(brief.get("selectedTweetIds") or []),
        },
    )
    save_state(state)
    print(f"💾 Recorded race-week update `{brief.get('updateKey')}` in {STATE_JSON_PATH}")


def _record_non_publish_seen(
    spotlight_id: str,
    inspected_tweet_ids: list[str],
    latest_hashes: dict[str, str],
) -> None:
    state = load_state()
    state["lastScoutedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
    sp_state = _get_spotlight_state(state, spotlight_id)
    seen_tweets = set(str(x) for x in (sp_state.get("seenTweetIds") or []))
    for tid in inspected_tweet_ids:
        if tid:
            seen_tweets.add(str(tid))
    sp_state["seenTweetIds"] = sorted(seen_tweets)[-500:]
    hashes = sp_state.setdefault("seenOfficialHashes", {})
    for u, h in latest_hashes.items():
        if u and h:
            hashes[u] = h
    save_state(state)


def scout_once(
    ref_date: dt.date,
    spotlight_id: str | None = None,
    manual_hint: str | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run Stage 0 + Stage 1 for active race-week spotlight(s)."""
    active_list = get_active_spotlights(
        ref_date=ref_date,
        spotlight_id=spotlight_id,
        include_inactive_on_id=bool(force and spotlight_id),
    )
    if not active_list:
        print(f"⏭️ [INACTIVE] No active raceWeekSpotlights configured for {ref_date.isoformat()} (JST).")
        return {"selected": None}

    import circuit_results_fetcher  # noqa: E402

    spotlight = active_list[0]
    sid = spotlight["id"]
    phase = resolve_phase(spotlight, ref_date)
    today_str = ref_date.isoformat()

    state = load_state()
    sp_state = _get_spotlight_state(state, sid)
    published_today = int((sp_state.get("dailyPublishedCount") or {}).get(today_str, 0))
    max_per_day = int((spotlight.get("maxArticlesPerDay") or {}).get(phase, 2))
    cooldown_min = int((spotlight.get("snsCooldownMinutes") or {}).get(phase, 180))

    print(
        f"🏁 [Race Week] Active spotlight `{sid}` | phase={phase} | "
        f"published_today={published_today}/{max_per_day}"
    )

    signals = collect_race_week_signals(spotlight, sp_state, ref_date)
    new_pdfs = signals["newPdfs"]
    changed_pages = signals["changedPages"]
    verified_tweets = signals["verifiedTweets"]
    inspected_tweet_ids = signals["inspectedTweetIds"]

    print(
        f"   📡 Stage 0 signals: {len(new_pdfs)} new PDF(s), "
        f"{len(changed_pages)} official page change(s), "
        f"{len(verified_tweets)} verified new X post(s)."
    )

    has_final_pdf = any(p.get("sessionType") in ("final_overall", "final_class") for p in new_pdfs)
    has_any_pdf = len(new_pdfs) > 0

    if not has_any_pdf:
        if not force and not manual_hint and published_today >= max_per_day:
            print(f"⏭️ [CAP] Daily cap reached ({published_today}/{max_per_day}) with no new PDF results. Skipping.")
            return {"selected": None}

        last_pub_s = sp_state.get("lastPublishedAt")
        if not force and not manual_hint and last_pub_s:
            try:
                last_pub_dt = dt.datetime.fromisoformat(last_pub_s.replace("Z", "+00:00"))
                elapsed_min = (dt.datetime.now(dt.timezone.utc) - last_pub_dt).total_seconds() / 60.0
                if elapsed_min < cooldown_min:
                    print(
                        f"⏳ [COOLDOWN] {elapsed_min:.1f}m elapsed < {cooldown_min}m cooldown for `{phase}`. Skipping."
                    )
                    return {"selected": None}
            except Exception:
                pass

        if not verified_tweets and not changed_pages and not manual_hint and not force:
            print("⏭️ [NO NEW SIGNALS] No unseen PDFs, page changes, or relevant X posts. Skipping LLM.")
            if not dry_run:
                _record_non_publish_seen(sid, inspected_tweet_ids, signals["latestHashes"])
            return {"selected": None}
    else:
        cap_limit = max_per_day + (1 if has_final_pdf else 0)
        if not force and published_today >= cap_limit:
            print(f"⏭️ [CAP] Daily cap ({published_today}/{cap_limit}) reached even with emergency override.")
            return {"selected": None}

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        if dry_run:
            print("⚠️ [DRY-RUN] GEMINI_API_KEY not set locally; Stage 0 completed cleanly.")
            return {"selected": None, "stage0": signals}
        raise RuntimeError("GEMINI_API_KEY is required for Stage 1 race-week triage.")

    from google import genai  # noqa: E402

    client = genai.Client()

    selected_pdfs = _select_priority_pdfs(new_pdfs, max_pdfs=4) if has_any_pdf else []
    pdf_transcriptions: list[str] = []
    for p in selected_pdfs:
        txt = circuit_results_fetcher._extract_or_transcribe_pdf(
            p["url"],
            f"{p.get('blockHeading', '')} | {p.get('label', '')}",
            client=client,
        )
        if txt:
            pdf_transcriptions.append(txt)

    print(f"🧠 [Stage 1] Running Gemini 3.8 Flash triage ({len(selected_pdfs)} PDF(s), {len(verified_tweets)} X post(s))...")
    decision = triage_race_week_update(
        spotlight=spotlight,
        sp_state=sp_state,
        signals=signals,
        pdf_transcriptions=pdf_transcriptions,
        selected_pdfs=selected_pdfs,
        phase=phase,
        today_str=today_str,
        manual_hint=manual_hint,
        force=force,
    )

    if not decision.get("shouldPublish"):
        print(f"⏭️ [TRIAGE SKIP] {decision.get('rejectionReason') or 'No publish-worthy update yet.'}")
        if not dry_run:
            _record_non_publish_seen(sid, inspected_tweet_ids, signals["latestHashes"])
        return {"selected": None, "decision": decision}

    selected_tids = set(str(x) for x in (decision.get("selectedTweetIds") or []))
    chosen_tweets = [t for t in verified_tweets if str(t.get("statusId")) in selected_tids] or verified_tweets[:3]

    official_urls: list[str] = []
    for u in (
        [p["url"] for p in selected_pdfs]
        + list(decision.get("officialSourceUrls") or [])
        + ([spotlight["resultPageUrl"]] if spotlight.get("resultPageUrl") else [])
        + list(spotlight.get("eventPageUrls") or [])
    ):
        if isinstance(u, str) and u and u not in official_urls:
            official_urls.append(u)

    brief = {
        "spotlightId": sid,
        "scheduleEventId": spotlight.get("scheduleEventId"),
        "category": spotlight.get("category", "kyushu"),
        "shortTagJa": spotlight.get("shortTagJa", "HSR8耐"),
        "circuitJa": spotlight.get("circuitJa", ""),
        "phase": phase,
        "updateKey": decision["updateKey"],
        "updateType": decision["updateType"],
        "headlineJa": decision["headlineJa"],
        "headlineEn": decision["headlineEn"],
        "featuredCat": decision.get("featuredCat", spotlight.get("defaultCat", "suzuka")),
        "summaryAngleJa": decision.get("summaryAngleJa", ""),
        "officialSourceUrls": official_urls,
        "verifiedFactsDossier": decision.get("verifiedFactsDossier", ""),
        "officialResultDossier": "\n\n".join(pdf_transcriptions),
        "newPdfItems": selected_pdfs,
        "newTweetIds": inspected_tweet_ids,
        "selectedTweetIds": [t["statusId"] for t in chosen_tweets],
        "verifiedSnsPosts": chosen_tweets,
        "officialHashes": signals["latestHashes"],
        "xSearchQueries": spotlight.get("xSearchQueries") or [],
        "xHandles": spotlight.get("xHandles") or [],
        "hashtags": spotlight.get("hashtags") or [],
        "detectedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
    }

    print(
        f"✅ [SELECTED] `{brief['updateKey']}` ({brief['updateType']} | cat={brief['featuredCat']}): "
        f"{brief['headlineJa']}"
    )
    return {"selected": brief, "decision": decision}


def main() -> int:
    parser = argparse.ArgumentParser(description="Race-week high-frequency live scout for honda.cat.")
    parser.add_argument("--check-active", action="store_true", help="Zero-dep check if any spotlight is active today (JST).")
    parser.add_argument("--dry-run", action="store_true", help="Run without writing state or output JSON.")
    parser.add_argument("--force", action="store_true", help="Bypass daily cap and SNS cooldown.")
    parser.add_argument("--manual-hint", type=str, default=None, help="Optional editor focus hint.")
    parser.add_argument("--spotlight-id", type=str, default=None, help="Specific spotlight ID to check.")
    parser.add_argument("--date", type=str, default=None, help="Override JST date (YYYY-MM-DD).")
    parser.add_argument("--output-json", type=str, default=None, help="Path to write selected race-week brief JSON.")
    args = parser.parse_args()

    ref_date = dt.date.fromisoformat(args.date) if args.date else now_jst().date()

    if args.check_active:
        active = get_active_spotlights(ref_date=ref_date, spotlight_id=args.spotlight_id)
        if active:
            print(f"ACTIVE={active[0]['id']}")
        else:
            print("INACTIVE")
        return 0

    res = scout_once(
        ref_date=ref_date,
        spotlight_id=args.spotlight_id,
        manual_hint=args.manual_hint,
        force=args.force,
        dry_run=args.dry_run,
    )
    selected = res.get("selected")
    if args.output_json and selected and not args.dry_run:
        out_p = Path(args.output_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(selected, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"📝 Wrote race-week brief to {out_p}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
