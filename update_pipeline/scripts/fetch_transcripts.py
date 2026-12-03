#!/usr/bin/env python3
"""
fetch_transcripts.py
Ingestion module for Watchlist Automation Pipeline.
Fetches YouTube transcripts via youtube-transcript-api and RSS channel discovery.
"""

import argparse
import datetime
import json
from pathlib import Path
import os
import re
import sys
import xml.etree.ElementTree as ET
import requests
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import VideoUnplayable

IBD_CHANNEL_ID = "UC5fZv7bPcF5j2RsfO-9OiLA"
DEFAULT_SCRATCH_PATH = "update_pipeline/scratch/transcripts_weekly.txt"

# shortcut: match the English scheduled-live reason; revisit if the upstream reason changes.
UPCOMING_LIVE_EVENT_RE = re.compile(r"^this live event will begin in\b", re.IGNORECASE)


class UpcomingBroadcastError(RuntimeError):
    """Typed RuntimeError subclass for a positively identified scheduled-not-started broadcast."""

    is_upcoming_broadcast = True
    failure_category = "UPCOMING_LIVE_EVENT"

    def __init__(self, video_id: str):
        self.video_id = video_id
        super().__init__(f"Upcoming broadcast not yet started for {video_id}")


def _is_upcoming_broadcast_error(exc: Exception) -> bool:
    if not isinstance(exc, VideoUnplayable):
        return False
    reason = getattr(exc, "reason", None)
    return isinstance(reason, str) and bool(UPCOMING_LIVE_EVENT_RE.search(reason.strip()))


def extract_video_id(url_or_id: str) -> str:
    """Extract 11-character YouTube video ID from URL or return raw ID."""
    url_or_id = url_or_id.strip()
    match = re.search(r"(?:v=|\/shorts\/|\/embed\/|youtu\.be\/|^)([a-zA-Z0-9_-]{11})(?:[?&]|$)", url_or_id)
    if match:
        return match.group(1)
    if len(url_or_id) == 11:
        return url_or_id
    raise ValueError(f"Invalid YouTube URL or Video ID: {url_or_id}")


def fetch_ibd_recent_videos_with_metadata(days: int = 7) -> dict:
    """Fetch dated matching entries plus full-feed history bounds in one RSS request."""
    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={IBD_CHANNEL_ID}"
    resp = requests.get(rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise ValueError("Invalid RSS feed")
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    videos = []
    entry_count = 0
    oldest_dt = None
    newest_dt = None
    for entry in root.findall("{http://www.w3.org/2005/Atom}entry"):
        entry_count += 1
        title = entry.findtext("{http://www.w3.org/2005/Atom}title")
        published = entry.findtext("{http://www.w3.org/2005/Atom}published")
        link_element = entry.find("{http://www.w3.org/2005/Atom}link")
        if not title or not published or link_element is None:
            raise ValueError("Incomplete RSS entry")
        date = datetime.datetime.fromisoformat(published.replace("Z", "+00:00"))
        if date.tzinfo is None:
            raise ValueError("Undated RSS entry")
        date_utc = date.astimezone(datetime.timezone.utc)
        if oldest_dt is None or date_utc < oldest_dt:
            oldest_dt = date_utc
        if newest_dt is None or date_utc > newest_dt:
            newest_dt = date_utc
        link = link_element.attrib.get("href", "")
        if re.search(r"\bstock market today\b", title, re.IGNORECASE) and "/shorts/" not in link and date_utc >= cutoff:
            videos.append({"video_id": extract_video_id(link), "title": title, "link": link, "published": published})
    return {
        "videos": videos,
        "feed_entry_count": entry_count,
        "oldest_feed_published": oldest_dt.isoformat() if oldest_dt is not None else None,
        "newest_feed_published": newest_dt.isoformat() if newest_dt is not None else None,
    }


def fetch_ibd_recent_videos(days: int = 7) -> list[dict]:
    """Fetch dated matching entries; discovery errors are never an empty week."""
    return fetch_ibd_recent_videos_with_metadata(days=days)["videos"]


def get_transcript_text(video_id: str) -> tuple[str, str]:
    """
    Fetch transcript using youtube-transcript-api; fail if captions are unavailable.
    Returns (transcript_text, method_used).
    """
    # Tier 1: youtube-transcript-api
    try:
        api = YouTubeTranscriptApi()
        transcript = api.fetch(video_id)
        text_lines = [item.text for item in transcript]
        text = " ".join(text_lines)
        if not text.strip():
            raise ValueError("Empty captions")
        return text, "youtube-transcript-api"
    except Exception as e:
        if _is_upcoming_broadcast_error(e):
            raise UpcomingBroadcastError(video_id) from e
        raise RuntimeError(f"Transcript unavailable for {video_id}") from e


def process_transcripts(video_list: list[dict], output_path: str):
    """Fetch transcripts for a list of video dicts and write aggregated file."""
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    if os.path.exists(output_path):
        os.unlink(output_path)
    aggregated_blocks = []
    transcripts = []

    print(f"Processing transcripts for {len(video_list)} videos...")
    for idx, vid in enumerate(video_list, 1):
        v_id = vid["video_id"]
        title = vid.get("title", f"Video {v_id}")
        pub_date = vid.get("published", "Unknown Date")
        link = vid.get("link", f"https://www.youtube.com/watch?v={v_id}")

        print(f"[{idx}/{len(video_list)}] Fetching transcript for: {title} ({v_id})...")
        text, method = get_transcript_text(v_id)
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError(f"Empty transcript for {v_id}")
        transcripts.append(text)

        block = (
            f"==================================================\n"
            f"VIDEO TITLE: {title}\n"
            f"PUBLISHED DATE: {pub_date}\n"
            f"URL: {link}\n"
            f"EXTRACTION METHOD: {method}\n"
            f"==================================================\n\n"
            f"{text}\n\n"
        )
        aggregated_blocks.append(block)

    full_output = "\n".join(aggregated_blocks)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(full_output)

    print(f"\nSUCCESS: Aggregated transcript written to {output_path}")
    print(f"Total Output Length: {len(full_output)} characters across {len(video_list)} video(s).")
    return transcripts


def main():
    parser = argparse.ArgumentParser(description="Fetch YouTube transcripts for Watchlist Automation Pipeline")
    parser.add_argument("--url", "--urls", type=str, help="Comma-separated YouTube URLs or Video IDs")
    parser.add_argument("--auto-ibd", action="store_true", help="Auto-fetch recent videos from IBD YouTube channel")
    parser.add_argument("--days", type=int, default=7, help="Number of days to look back for --auto-ibd (default: 7)")
    parser.add_argument("--out", type=str, help="Explicit aggregate output path")
    parser.add_argument("--test", action="store_true", help="Run quick self-test")
    parser.add_argument("--manifest", help="Explicit manifest output path")
    parser.add_argument("--run-id", help="Run identity")

    args = parser.parse_args()

    if args.test:
        print("Self-test mode: testing extract_video_id and API imports...")
        vid = extract_video_id("https://www.youtube.com/watch?v=_5QWaxxVI1I")
        assert vid == "_5QWaxxVI1I", f"Failed video ID extraction: {vid}"
        print("Self-test passed!")
        sys.exit(0)

    if not args.out or not args.manifest or not args.run_id or not re.fullmatch(r'[A-Za-z0-9_-]+', args.run_id):
        parser.error('--out, --manifest and a valid --run-id are required')
    if Path(args.out).resolve() == Path(args.manifest).resolve():
        parser.error('Output and manifest must be different files')
    for path in (Path(args.out), Path(args.manifest)):
        path.unlink(missing_ok=True)
    video_list = []

    if args.url:
        parser.error('Undated URL acquisition is unsupported; use dated IBD discovery')
    elif args.auto_ibd:
        print(f"Scanning IBD YouTube channel (UC5fZv7bPcF5j2RsfO-9OiLA) for videos in last {args.days} days...")
        video_list = fetch_ibd_recent_videos(days=args.days)
        print(f"Found {len(video_list)} relevant videos.")

    else:
        parser.print_help()
        sys.exit(1)

    transcripts = process_transcripts(video_list, args.out)
    manifest_path = Path(args.manifest)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    videos = []
    for video, text in zip(video_list, transcripts):
        transcript_path = manifest_path.parent / (args.run_id + '-' + video['video_id'] + '.txt')
        transcript_path.write_text(text, encoding='utf-8')
        videos.append({**video, 'transcript_path': str(transcript_path.resolve())})
    manifest_path.write_text(json.dumps({'run_id': args.run_id, 'videos': videos}), encoding='utf-8')


if __name__ == "__main__":
    main()
