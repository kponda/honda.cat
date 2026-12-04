#!/usr/bin/env python3
"""
scripts/scout_breaking_news.py
--------------------------------------------------------------------------------
honda.cat — Two-Stage Breaking News Scout & Triage Engine (World + Japan)

Stage 0 (Lightweight HTTP / Syndication):
  - Fetches recent headlines from official World (MotoGP, WorldSBK, FIM, EWC,
    Catalunya, OEM racing) & Japan (MFJ, JRR, Suzuka, Motegi, Autopolis,
    SPA Naoiri, HSR Kyushu) news pages and X timelines.

Stage 1 (Gemini 3.8 Flash + Google Search Grounding):
  - Clusters signals & searches breaking 2-wheel motorsport news (last 24-72h).
  - Verifies official primary-source confirmation (`officialConfirmed`).
  - Computes Breaking Impact Score (0-100):
      eventSeverity (0-40) + entityProminence (0-30)
      + verificationStrength (0-20) + freshness (0-10)
  - Enforces deterministic gates:
      * impactScore >= threshold (default 70)
      * officialConfirmed == True and >= 1 allowed official primary URL
      * 4-wheel exclusion & deduplication against breaking_news_state.json
      * sensitivity gating: `sensitive_hold` (fatalities/critical accidents/
        legal scandals) are NEVER auto-published; instead exported for manual
        GitHub Issue review. `tribute_respectful` (retirements/farewells) are
        eligible for respectful auto-publishing.
--------------------------------------------------------------------------------
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import x_photo_finder  # noqa: E402

try:
    from dotenv import load_dotenv

    load_dotenv()
    load_dotenv(Path.home() / ".env")
except ImportError:
    pass

ROOT_DIR = SCRIPT_DIR.parent
ARTICLES_DIR = ROOT_DIR / "src" / "data" / "articles"
SOURCES_CONFIG_PATH = SCRIPT_DIR / "sources_config.json"
STATE_JSON_PATH = ROOT_DIR / "src" / "data" / "breaking_news_state.json"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

GENERIC_SERIES_ENTITIES = {
    "motogp",
    "moto2",
    "moto3",
    "worldsbk",
    "wsbk",
    "sbk",
    "ewc",
    "fim",
    "fim ewc",
    "mfj",
    "jrr",
    "jsb1000",
    "st1000",
    "st600",
    "j-gp3",
    "all-japan",
    "全日本ロードレース",
    "honda",
    "hrc",
    "ducati",
    "ducati corse",
    "yamaha",
    "suzuki",
    "kawasaki",
    "aprilia",
    "ktm",
    "japan",
    "world",
    "catalunya",
}

TWO_WHEEL_MARKERS = [
    "motogp",
    "moto2",
    "moto3",
    "worldsbk",
    "wsbk",
    "superbike",
    "worldssp",
    "wssp",
    "supersport",
    "worldwcr",
    "ewc",
    "fim",
    "mfj",
    "jsb1000",
    "st1000",
    "st600",
    "j-gp3",
    "全日本ロード",
    "鈴鹿8耐",
    "オートバイ",
    "二輪",
    "バイク",
    "ロードレース",
    "motorcycle",
    "rider",
]

TRIAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["candidates"],
    "properties": {
        "candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "canonicalEventKey",
                    "scope",
                    "category",
                    "featuredCat",
                    "eventType",
                    "primaryEntities",
                    "headlineJa",
                    "headlineEn",
                    "announcedDate",
                    "eventSeverity",
                    "entityProminence",
                    "verificationStrength",
                    "freshness",
                    "impactScore",
                    "officialConfirmed",
                    "sensitivityLevel",
                    "officialSourceUrls",
                    "xSearchQueries",
                    "xHandles",
                    "verifiedFactsDossier",
                    "rejectionReason",
                ],
                "properties": {
                    "canonicalEventKey": {
                        "type": "string",
                        "description": "Stable kebab-case event key e.g. 2026-11-marc-marquez-retirement",
                    },
                    "scope": {"type": "string", "enum": ["world", "japan"]},
                    "category": {
                        "type": "string",
                        "enum": ["motogp", "sbk", "all-japan", "kyushu", "endurance-fun", "world"],
                    },
                    "featuredCat": {"type": "string", "enum": ["marc", "suzuka", "naomi"]},
                    "eventType": {
                        "type": "string",
                        "enum": [
                            "retirement",
                            "transfer",
                            "factory_entry_exit",
                            "regulation_change",
                            "injury_comeback",
                            "circuit_major",
                            "other",
                        ],
                    },
                    "primaryEntities": {"type": "array", "items": {"type": "string"}},
                    "headlineJa": {"type": "string"},
                    "headlineEn": {"type": "string"},
                    "announcedDate": {"type": "string", "description": "YYYY-MM-DD"},
                    "eventSeverity": {"type": "integer"},
                    "entityProminence": {"type": "integer"},
                    "verificationStrength": {"type": "integer"},
                    "freshness": {"type": "integer"},
                    "impactScore": {"type": "integer"},
                    "officialConfirmed": {"type": "boolean"},
                    "sensitivityLevel": {
                        "type": "string",
                        "enum": ["normal", "tribute_respectful", "sensitive_hold"],
                    },
                    "officialSourceUrls": {"type": "array", "items": {"type": "string"}},
                    "xSearchQueries": {"type": "array", "items": {"type": "string"}},
                    "xHandles": {"type": "array", "items": {"type": "string"}},
                    "verifiedFactsDossier": {"type": "string"},
                    "rejectionReason": {"type": "string"},
                },
            },
        }
    },
}


def load_breaking_config() -> dict[str, Any]:
    if not SOURCES_CONFIG_PATH.exists():
        return {}
    cfg = json.loads(SOURCES_CONFIG_PATH.read_text(encoding="utf-8"))
    return cfg.get("breakingNewsSources", {})


def load_state() -> dict[str, Any]:
    if not STATE_JSON_PATH.exists():
        return {
            "version": "1.0",
            "lastScoutedAt": None,
            "dailyPublishedCount": {},
            "events": [],
        }
    try:
        return json.loads(STATE_JSON_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {
            "version": "1.0",
            "lastScoutedAt": None,
            "dailyPublishedCount": {},
            "events": [],
        }


def save_state(state: dict[str, Any]) -> None:
    STATE_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_JSON_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _extract_html_headlines(raw_html: str, max_items: int = 12) -> list[str]:
    """Extract clean headline-like strings from official news HTML without heavy deps."""
    cleaned = re.sub(r"<script[^>]*>.*?</script>", " ", raw_html, flags=re.S | re.I)
    cleaned = re.sub(r"<style[^>]*>.*?</style>", " ", cleaned, flags=re.S | re.I)
    candidates: list[str] = []

    for pat in (
        r"<h[1-3][^>]*>(.*?)</h[1-3]>",
        r"<a[^>]*>(.*?)</a>",
    ):
        for m in re.finditer(pat, cleaned, flags=re.S | re.I):
            txt = re.sub(r"<[^>]+>", " ", m.group(1))
            txt = html.unescape(re.sub(r"\s+", " ", txt)).strip()
            if 16 <= len(txt) <= 180 and txt not in candidates:
                candidates.append(txt)
                if len(candidates) >= max_items:
                    return candidates
    return candidates


def collect_raw_signals(
    breaking_cfg: dict[str, Any],
    ref_date: dt.date,
    manual_query: str | None = None,
) -> dict[str, Any]:
    """Stage 0: Lightweight HTTP news-page headlines + official X timelines."""
    news_signals: list[dict[str, Any]] = []
    x_signals: list[dict[str, Any]] = []
    cutoff_date = ref_date - dt.timedelta(days=4)

    for scope in ("world", "japan"):
        scope_cfg = breaking_cfg.get(scope, {})
        for page in scope_cfg.get("newsPages", []):
            url = page.get("url", "")
            if not url:
                continue
            try:
                resp = requests.get(
                    url,
                    headers={"User-Agent": USER_AGENT, "Accept-Language": "ja,en-US;q=0.9,en;q=0.8"},
                    timeout=8,
                )
                if resp.status_code == 200 and resp.text:
                    headlines = _extract_html_headlines(resp.text, max_items=10)
                    if headlines:
                        news_signals.append(
                            {
                                "scope": scope,
                                "name": page.get("name", page.get("id", url)),
                                "url": url,
                                "headlines": headlines,
                            }
                        )
            except Exception as exc:
                print(f"   ⚠️ Stage 0 HTTP skipped for {url}: {exc}")

        for handle in scope_cfg.get("xHandles", []):
            try:
                tweets = x_photo_finder.fetch_syndication_timeline(handle)
                for tw in tweets[:6]:
                    pub_s = tw.get("publishedDate")
                    if pub_s:
                        try:
                            if dt.date.fromisoformat(pub_s[:10]) < cutoff_date:
                                continue
                        except Exception:
                            pass
                    x_signals.append(
                        {
                            "scope": scope,
                            "handle": f"@{tw.get('screenName', handle)}",
                            "publishedDate": pub_s,
                            "text": tw.get("text", "")[:260],
                            "postUrl": f"https://x.com/{tw.get('screenName', handle)}/status/{tw.get('id')}",
                        }
                    )
            except Exception as exc:
                print(f"   ⚠️ Stage 0 X timeline skipped for @{handle}: {exc}")

    return {
        "manualQuery": manual_query or "",
        "newsSignals": news_signals,
        "xSignals": x_signals[:35],
    }


def load_recent_covered_events(
    state: dict[str, Any],
    lookback_days: int,
    ref_date: dt.date,
) -> list[dict[str, Any]]:
    """Collect recently covered breaking events and published articles for dedup context."""
    cutoff = ref_date - dt.timedelta(days=lookback_days)
    covered: list[dict[str, Any]] = []

    for ev in state.get("events", []):
        ev_date_s = str(ev.get("publishedAt") or ev.get("firstDetectedAt") or "")[:10]
        try:
            if ev_date_s and dt.date.fromisoformat(ev_date_s) < cutoff:
                continue
        except Exception:
            pass
        covered.append(
            {
                "canonicalEventKey": ev.get("canonicalEventKey"),
                "eventType": ev.get("eventType"),
                "primaryEntities": ev.get("primaryEntities", []),
                "headlineJa": ev.get("headlineJa"),
                "status": ev.get("status"),
                "publishedAt": ev.get("publishedAt"),
            }
        )

    if ARTICLES_DIR.exists():
        for path in sorted(ARTICLES_DIR.glob("*.json"), reverse=True)[:25]:
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                pub_s = str(doc.get("publishedAt") or "")[:10]
                if pub_s and dt.date.fromisoformat(pub_s) >= cutoff:
                    covered.append(
                        {
                            "articleId": doc.get("id"),
                            "articleType": doc.get("articleType"),
                            "publishedAt": pub_s,
                            "titleJa": (doc.get("locales") or {}).get("ja", {}).get("title", ""),
                        }
                    )
            except Exception:
                continue

    return covered


def _normalize_entity(val: str) -> str:
    return re.sub(r"[^a-z0-9\u3040-\u30ff\u4e00-\u9faf]+", " ", val.lower()).strip()


def _is_duplicate_event(
    candidate: dict[str, Any],
    state: dict[str, Any],
    lookback_days: int,
    ref_date: dt.date,
) -> str | None:
    """Return a reason string if candidate duplicates a recent state event, else None."""
    cand_key = str(candidate.get("canonicalEventKey") or "").strip().lower()
    cand_type = str(candidate.get("eventType") or "").strip().lower()
    cand_entities = {
        _normalize_entity(e)
        for e in (candidate.get("primaryEntities") or [])
        if _normalize_entity(e) and _normalize_entity(e) not in GENERIC_SERIES_ENTITIES
    }
    cutoff = ref_date - dt.timedelta(days=lookback_days)

    for ev in state.get("events", []):
        if ev.get("status") not in ("published", "sensitive_hold"):
            continue
        ev_date_s = str(ev.get("publishedAt") or ev.get("firstDetectedAt") or "")[:10]
        try:
            if ev_date_s and dt.date.fromisoformat(ev_date_s) < cutoff:
                continue
        except Exception:
            pass

        ev_key = str(ev.get("canonicalEventKey") or "").strip().lower()
        if cand_key and ev_key and cand_key == ev_key:
            return f"Duplicate canonicalEventKey `{cand_key}` already in state ({ev.get('status')})"

        ev_type = str(ev.get("eventType") or "").strip().lower()
        ev_entities = {
            _normalize_entity(e)
            for e in (ev.get("primaryEntities") or [])
            if _normalize_entity(e) and _normalize_entity(e) not in GENERIC_SERIES_ENTITIES
        }
        overlap = cand_entities.intersection(ev_entities)
        if cand_type and cand_type == ev_type and overlap:
            return f"Duplicate {cand_type} event overlapping entities {sorted(overlap)} with `{ev_key}`"

    return None


def _is_four_wheel_noise(candidate: dict[str, Any]) -> bool:
    blob = " ".join(
        [
            str(candidate.get("headlineJa") or ""),
            str(candidate.get("headlineEn") or ""),
            str(candidate.get("verifiedFactsDossier") or ""),
        ]
    ).lower()
    has_4w = any(kw.lower() in blob for kw in x_photo_finder.FOUR_WHEEL_EXCLUSION_KEYWORDS)
    if not has_4w:
        return False
    has_2w = any(kw in blob for kw in TWO_WHEEL_MARKERS)
    return not has_2w


def _filter_allowed_official_urls(urls: list[str]) -> list[str]:
    import generate_articles  # noqa: E402

    valid: list[str] = []
    for u in urls or []:
        if not isinstance(u, str):
            continue
        clean = u.strip()
        if clean.startswith(("http://", "https://")) and generate_articles.is_allowed_domain(clean):
            if clean not in valid:
                valid.append(clean)
    return valid


def evaluate_candidates(
    raw_candidates: list[dict[str, Any]],
    state: dict[str, Any],
    threshold: int,
    lookback_days: int,
    ref_date: dt.date,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[dict[str, Any]]]:
    """Deterministically score, verify, deduplicate, and gate breaking candidates."""
    evaluated: list[dict[str, Any]] = []
    eligible: list[dict[str, Any]] = []
    sensitive_holds: list[dict[str, Any]] = []
    earliest_allowed = ref_date - dt.timedelta(days=5)

    for raw in raw_candidates:
        cand = dict(raw)
        sev = max(0, min(40, int(cand.get("eventSeverity") or 0)))
        prom = max(0, min(30, int(cand.get("entityProminence") or 0)))
        ver = max(0, min(20, int(cand.get("verificationStrength") or 0)))
        fresh = max(0, min(10, int(cand.get("freshness") or 0)))
        recomputed_score = sev + prom + ver + fresh
        cand["eventSeverity"] = sev
        cand["entityProminence"] = prom
        cand["verificationStrength"] = ver
        cand["freshness"] = fresh
        cand["impactScore"] = recomputed_score

        allowed_urls = _filter_allowed_official_urls(cand.get("officialSourceUrls") or [])
        cand["officialSourceUrls"] = allowed_urls

        gate_reasons: list[str] = []
        if cand.get("rejectionReason"):
            gate_reasons.append(str(cand["rejectionReason"]))
        if not cand.get("officialConfirmed"):
            gate_reasons.append("Not officially confirmed by primary source")
        if ver < 15:
            gate_reasons.append(f"Weak primary verification ({ver}/20 < 15)")
        if not allowed_urls:
            gate_reasons.append("No allowed official primary source URL")
        if _is_four_wheel_noise(cand):
            gate_reasons.append("Filtered as 4-wheel motorsport news")

        ann_str = str(cand.get("announcedDate") or "")[:10]
        try:
            ann_date = dt.date.fromisoformat(ann_str)
            if ann_date < earliest_allowed:
                gate_reasons.append(f"Stale announcement date ({ann_str} < {earliest_allowed.isoformat()})")
        except Exception:
            gate_reasons.append(f"Invalid announcedDate `{ann_str}`")

        dup_reason = _is_duplicate_event(cand, state, lookback_days, ref_date)
        if dup_reason:
            gate_reasons.append(dup_reason)

        if recomputed_score < threshold:
            gate_reasons.append(f"Score {recomputed_score} < threshold {threshold}")

        cand["gatePassed"] = len(gate_reasons) == 0
        cand["gateReasons"] = gate_reasons
        evaluated.append(cand)

        if cand["gatePassed"]:
            if cand.get("sensitivityLevel") == "sensitive_hold":
                sensitive_holds.append(cand)
            else:
                eligible.append(cand)

    eligible.sort(key=lambda c: c["impactScore"], reverse=True)
    sensitive_holds.sort(key=lambda c: c["impactScore"], reverse=True)
    selected = eligible[0] if eligible else None
    sensitive = sensitive_holds[0] if sensitive_holds else None
    return selected, sensitive, evaluated


def triage_breaking_candidates(
    signals: dict[str, Any],
    breaking_cfg: dict[str, Any],
    state: dict[str, Any],
    ref_date: dt.date,
    threshold: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[dict[str, Any]]]:
    """Stage 1: Run Gemini 3.8 Flash + Google Search to detect, verify, and score breaking news."""
    from google import genai

    client = genai.Client()
    today_str = ref_date.isoformat()
    lookback_days = int(breaking_cfg.get("dedupLookbackDays", 30))
    covered = load_recent_covered_events(state, lookback_days, ref_date)

    world_queries = breaking_cfg.get("world", {}).get("searchQueries", [])
    japan_queries = breaking_cfg.get("japan", {}).get("searchQueries", [])
    manual_query = str(signals.get("manualQuery") or "").strip()

    focus_block = (
        f"MANUAL PRIORITY QUERY (Search specifically for official confirmation of this event first):\n{manual_query}\n\n"
        if manual_query
        else ""
    )

    prompt = (
        f"Today's date is {today_str} (JST).\n"
        "You are the Breaking News Desk Chief for `honda.cat` (a trilingual 2-wheel motorcycle racing portal).\n"
        "Investigate recent (past 72 hours) MAJOR BREAKING NEWS across BOTH:\n"
        "  1. World 2-wheel racing: MotoGP, WorldSBK, FIM EWC, Circuit de Barcelona-Catalunya, MotoGP/WSBK manufacturers & star riders.\n"
        "  2. Japan domestic 2-wheel racing: MFJ All-Japan Road Race (JSB1000/ST1000/ST600/J-GP3), Suzuka 8 Hours, major Japanese circuits (Suzuka, Motegi, Tsukuba, SUGO, Okayama), and Kyushu Big-3 (Autopolis, SPA Naoiri, HSR Kyushu).\n\n"
        f"{focus_block}"
        "Use `google_search` actively to check the past 72 hours for:\n"
        "- Shock rider retirements (引退発表), blockbuster team transfers (電撃移籍), manufacturer factory entries or withdrawals (参戦/撤退), major championship technical regulation overhauls, title-deciding injury announcements, or major circuit operational announcements.\n"
        f"- Recommended search angles (World): {json.dumps(world_queries, ensure_ascii=False)}\n"
        f"- Recommended search angles (Japan): {json.dumps(japan_queries, ensure_ascii=False)}\n\n"
        "STRICT VERIFICATION & SCORING RUBRIC (ZERO HALLUCINATION):\n"
        "1. PRIMARY OFFICIAL SOURCE REQUIRED: Set `officialConfirmed: true` ONLY if confirmed by an official governing body (motogp.com, worldsbk.com, fim-moto.com, fimewc.com, mfj.or.jp, jrr.jp), official circuit, official manufacturer/team site, or verified official X account (`@MotoGP`, `@ducaticorse`, `@HRC_MotoGP`, `@marcmarquez93`, `@MFJ_JRR`, etc.). Rumors, speculation, 'reportedly in talks', or unconfirmed gossip MUST get `officialConfirmed: false` and `verificationStrength: 0`.\n"
        "2. SCORING (0-100 = sum of 4 components):\n"
        "   - `eventSeverity` (0-40): 35-40 for legend/champion retirement, factory withdrawal/entry, or historic transfer; 25-34 for top-tier transfer, Suzuka 8h works lineup, or major rule change; 10-24 for injury/replacement or minor test news; 0-9 for routine PR/race weekend quotes.\n"
        "   - `entityProminence` (0-30): Importance of the rider/team/series/circuit within MotoGP, WorldSBK, EWC, All-Japan, or Kyushu circuits.\n"
        "   - `verificationStrength` (0-20): 20 if multiple official/primary sources confirm; 15 if one primary official source confirms; 0 if rumor/media-only speculation.\n"
        "   - `freshness` (0-10): 10 if announced within 24h, 6 if 24-48h, 3 if 48-72h, 0 if older.\n"
        "   - `impactScore` MUST equal `eventSeverity + entityProminence + verificationStrength + freshness`.\n"
        "3. SENSITIVITY GATING:\n"
        "   - `sensitive_hold`: Fatalities, critical life-threatening injuries, or serious legal/criminal scandals. NEVER auto-publish.\n"
        "   - `tribute_respectful`: Legend/rider retirements or respectful farewell announcements.\n"
        "   - `normal`: Transfers, factory entries/withdrawals, regulation updates, sporting announcements.\n"
        "4. FEATURED CAT ASSIGNMENT: `marc` for World/MotoGP/SBK/EWC/Catalunya; `suzuka` for MFJ/All-Japan/domestic circuits; `naomi` for technical regulation/endurance/Kyushu mechanical stories.\n"
        "5. IGNORE routine race previews/results (already handled by scheduled pipeline) and IGNORE all 4-wheel racing (F1, Super GT, Super Formula, WRC).\n"
        "6. DEDUPLICATION: Do NOT emit an event if it merely restates or reacts to an event in ALREADY COVERED EVENTS below.\n\n"
        f"ALREADY COVERED EVENTS (LAST {lookback_days} DAYS):\n{json.dumps(covered, ensure_ascii=False, indent=2)}\n\n"
        f"STAGE 0 SCRAPED OFFICIAL SIGNALS:\n{json.dumps({'newsSignals': signals.get('newsSignals', []), 'xSignals': signals.get('xSignals', [])}, ensure_ascii=False)}"
    )

    interaction = client.interactions.create(
        model="gemini-3.8-flash",
        input=prompt,
        tools=[{"type": "google_search"}],
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": TRIAGE_SCHEMA,
        },
    )
    parsed = json.loads(interaction.output_text)
    raw_candidates = parsed.get("candidates") or []
    return evaluate_candidates(raw_candidates, state, threshold, lookback_days, ref_date)


def mark_event_published(
    brief: dict[str, Any],
    article_id: str,
    today_str: str,
) -> None:
    """Persist published breaking event and increment daily count in breaking_news_state.json."""
    state = load_state()
    state["lastScoutedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
    daily = state.setdefault("dailyPublishedCount", {})
    daily[today_str] = int(daily.get(today_str, 0)) + 1

    events = state.setdefault("events", [])
    events.insert(
        0,
        {
            "canonicalEventKey": brief.get("canonicalEventKey"),
            "eventType": brief.get("eventType"),
            "primaryEntities": brief.get("primaryEntities", []),
            "headlineJa": brief.get("headlineJa"),
            "headlineEn": brief.get("headlineEn"),
            "impactScore": brief.get("impactScore"),
            "sensitivityLevel": brief.get("sensitivityLevel", "normal"),
            "status": "published",
            "firstDetectedAt": brief.get("detectedAt") or dt.datetime.now(dt.timezone.utc).isoformat(),
            "publishedAt": today_str,
            "articleId": article_id,
            "sourceUrls": brief.get("officialSourceUrls", []),
        },
    )
    save_state(state)
    print(f"💾 Recorded published breaking event `{brief.get('canonicalEventKey')}` in {STATE_JSON_PATH}")


def record_sensitive_hold(cand: dict[str, Any], today_str: str) -> None:
    """Record sensitive_hold candidate so it is not re-flagged every 6 hours."""
    state = load_state()
    state["lastScoutedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
    events = state.setdefault("events", [])
    cand_key = cand.get("canonicalEventKey")
    if not any(ev.get("canonicalEventKey") == cand_key for ev in events):
        events.insert(
            0,
            {
                "canonicalEventKey": cand_key,
                "eventType": cand.get("eventType"),
                "primaryEntities": cand.get("primaryEntities", []),
                "headlineJa": cand.get("headlineJa"),
                "headlineEn": cand.get("headlineEn"),
                "impactScore": cand.get("impactScore"),
                "sensitivityLevel": "sensitive_hold",
                "status": "sensitive_hold",
                "firstDetectedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
                "publishedAt": today_str,
                "sourceUrls": cand.get("officialSourceUrls", []),
            },
        )
    save_state(state)


def update_last_scouted() -> None:
    state = load_state()
    state["lastScoutedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
    save_state(state)


def scout_once(
    ref_date: dt.date,
    manual_query: str | None = None,
    threshold_override: int | None = None,
    dry_run: bool = False,
    ignore_daily_cap: bool = False,
) -> dict[str, Any]:
    """Run Stage 0 + Stage 1 and return structured result dict."""
    breaking_cfg = load_breaking_config()
    state = load_state()
    today_str = ref_date.isoformat()

    threshold = int(
        threshold_override
        if threshold_override is not None
        else breaking_cfg.get("impactThreshold", 70)
    )
    max_per_day = int(breaking_cfg.get("maxArticlesPerDay", 2))
    published_today = int((state.get("dailyPublishedCount") or {}).get(today_str, 0))

    if not ignore_daily_cap and published_today >= max_per_day:
        print(
            f"⏭️ [CAP] Daily breaking-news limit reached ({published_today}/{max_per_day} for {today_str}). Skipping."
        )
        return {"selected": None, "sensitiveHold": None, "evaluated": []}

    print(f"🔎 [Stage 0] Collecting official World & Japan motorsport signals ({today_str})...")
    signals = collect_raw_signals(breaking_cfg, ref_date, manual_query=manual_query)
    print(
        f"   📡 Collected {len(signals['newsSignals'])} news pages and {len(signals['xSignals'])} recent official X posts."
    )

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is required for Stage 1 breaking news triage.")

    print(f"🧠 [Stage 1] Running Gemini 3.8 Flash + Google Search triage (threshold={threshold})...")
    selected, sensitive, evaluated = triage_breaking_candidates(
        signals=signals,
        breaking_cfg=breaking_cfg,
        state=state,
        ref_date=ref_date,
        threshold=threshold,
    )

    print(f"   📋 Evaluated {len(evaluated)} candidate(s):")
    for c in evaluated:
        status_icon = "✅" if c.get("gatePassed") else "⏭️"
        reasons = ", ".join(c.get("gateReasons") or []) or "PASSED"
        print(
            f"     {status_icon} [{c.get('impactScore')}/100 | {c.get('sensitivityLevel')} | "
            f"confirmed={c.get('officialConfirmed')}] {c.get('canonicalEventKey')}: "
            f"{c.get('headlineJa')} ({reasons})"
        )

    if selected:
        selected["detectedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()

    if not dry_run:
        if sensitive:
            record_sensitive_hold(sensitive, today_str)
        elif not selected:
            update_last_scouted()

    return {
        "selected": selected,
        "sensitiveHold": sensitive,
        "evaluated": evaluated,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Scout and triage breaking 2-wheel motorsport news for honda.cat.")
    parser.add_argument("--dry-run", action="store_true", help="Print evaluated candidates without writing state.")
    parser.add_argument("--output-json", type=str, default=None, help="Path to write selected breaking brief JSON.")
    parser.add_argument(
        "--sensitive-output-json",
        type=str,
        default=None,
        help="Path to write sensitive_hold candidate JSON for manual review.",
    )
    parser.add_argument("--manual-query", type=str, default=None, help="Targeted breaking-news topic/query.")
    parser.add_argument("--threshold", type=int, default=None, help="Minimum impactScore (default from config: 70).")
    parser.add_argument("--date", type=str, default=None, help="Override reference date (YYYY-MM-DD).")
    parser.add_argument(
        "--ignore-daily-cap",
        action="store_true",
        help="Ignore maxArticlesPerDay limit (for manual testing).",
    )
    args = parser.parse_args()

    ref_date = dt.date.fromisoformat(args.date) if args.date else dt.date.today()
    res = scout_once(
        ref_date=ref_date,
        manual_query=args.manual_query,
        threshold_override=args.threshold,
        dry_run=args.dry_run,
        ignore_daily_cap=args.ignore_daily_cap,
    )

    selected = res.get("selected")
    sensitive = res.get("sensitiveHold")

    if args.output_json and selected:
        out_p = Path(args.output_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(selected, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"📝 Wrote selected breaking brief to {out_p}")

    if args.sensitive_output_json and sensitive:
        sens_p = Path(args.sensitive_output_json)
        sens_p.parent.mkdir(parents=True, exist_ok=True)
        sens_p.write_text(json.dumps(sensitive, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"⚠️ Wrote sensitive_hold candidate to {sens_p}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
