#!/usr/bin/env python3
"""
scripts/post_scheduled_x.py
--------------------------------------------------------------------------------
honda.cat — Scheduled Standalone X (Twitter) Queue Processor

Reads `src/data/x_scheduled_posts.json` and publishes due `pending` posts
(announcements, race-week cheer messages, hashtag calls, etc. without requiring
a full article).

Modes:
  - `--check-due`: Zero-dependency (stdlib-only) check for CI short-circuiting.
                   Prints `DUE=<count>` or `NONE`.
  - `--validate`:  Validates schema, unique IDs, timezone-aware ISO timestamps,
                   media file existence, and X weighted character length <= 280.
  - Default run:   Publishes due `pending` posts via `post_to_x.send_tweet` and
                   marks them `posted` with `tweetId` & `postedAt` immediately.
--------------------------------------------------------------------------------
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv

    load_dotenv()
    load_dotenv(Path.home() / ".env")
except ImportError:
    pass

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPT_DIR.parent
QUEUE_PATH = ROOT_DIR / "src" / "data" / "x_scheduled_posts.json"
VALID_STATUSES = {"pending", "posted", "cancelled", "failed"}


def compute_x_weighted_length(text: str) -> int:
    """Compute X (Twitter) weighted character length (URLs=23, half-width=1, CJK/emoji=2)."""
    urls = re.findall(r"https?://\S+", text)
    stripped = re.sub(r"https?://\S+", "", text)
    weight = len(urls) * 23
    for ch in stripped:
        cp = ord(ch)
        if (
            (0x0000 <= cp <= 0x10FF)
            or (0x2000 <= cp <= 0x200D)
            or (0x2010 <= cp <= 0x201F)
            or (0x2032 <= cp <= 0x2037)
        ):
            weight += 1
        else:
            weight += 2
    return weight


def load_queue() -> dict[str, Any]:
    if not QUEUE_PATH.exists():
        return {
            "version": "1.0",
            "description": "Scheduled standalone X (Twitter) posts for honda.cat cat reporters (no article required).",
            "posts": [],
        }
    data = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
        raise ValueError(f"Invalid queue format in {QUEUE_PATH}")
    return data


def save_queue(data: dict[str, Any]) -> None:
    QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    QUEUE_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _parse_aware_dt(iso_str: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(iso_str.strip())
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"Timestamp must include timezone offset (e.g. +09:00): {iso_str!r}")
    return parsed


def find_due_posts(posts: list[dict[str, Any]], now_utc: dt.datetime) -> list[dict[str, Any]]:
    due: list[tuple[dt.datetime, dict[str, Any]]] = []
    for item in posts:
        if item.get("status") != "pending":
            continue
        sched_raw = str(item.get("scheduledAt") or "").strip()
        if not sched_raw:
            continue
        sched_dt = _parse_aware_dt(sched_raw)
        if sched_dt.astimezone(dt.timezone.utc) <= now_utc:
            due.append((sched_dt, item))
    due.sort(key=lambda pair: pair[0])
    return [item for _, item in due]


def validate_queue(data: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    posts = data.get("posts")
    if not isinstance(posts, list):
        return ["Top-level `posts` must be a JSON list."]

    seen_ids: set[str] = set()
    for idx, item in enumerate(posts, start=1):
        if not isinstance(item, dict):
            errors.append(f"Post #{idx} must be an object.")
            continue
        pid = str(item.get("id") or "").strip()
        if not pid:
            errors.append(f"Post #{idx} is missing non-empty `id`.")
        elif pid in seen_ids:
            errors.append(f"Duplicate post `id`: {pid!r}")
        else:
            seen_ids.add(pid)

        status = item.get("status")
        if status not in VALID_STATUSES:
            errors.append(f"[{pid or idx}] Invalid status {status!r}; expected one of {sorted(VALID_STATUSES)}.")

        sched_raw = str(item.get("scheduledAt") or "").strip()
        if not sched_raw:
            errors.append(f"[{pid or idx}] Missing `scheduledAt`.")
        else:
            try:
                _parse_aware_dt(sched_raw)
            except Exception as exc:
                errors.append(f"[{pid or idx}] Invalid `scheduledAt`: {exc}")

        text = str(item.get("text") or "").strip()
        if not text:
            errors.append(f"[{pid or idx}] Empty `text`.")
        else:
            wlen = compute_x_weighted_length(text)
            if wlen > 280:
                errors.append(f"[{pid or idx}] Text weighted length {wlen} exceeds 280.")

        media_rel = item.get("media")
        if media_rel:
            media_path = (ROOT_DIR / str(media_rel)).resolve()
            if not media_path.is_relative_to(ROOT_DIR.resolve()) or not media_path.is_file():
                errors.append(f"[{pid or idx}] Media file not found under repo root: {media_rel!r}")

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Process scheduled standalone X posts for honda.cat.")
    parser.add_argument("--check-due", action="store_true", help="Stdlib-only check printing DUE=<n> or NONE.")
    parser.add_argument("--validate", action="store_true", help="Validate x_scheduled_posts.json schema and lengths.")
    parser.add_argument("--dry-run", action="store_true", help="Preview due post(s) without posting or writing state.")
    parser.add_argument("--id", type=str, default=None, help="Process a specific post ID regardless of scheduledAt.")
    parser.add_argument("--now", type=str, default=None, help="Override current time (ISO-8601 with offset) for testing.")
    parser.add_argument("--limit", type=int, default=3, help="Maximum due posts to publish in one run (default: 3).")
    args = parser.parse_args()

    now_utc = (
        _parse_aware_dt(args.now).astimezone(dt.timezone.utc)
        if args.now
        else dt.datetime.now(dt.timezone.utc)
    )

    data = load_queue()
    posts = data.get("posts", [])

    if args.check_due:
        due = find_due_posts(posts, now_utc)
        print(f"DUE={len(due)}" if due else "NONE")
        return 0

    if args.validate:
        errors = validate_queue(data)
        if errors:
            for err in errors:
                print(f"❌ {err}")
            return 1
        for item in posts:
            wlen = compute_x_weighted_length(str(item.get("text") or ""))
            print(f"✅ [{item.get('id')}] status={item.get('status')} | weighted_len={wlen}/280 | scheduledAt={item.get('scheduledAt')}")
        return 0

    errors = validate_queue(data)
    if errors:
        for err in errors:
            print(f"❌ Validation error: {err}")
        return 1

    if args.id:
        targets = [p for p in posts if p.get("id") == args.id]
        if not targets:
            print(f"❌ Scheduled post ID '{args.id}' not found in {QUEUE_PATH}.")
            return 1
        if targets[0].get("status") == "posted" and not args.dry_run:
            print(f"⏭️ Scheduled post '{args.id}' is already marked `posted` (tweetId={targets[0].get('tweetId')}).")
            return 0
    else:
        targets = find_due_posts(posts, now_utc)[: max(1, args.limit)]
        if not targets:
            print("🐾 No due scheduled X posts found.")
            return 0

    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    import post_to_x  # noqa: E402

    print(f"🚀 Processing {len(targets)} scheduled X post(s)...")
    success_count = 0

    for item in targets:
        pid = str(item.get("id"))
        text = str(item.get("text"))
        media_rel = item.get("media")
        media_path = (ROOT_DIR / str(media_rel)).resolve() if media_rel else None

        print(f"\n📝 Scheduled Post `{pid}` (cat={item.get('cat')}, weighted_len={compute_x_weighted_length(text)}/280)")
        try:
            resp = post_to_x.send_tweet(text, dry_run=args.dry_run, media_path=media_path)
            tweet_id = str(resp.get("data", {}).get("id", "dry_run"))
            print(f"✅ Successfully posted `{pid}` to X! (Tweet ID: {tweet_id})")
            if not args.dry_run:
                item["status"] = "posted"
                item["tweetId"] = tweet_id
                item["postedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
                save_queue(data)
            success_count += 1
        except Exception as exc:
            print(f"❌ Failed to post `{pid}`: {exc}")

    print(f"\n✨ Done. Successfully processed {success_count}/{len(targets)} scheduled post(s).")
    return 0 if success_count == len(targets) else 1


if __name__ == "__main__":
    sys.exit(main())
