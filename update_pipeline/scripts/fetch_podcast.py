#!/usr/bin/env python3
"""
fetch_podcast.py
Standalone adjacent podcast ingestion module for Watchlist Automation Pipeline.
Discovers episodes from a public Simplecast HTTPS RSS feed using fixed UTC selection
(7-day all; 14-day explicit widen newest five), streams bounded public Simplecast
HTTPS audio into temporary local storage, and transcribes episodes via an isolated
local faster-whisper adapter into timestamped per-episode text with explicit failure
diagnostics.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime
import email.utils
import hashlib
import ipaddress
import json
import math
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import xml.etree.ElementTree as ET

import requests

DEFAULT_SIMPLECAST_FEED_URL = "https://feeds.simplecast.com/QeVni9a0"
ALLOWED_SIMPLECAST_DOMAINS = ("simplecast.com", "simplecastaudio.com")
ALLOWED_OCTET_MIME_TYPES = ("application/octet-stream", "binary/octet-stream")

DEFAULT_WINDOW_DAYS = 7
WIDENED_WINDOW_DAYS = 14
WIDENED_MAX_EPISODES = 5

DEFAULT_MAX_FEED_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_AUDIO_BYTES = 150 * 1024 * 1024
DEFAULT_FEED_TIMEOUT: tuple[float, float] = (10.0, 20.0)
DEFAULT_AUDIO_TIMEOUT: tuple[float, float] = (10.0, 60.0)
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_AUDIO_CHUNK_BYTES = 65536

DEFAULT_WHISPER_MODEL = "base.en"
USER_AGENT = "WatchlistPodcastFetcher/1.0"

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SAFE_EPISODE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
ISO_DATETIME_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]")
ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
XML_ENTITY_DECL_RE = re.compile(rb"<!ENTITY\b", re.IGNORECASE)
REMOTE_MODEL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


class PodcastExtractionError(RuntimeError):
    """Structured base exception providing explicit failure diagnostics."""

    default_stage = "podcast_extraction"

    def __init__(
        self,
        *,
        failure_category: str,
        detail: str,
        stage: str | None = None,
        episode_id: str | None = None,
        url: str | None = None,
    ) -> None:
        self.failure_category = failure_category
        self.stage = stage or self.default_stage
        self.detail = detail
        self.episode_id = episode_id
        self.url = sanitize_url_for_diagnostic(url)

        parts = [f"[{self.failure_category}] ({self.stage}) {self.detail}"]
        if self.episode_id:
            parts.append(f"episode_id={self.episode_id}")
        if self.url:
            parts.append(f"url={self.url}")
        super().__init__(" | ".join(parts))

    def to_diagnostic_dict(self) -> dict[str, Any]:
        return {
            "failure_category": self.failure_category,
            "stage": self.stage,
            "message": self.detail,
            "episode_id": self.episode_id,
            "url": self.url,
        }


class PodcastSelectionError(PodcastExtractionError):
    """Failure diagnostic raised during fixed UTC window validation or selection."""

    default_stage = "selection"


class PodcastFeedError(PodcastExtractionError):
    """Failure diagnostic raised during Simplecast RSS discovery or XML parsing."""

    default_stage = "feed_discovery"


class PodcastAudioError(PodcastExtractionError):
    """Failure diagnostic raised during Simplecast HTTPS audio validation or streaming."""

    default_stage = "audio_download"


class PodcastTranscriptionError(PodcastExtractionError):
    """Failure diagnostic raised by the isolated local faster-whisper adapter."""

    default_stage = "transcription"


@dataclass(frozen=True)
class PodcastEpisode:
    """Normalized Simplecast RSS episode record with UTC publication timestamp."""

    episode_id: str
    guid: str
    title: str
    published_utc: datetime.datetime
    audio_url: str
    link: str
    enclosure_type: str | None = None
    enclosure_length: int | None = None

    def to_metadata_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "guid": self.guid,
            "title": self.title,
            "published": self.published_utc.isoformat(),
            "audio_url": self.audio_url,
            "link": self.link,
            "enclosure_type": self.enclosure_type,
            "enclosure_length": self.enclosure_length,
        }


@dataclass(frozen=True)
class DownloadedAudio:
    """Metadata for a bounded public Simplecast HTTPS audio download."""

    path: Path
    byte_size: int
    content_type: str
    final_url: str


@dataclass(frozen=True)
class TranscriptSegment:
    """Single timestamped transcription span in seconds."""

    start_seconds: float
    end_seconds: float
    text: str


@dataclass(frozen=True)
class EpisodeTranscriptResult:
    """Formatted per-episode timestamped transcript output from local transcription."""

    text: str
    segments: tuple[TranscriptSegment, ...]
    extraction_method: str
    language: str | None = None
    duration_seconds: float | None = None


def sanitize_url_for_diagnostic(raw_url: str | None) -> str | None:
    """Redact credentials, query parameters, and fragments from diagnostic URLs."""
    if raw_url is None:
        return None
    candidate = str(raw_url).strip()
    if not candidate:
        return None
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        return "<malformed-url>"
    if not parsed.scheme and not parsed.netloc:
        return candidate[:120]
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port not in (None, 443) else host
    return urllib.parse.urlunsplit((parsed.scheme.lower(), netloc, parsed.path, "", ""))


def _is_allowed_simplecast_hostname(hostname: str) -> bool:
    if not hostname:
        return False
    try:
        ipaddress.ip_address(hostname)
        return False
    except ValueError:
        pass
    return any(
        hostname == domain or hostname.endswith(f".{domain}")
        for domain in ALLOWED_SIMPLECAST_DOMAINS
    )


def validate_simplecast_https_url(
    url: str,
    *,
    purpose: str = "audio",
    require_non_root_path: bool = True,
    episode_id: str | None = None,
) -> str:
    """Validate that a URL is an unauthenticated public Simplecast HTTPS resource."""
    error_cls = PodcastFeedError if purpose == "feed" else PodcastAudioError
    category = "UNSAFE_FEED_URL" if purpose == "feed" else "UNSAFE_AUDIO_URL"

    if not isinstance(url, str) or not url.strip():
        raise error_cls(
            failure_category=category,
            detail=f"Empty or non-string Simplecast {purpose} URL",
            episode_id=episode_id,
            url=str(url) if url is not None else None,
        )

    cleaned = url.strip()
    if any(ord(ch) <= 32 or ord(ch) == 127 or ch == "\\" for ch in cleaned):
        raise error_cls(
            failure_category=category,
            detail=f"Unsafe control, whitespace, or backslash characters in {purpose} URL",
            episode_id=episode_id,
            url=cleaned,
        )

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise error_cls(
            failure_category=category,
            detail=f"Malformed {purpose} URL: {exc}",
            episode_id=episode_id,
            url=cleaned,
        ) from exc

    if parsed.scheme.lower() != "https":
        raise error_cls(
            failure_category=category,
            detail=f"Simplecast {purpose} URL must use HTTPS (got {parsed.scheme or 'missing'!r})",
            episode_id=episode_id,
            url=cleaned,
        )

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise error_cls(
            failure_category=category,
            detail=f"Embedded credentials are forbidden in public Simplecast {purpose} URL",
            episode_id=episode_id,
            url=cleaned,
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise error_cls(
            failure_category=category,
            detail=f"Invalid port in Simplecast {purpose} URL",
            episode_id=episode_id,
            url=cleaned,
        ) from exc

    if port not in (None, 443):
        raise error_cls(
            failure_category=category,
            detail=f"Non-standard HTTPS port {port} is forbidden for public Simplecast {purpose} URL",
            episode_id=episode_id,
            url=cleaned,
        )

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not _is_allowed_simplecast_hostname(hostname):
        raise error_cls(
            failure_category=category,
            detail=f"Host {hostname or '<empty>'!r} is not an allowed public Simplecast domain",
            episode_id=episode_id,
            url=cleaned,
        )

    if require_non_root_path and parsed.path in ("", "/"):
        raise error_cls(
            failure_category=category,
            detail=f"Simplecast {purpose} URL must specify a non-root resource path",
            episode_id=episode_id,
            url=cleaned,
        )

    return cleaned


def normalize_episode_id(raw_guid: str) -> str:
    """Derive a path-safe deterministic episode identifier from an RSS GUID."""
    cleaned = raw_guid.strip()
    if not cleaned:
        raise PodcastFeedError(
            failure_category="INCOMPLETE_FEED_ITEM",
            detail="RSS item GUID cannot be empty",
        )
    if SAFE_EPISODE_ID_RE.fullmatch(cleaned):
        return cleaned
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", cleaned).strip("-_")[:48] or "episode"
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    return f"{slug}-{digest}"


def parse_iso_utc_timestamp(raw_value: str, *, field_name: str = "now_utc") -> datetime.datetime:
    """Parse an explicit timezone-aware ISO-8601 timestamp and normalize to UTC."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise PodcastSelectionError(
            failure_category="INVALID_REFERENCE_CLOCK",
            detail=f"{field_name} must be a non-empty ISO-8601 UTC timestamp",
        )
    text = raw_value.strip()
    if ISO_DATE_ONLY_RE.fullmatch(text):
        raise PodcastSelectionError(
            failure_category="NAIVE_REFERENCE_CLOCK",
            detail=f"{field_name} must include time and explicit UTC/timezone offset: {raw_value!r}",
        )
    iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.datetime.fromisoformat(iso_candidate)
    except ValueError as exc:
        raise PodcastSelectionError(
            failure_category="INVALID_REFERENCE_CLOCK",
            detail=f"Invalid ISO-8601 timestamp for {field_name}: {raw_value!r}",
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise PodcastSelectionError(
            failure_category="NAIVE_REFERENCE_CLOCK",
            detail=f"{field_name} must be timezone-aware: {raw_value!r}",
        )
    return parsed.astimezone(datetime.timezone.utc)


def ensure_aware_utc(dt_value: datetime.datetime, *, field_name: str = "now_utc") -> datetime.datetime:
    """Ensure a datetime object is timezone-aware and converted to UTC."""
    if not isinstance(dt_value, datetime.datetime) or isinstance(dt_value, bool):
        raise PodcastSelectionError(
            failure_category="INVALID_REFERENCE_CLOCK",
            detail=f"{field_name} must be a datetime.datetime instance",
        )
    if dt_value.tzinfo is None or dt_value.utcoffset() is None:
        raise PodcastSelectionError(
            failure_category="NAIVE_REFERENCE_CLOCK",
            detail=f"{field_name} must be timezone-aware UTC",
        )
    return dt_value.astimezone(datetime.timezone.utc)


_ISO_UNKNOWN_OFFSET_RE = re.compile(r"[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?-00(?::?00)?$")
_RFC822_TRAILING_COMMENT_RE = re.compile(r"(?:\s*\([^()]*\))+\s*$")
_RFC822_VALID_TZ_RE = re.compile(
    r"(?:[+-](?:[01]\d|2[0-3])[0-5]\d|(?<![A-Za-z])(?:UT|UTC|GMT|Z|EST|EDT|CST|CDT|MST|MDT|PST|PDT|AST|ADT))$",
    re.IGNORECASE,
)


def parse_rss_pubdate_utc(
    raw_pubdate: str,
    *,
    episode_id: str | None = None,
) -> datetime.datetime:
    """Parse an RSS pubDate (RFC 2822 or ISO-8601) with mandatory valid timezone offset into UTC."""
    if not isinstance(raw_pubdate, str) or not raw_pubdate.strip():
        raise PodcastFeedError(
            failure_category="UNDATED_FEED_ITEM",
            detail="RSS item is missing pubDate",
            episode_id=episode_id,
        )

    text = raw_pubdate.strip()
    if ISO_DATE_ONLY_RE.fullmatch(text):
        raise PodcastFeedError(
            failure_category="UNDATED_FEED_ITEM",
            detail=f"RSS item pubDate lacks time and timezone: {raw_pubdate!r}",
            episode_id=episode_id,
        )

    if ISO_DATETIME_PREFIX_RE.match(text):
        if _ISO_UNKNOWN_OFFSET_RE.search(text):
            raise PodcastFeedError(
                failure_category="UNDATED_FEED_ITEM",
                detail=f"RSS item pubDate uses unknown local offset: {raw_pubdate!r}",
                episode_id=episode_id,
            )
        iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.datetime.fromisoformat(iso_candidate)
        except ValueError as exc:
            raise PodcastFeedError(
                failure_category="UNDATED_FEED_ITEM",
                detail=f"Invalid ISO-8601 RSS pubDate: {raw_pubdate!r}",
                episode_id=episode_id,
            ) from exc
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise PodcastFeedError(
                failure_category="UNDATED_FEED_ITEM",
                detail=f"RSS item pubDate lacks explicit timezone: {raw_pubdate!r}",
                episode_id=episode_id,
            )
        return dt.astimezone(datetime.timezone.utc)

    uncommented = _RFC822_TRAILING_COMMENT_RE.sub("", text).strip()
    tz_match = _RFC822_VALID_TZ_RE.search(uncommented)
    if tz_match is None or tz_match.group(0) == "-0000":
        raise PodcastFeedError(
            failure_category="UNDATED_FEED_ITEM",
            detail=f"RSS item pubDate lacks valid timezone offset: {raw_pubdate!r}",
            episode_id=episode_id,
        )

    tz_tuple = email.utils.parsedate_tz(uncommented)
    if tz_tuple is None or tz_tuple[9] is None:
        raise PodcastFeedError(
            failure_category="UNDATED_FEED_ITEM",
            detail=f"RSS item pubDate is unparseable or lacks timezone: {raw_pubdate!r}",
            episode_id=episode_id,
        )

    try:
        dt = email.utils.parsedate_to_datetime(uncommented)
    except (TypeError, ValueError) as exc:
        raise PodcastFeedError(
            failure_category="UNDATED_FEED_ITEM",
            detail=f"Invalid calendar date in RSS pubDate: {raw_pubdate!r}",
            episode_id=episode_id,
        ) from exc

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise PodcastFeedError(
            failure_category="UNDATED_FEED_ITEM",
            detail=f"RSS item pubDate lacks valid timezone offset: {raw_pubdate!r}",
            episode_id=episode_id,
        )

    return dt.astimezone(datetime.timezone.utc)


def _open_bounded_simplecast_stream(
    url: str,
    *,
    purpose: str,
    accept_header: str,
    timeout: tuple[float, float],
    max_redirects: int,
    episode_id: str | None = None,
    session: Any = None,
) -> tuple[Any, str]:
    """Open an HTTPS response stream on Simplecast while validating every redirect hop."""
    error_cls = PodcastFeedError if purpose == "feed" else PodcastAudioError
    fetch_fail_cat = "FEED_FETCH_FAILED" if purpose == "feed" else "AUDIO_FETCH_FAILED"
    redirect_invalid_cat = "FEED_REDIRECT_INVALID" if purpose == "feed" else "AUDIO_REDIRECT_INVALID"
    redirect_limit_cat = (
        "FEED_REDIRECT_LIMIT_EXCEEDED" if purpose == "feed" else "AUDIO_REDIRECT_LIMIT_EXCEEDED"
    )

    current_url = validate_simplecast_https_url(
        url,
        purpose=purpose,
        require_non_root_path=True,
        episode_id=episode_id,
    )
    http_get = session.get if session is not None else requests.get

    for hop in range(max_redirects + 1):
        try:
            resp = http_get(
                current_url,
                headers={"User-Agent": USER_AGENT, "Accept": accept_header},
                stream=True,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise error_cls(
                failure_category=fetch_fail_cat,
                detail=f"Network error fetching Simplecast {purpose}: {exc}",
                episode_id=episode_id,
                url=current_url,
            ) from exc

        status_code = getattr(resp, "status_code", None)
        if status_code in (301, 302, 303, 307, 308):
            location = (resp.headers.get("Location") or "").strip() if getattr(resp, "headers", None) else ""
            resp.close()
            if not location:
                raise error_cls(
                    failure_category=redirect_invalid_cat,
                    detail=f"HTTP {status_code} redirect missing Location header",
                    episode_id=episode_id,
                    url=current_url,
                )
            if hop >= max_redirects:
                raise error_cls(
                    failure_category=redirect_limit_cat,
                    detail=f"Exceeded maximum redirects ({max_redirects}) fetching Simplecast {purpose}",
                    episode_id=episode_id,
                    url=current_url,
                )
            resolved_next = urllib.parse.urljoin(current_url, location)
            current_url = validate_simplecast_https_url(
                resolved_next,
                purpose=purpose,
                require_non_root_path=True,
                episode_id=episode_id,
            )
            continue

        if status_code != 200:
            resp.close()
            raise error_cls(
                failure_category=fetch_fail_cat,
                detail=f"Unexpected HTTP status {status_code} fetching Simplecast {purpose}",
                episode_id=episode_id,
                url=current_url,
            )

        return resp, current_url

    raise error_cls(
        failure_category=redirect_limit_cat,
        detail=f"Exceeded maximum redirects ({max_redirects})",
        episode_id=episode_id,
        url=current_url,
    )


def fetch_feed_xml(
    feed_url: str = DEFAULT_SIMPLECAST_FEED_URL,
    *,
    max_bytes: int = DEFAULT_MAX_FEED_BYTES,
    timeout: tuple[float, float] = DEFAULT_FEED_TIMEOUT,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    session: Any = None,
) -> bytes:
    """Fetch bounded Simplecast RSS XML over validated public HTTPS."""
    if max_bytes <= 0:
        raise PodcastFeedError(
            failure_category="FEED_SIZE_EXCEEDED",
            detail="max_bytes for feed XML must be positive",
            url=feed_url,
        )

    resp, final_url = _open_bounded_simplecast_stream(
        feed_url,
        purpose="feed",
        accept_header="application/rss+xml, application/xml, text/xml;q=0.9",
        timeout=timeout,
        max_redirects=max_redirects,
        session=session,
    )
    try:
        raw_len = (resp.headers.get("Content-Length") or "").strip() if getattr(resp, "headers", None) else ""
        if raw_len:
            try:
                declared_len = int(raw_len)
            except ValueError as exc:
                raise PodcastFeedError(
                    failure_category="FEED_FETCH_FAILED",
                    detail=f"Malformed feed Content-Length header: {raw_len!r}",
                    url=final_url,
                ) from exc
            if declared_len > max_bytes:
                raise PodcastFeedError(
                    failure_category="FEED_SIZE_EXCEEDED",
                    detail=f"Feed Content-Length ({declared_len}) exceeds limit ({max_bytes} bytes)",
                    url=final_url,
                )

        chunks: list[bytes] = []
        total = 0
        try:
            for chunk in resp.iter_content(chunk_size=DEFAULT_AUDIO_CHUNK_BYTES):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise PodcastFeedError(
                        failure_category="FEED_SIZE_EXCEEDED",
                        detail=f"Feed XML stream exceeded limit ({max_bytes} bytes)",
                        url=final_url,
                    )
                chunks.append(bytes(chunk))
        except requests.RequestException as exc:
            raise PodcastFeedError(
                failure_category="FEED_FETCH_FAILED",
                detail=f"Network error streaming Simplecast feed XML: {exc}",
                url=final_url,
            ) from exc

        payload = b"".join(chunks)
        if not payload.strip():
            raise PodcastFeedError(
                failure_category="INVALID_FEED_XML",
                detail="Simplecast RSS response body is empty",
                url=final_url,
            )
        return payload
    finally:
        resp.close()


def parse_simplecast_feed_xml(xml_bytes: bytes) -> dict[str, Any]:
    """Parse and strictly validate Simplecast RSS 2.0 XML entries and feed bounds."""
    if not isinstance(xml_bytes, (bytes, bytearray)) or not bytes(xml_bytes).strip():
        raise PodcastFeedError(
            failure_category="INVALID_FEED_XML",
            detail="Feed XML payload is empty",
        )
    if XML_ENTITY_DECL_RE.search(xml_bytes):
        raise PodcastFeedError(
            failure_category="INVALID_FEED_XML",
            detail="XML entity declarations are forbidden in Simplecast RSS feeds",
        )

    try:
        root = ET.fromstring(bytes(xml_bytes))
    except ET.ParseError as exc:
        raise PodcastFeedError(
            failure_category="INVALID_FEED_XML",
            detail=f"Malformed RSS XML: {exc}",
        ) from exc

    if root.tag != "rss":
        raise PodcastFeedError(
            failure_category="INVALID_FEED_FORMAT",
            detail=f"Expected RSS 2.0 <rss> root element, got {root.tag!r}",
        )

    channel = root.find("channel")
    if channel is None:
        raise PodcastFeedError(
            failure_category="INVALID_FEED_FORMAT",
            detail="RSS feed is missing <channel> element",
        )

    episodes: list[PodcastEpisode] = []
    oldest_dt: datetime.datetime | None = None
    newest_dt: datetime.datetime | None = None

    for idx, item in enumerate(channel.findall("item"), start=1):
        title = (item.findtext("title") or "").strip()
        guid = (item.findtext("guid") or "").strip()
        pub_raw = (item.findtext("pubDate") or "").strip()
        enclosure = item.find("enclosure")
        audio_url_raw = (enclosure.attrib.get("url", "") if enclosure is not None else "").strip()

        if not title or not guid or not pub_raw or enclosure is None or not audio_url_raw:
            raise PodcastFeedError(
                failure_category="INCOMPLETE_FEED_ITEM",
                detail=f"RSS item #{idx} missing required title, guid, pubDate, or enclosure url",
                episode_id=guid or None,
            )

        episode_id = normalize_episode_id(guid)
        published_utc = parse_rss_pubdate_utc(pub_raw, episode_id=episode_id)
        audio_url = validate_simplecast_https_url(
            audio_url_raw,
            purpose="audio",
            require_non_root_path=True,
            episode_id=episode_id,
        )

        link_raw = (item.findtext("link") or "").strip()
        link = link_raw or audio_url
        enc_type = (enclosure.attrib.get("type") or "").strip() or None
        enc_length_raw = (enclosure.attrib.get("length") or "").strip()
        enc_length: int | None = None
        if enc_length_raw.isdigit():
            parsed_len = int(enc_length_raw)
            if parsed_len > 0:
                enc_length = parsed_len

        if oldest_dt is None or published_utc < oldest_dt:
            oldest_dt = published_utc
        if newest_dt is None or published_utc > newest_dt:
            newest_dt = published_utc

        episodes.append(
            PodcastEpisode(
                episode_id=episode_id,
                guid=guid,
                title=title,
                published_utc=published_utc,
                audio_url=audio_url,
                link=link,
                enclosure_type=enc_type,
                enclosure_length=enc_length,
            )
        )

    return {
        "episodes": episodes,
        "feed_entry_count": len(episodes),
        "oldest_feed_published": oldest_dt.isoformat() if oldest_dt is not None else None,
        "newest_feed_published": newest_dt.isoformat() if newest_dt is not None else None,
    }


def select_episodes_fixed_utc(
    episodes: Sequence[PodcastEpisode],
    *,
    now_utc: datetime.datetime,
    widen_14d: bool = False,
) -> dict[str, Any]:
    """
    Fixed UTC episode selection policy:
    - Default (widen_14d=False): 7-day window [now_utc - 7d, now_utc], ALL matching episodes.
    - Explicit widen (widen_14d=True): 14-day window [now_utc - 14d, now_utc], NEWEST FIVE episodes.
    - Selection-scoped duplicate validation: historical duplicate GUID/episode_id groups outside
      [cutoff_utc, now_utc] do not block selection, but fail closed with DUPLICATE_EPISODE_ID
      if any record in a duplicate group is eligible for the requested window.
    """
    if not isinstance(widen_14d, bool):
        raise PodcastSelectionError(
            failure_category="INVALID_SELECTION_MODE",
            detail="widen_14d must be an explicit boolean",
        )

    anchor_utc = ensure_aware_utc(now_utc, field_name="now_utc")
    window_days = WIDENED_WINDOW_DAYS if widen_14d else DEFAULT_WINDOW_DAYS
    selection_mode = "14d_widen_newest_5" if widen_14d else "7d_all"
    cutoff_utc = anchor_utc - datetime.timedelta(days=window_days)

    episode_id_counts: dict[str, int] = {}
    guid_counts: dict[str, int] = {}
    matching: list[PodcastEpisode] = []
    for ep in episodes:
        ep_utc = ensure_aware_utc(ep.published_utc, field_name=f"episode[{ep.episode_id}].published_utc")
        id_key = ep.episode_id.strip() if isinstance(ep.episode_id, str) else ""
        if not id_key:
            raise PodcastSelectionError(
                failure_category="INCOMPLETE_FEED_ITEM",
                detail="Episode record is missing a valid episode_id",
            )
        cleaned_guid = ep.guid.strip() if isinstance(ep.guid, str) else ""
        ep_id_keys = {id_key}
        if cleaned_guid:
            guid_counts[cleaned_guid] = guid_counts.get(cleaned_guid, 0) + 1
            ep_id_keys.add(normalize_episode_id(cleaned_guid))
        for key in ep_id_keys:
            episode_id_counts[key] = episode_id_counts.get(key, 0) + 1

        if cutoff_utc <= ep_utc <= anchor_utc:
            matching.append(ep)

    # Deterministic newest-first ordering; tie-break by episode_id ascending.
    ordered = sorted(matching, key=lambda ep: ep.episode_id)
    ordered.sort(key=lambda ep: ep.published_utc, reverse=True)

    for ep in ordered:
        id_key = ep.episode_id.strip()
        cleaned_guid = ep.guid.strip() if isinstance(ep.guid, str) else ""
        ep_id_keys = {id_key}
        if cleaned_guid:
            ep_id_keys.add(normalize_episode_id(cleaned_guid))
        dup_count = max(
            max(episode_id_counts[key] for key in ep_id_keys),
            guid_counts.get(cleaned_guid, 0),
        )
        if dup_count > 1:
            raise PodcastSelectionError(
                failure_category="DUPLICATE_EPISODE_ID",
                detail=(
                    f"Duplicate RSS item identifier eligible for {window_days}d selection window: "
                    f"{cleaned_guid or id_key!r} ({dup_count} records in feed)"
                ),
                episode_id=id_key,
            )

    if widen_14d:
        ordered = ordered[:WIDENED_MAX_EPISODES]

    return {
        "episodes": ordered,
        "selection_mode": selection_mode,
        "window_days": window_days,
        "widen_14d": widen_14d,
        "reference_now_utc": anchor_utc.isoformat(),
        "cutoff_utc": cutoff_utc.isoformat(),
    }


def fetch_recent_podcast_episodes_with_metadata(
    *,
    feed_url: str = DEFAULT_SIMPLECAST_FEED_URL,
    now_utc: datetime.datetime | None = None,
    widen_14d: bool = False,
    max_feed_bytes: int = DEFAULT_MAX_FEED_BYTES,
    session: Any = None,
) -> dict[str, Any]:
    """Fetch Simplecast RSS feed once and apply fixed UTC episode selection."""
    anchor_utc = (
        datetime.datetime.now(datetime.timezone.utc)
        if now_utc is None
        else ensure_aware_utc(now_utc, field_name="now_utc")
    )
    if not isinstance(widen_14d, bool):
        raise PodcastSelectionError(
            failure_category="INVALID_SELECTION_MODE",
            detail="widen_14d must be an explicit boolean",
        )

    validated_feed_url = validate_simplecast_https_url(
        feed_url,
        purpose="feed",
        require_non_root_path=True,
    )
    xml_bytes = fetch_feed_xml(
        validated_feed_url,
        max_bytes=max_feed_bytes,
        session=session,
    )
    parsed_feed = parse_simplecast_feed_xml(xml_bytes)
    selected = select_episodes_fixed_utc(
        parsed_feed["episodes"],
        now_utc=anchor_utc,
        widen_14d=widen_14d,
    )
    return {
        "feed_url": validated_feed_url,
        "feed_entry_count": parsed_feed["feed_entry_count"],
        "oldest_feed_published": parsed_feed["oldest_feed_published"],
        "newest_feed_published": parsed_feed["newest_feed_published"],
        **selected,
    }


def fetch_recent_podcast_episodes(
    *,
    feed_url: str = DEFAULT_SIMPLECAST_FEED_URL,
    now_utc: datetime.datetime | None = None,
    widen_14d: bool = False,
    max_feed_bytes: int = DEFAULT_MAX_FEED_BYTES,
    session: Any = None,
) -> list[PodcastEpisode]:
    """Convenience helper returning selected PodcastEpisode items."""
    return fetch_recent_podcast_episodes_with_metadata(
        feed_url=feed_url,
        now_utc=now_utc,
        widen_14d=widen_14d,
        max_feed_bytes=max_feed_bytes,
        session=session,
    )["episodes"]


def _is_allowed_audio_content_type(raw_content_type: str) -> bool:
    media_type = raw_content_type.split(";", 1)[0].strip().lower()
    if not media_type:
        return False
    return media_type.startswith("audio/") or media_type in ALLOWED_OCTET_MIME_TYPES


def download_episode_audio(
    audio_url: str,
    dest_path: Path,
    *,
    episode_id: str | None = None,
    max_bytes: int = DEFAULT_MAX_AUDIO_BYTES,
    timeout: tuple[float, float] = DEFAULT_AUDIO_TIMEOUT,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    chunk_size: int = DEFAULT_AUDIO_CHUNK_BYTES,
    session: Any = None,
) -> DownloadedAudio:
    """Stream bounded public Simplecast HTTPS audio into dest_path with strict cleanup on error."""
    if max_bytes <= 0:
        raise PodcastAudioError(
            failure_category="AUDIO_SIZE_EXCEEDED",
            detail="max_bytes for audio download must be positive",
            episode_id=episode_id,
            url=audio_url,
        )

    resp, final_url = _open_bounded_simplecast_stream(
        audio_url,
        purpose="audio",
        accept_header="audio/*, application/octet-stream;q=0.8",
        timeout=timeout,
        max_redirects=max_redirects,
        episode_id=episode_id,
        session=session,
    )
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        raw_ct = (resp.headers.get("Content-Type") or "").strip() if getattr(resp, "headers", None) else ""
        if not _is_allowed_audio_content_type(raw_ct):
            raise PodcastAudioError(
                failure_category="INVALID_AUDIO_CONTENT_TYPE",
                detail=f"Disallowed or missing audio Content-Type {raw_ct or '<missing>'!r}",
                episode_id=episode_id,
                url=final_url,
            )
        media_type = raw_ct.split(";", 1)[0].strip().lower()

        declared_len: int | None = None
        raw_len = (resp.headers.get("Content-Length") or "").strip() if getattr(resp, "headers", None) else ""
        if raw_len:
            try:
                declared_len = int(raw_len)
            except ValueError as exc:
                raise PodcastAudioError(
                    failure_category="AUDIO_FETCH_FAILED",
                    detail=f"Malformed audio Content-Length header: {raw_len!r}",
                    episode_id=episode_id,
                    url=final_url,
                ) from exc
            if declared_len < 0:
                raise PodcastAudioError(
                    failure_category="AUDIO_FETCH_FAILED",
                    detail=f"Negative audio Content-Length header: {declared_len}",
                    episode_id=episode_id,
                    url=final_url,
                )
            if declared_len == 0:
                raise PodcastAudioError(
                    failure_category="EMPTY_AUDIO_PAYLOAD",
                    detail="Audio response declared Content-Length of 0 bytes",
                    episode_id=episode_id,
                    url=final_url,
                )
            if declared_len > max_bytes:
                raise PodcastAudioError(
                    failure_category="AUDIO_SIZE_EXCEEDED",
                    detail=f"Audio Content-Length ({declared_len}) exceeds limit ({max_bytes} bytes)",
                    episode_id=episode_id,
                    url=final_url,
                )

        total_bytes = 0
        try:
            with dest_path.open("wb") as handle:
                for chunk in resp.iter_content(chunk_size=chunk_size):
                    if not chunk:
                        continue
                    data = bytes(chunk)
                    total_bytes += len(data)
                    if total_bytes > max_bytes:
                        raise PodcastAudioError(
                            failure_category="AUDIO_SIZE_EXCEEDED",
                            detail=f"Audio stream exceeded max_bytes limit ({max_bytes} bytes)",
                            episode_id=episode_id,
                            url=final_url,
                        )
                    handle.write(data)
        except requests.RequestException as exc:
            raise PodcastAudioError(
                failure_category="AUDIO_FETCH_FAILED",
                detail=f"Network error streaming Simplecast audio: {exc}",
                episode_id=episode_id,
                url=final_url,
            ) from exc

        if total_bytes == 0:
            raise PodcastAudioError(
                failure_category="EMPTY_AUDIO_PAYLOAD",
                detail="Downloaded Simplecast audio stream was empty (0 bytes)",
                episode_id=episode_id,
                url=final_url,
            )

        if declared_len is not None and total_bytes != declared_len:
            raise PodcastAudioError(
                failure_category="TRUNCATED_AUDIO_PAYLOAD",
                detail=f"Downloaded {total_bytes} bytes but Content-Length declared {declared_len} bytes",
                episode_id=episode_id,
                url=final_url,
            )

        return DownloadedAudio(
            path=dest_path,
            byte_size=total_bytes,
            content_type=media_type,
            final_url=final_url,
        )
    except BaseException:
        dest_path.unlink(missing_ok=True)
        raise
    finally:
        resp.close()


def format_timestamp_hms(seconds: float) -> str:
    """Format non-negative seconds as fixed zero-padded HH:MM:SS."""
    total_seconds = int(math.floor(max(0.0, seconds)))
    hours, rem = divmod(total_seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _validate_and_normalize_segment(
    start_raw: Any,
    end_raw: Any,
    text_raw: Any,
    *,
    episode_id: str | None = None,
) -> TranscriptSegment | None:
    if (
        isinstance(start_raw, bool)
        or isinstance(end_raw, bool)
        or not isinstance(start_raw, (int, float))
        or not isinstance(end_raw, (int, float))
    ):
        raise PodcastTranscriptionError(
            failure_category="INVALID_SEGMENT_TIMESTAMPS",
            detail=f"Non-numeric segment timestamps: start={start_raw!r}, end={end_raw!r}",
            episode_id=episode_id,
        )

    start_val = float(start_raw)
    end_val = float(end_raw)
    if not math.isfinite(start_val) or not math.isfinite(end_val):
        raise PodcastTranscriptionError(
            failure_category="INVALID_SEGMENT_TIMESTAMPS",
            detail=f"Non-finite segment timestamps: start={start_val!r}, end={end_val!r}",
            episode_id=episode_id,
        )
    if start_val < -1e-3 or end_val < -1e-3 or end_val + 1e-3 < start_val:
        raise PodcastTranscriptionError(
            failure_category="INVALID_SEGMENT_TIMESTAMPS",
            detail=f"Out-of-range segment span: start={start_val}, end={end_val}",
            episode_id=episode_id,
        )

    clamped_start = max(0.0, start_val)
    clamped_end = max(clamped_start, end_val)

    if not isinstance(text_raw, str):
        raise PodcastTranscriptionError(
            failure_category="TRANSCRIPTION_FAILED",
            detail=f"Segment text must be a string, got {type(text_raw).__name__}",
            episode_id=episode_id,
        )

    normalized_text = " ".join(text_raw.split())
    if not normalized_text:
        return None

    return TranscriptSegment(
        start_seconds=clamped_start,
        end_seconds=clamped_end,
        text=normalized_text,
    )


def format_timestamped_segments(
    segments: Sequence[TranscriptSegment],
    *,
    episode_id: str | None = None,
) -> str:
    """Format validated TranscriptSegment records into timestamped per-episode lines."""
    lines: list[str] = []
    for seg in segments:
        validated = _validate_and_normalize_segment(
            seg.start_seconds,
            seg.end_seconds,
            seg.text,
            episode_id=episode_id,
        )
        if validated is None:
            continue
        start_str = format_timestamp_hms(validated.start_seconds)
        end_str = format_timestamp_hms(validated.end_seconds)
        lines.append(f"[{start_str} - {end_str}] {validated.text}")

    if not lines:
        raise PodcastTranscriptionError(
            failure_category="EMPTY_TRANSCRIPT",
            detail="Transcription produced zero non-empty speech segments",
            episode_id=episode_id,
        )

    return "\n".join(lines)


class LocalFasterWhisperAdapter:
    """Isolated local faster-whisper adapter (never performs remote model downloads)."""

    extraction_method = "faster-whisper-local"

    def __init__(
        self,
        model_size_or_path: str = DEFAULT_WHISPER_MODEL,
        *,
        device: str = "cpu",
        compute_type: str = "int8",
        beam_size: int = 5,
        vad_filter: bool = True,
        download_root: str | Path | None = None,
        model_factory: Callable[..., Any] | None = None,
    ) -> None:
        if not isinstance(model_size_or_path, str) or not model_size_or_path.strip():
            raise PodcastTranscriptionError(
                failure_category="INVALID_MODEL_SPEC",
                detail="faster-whisper model_size_or_path must be a non-empty string",
            )
        cleaned_spec = model_size_or_path.strip()
        if REMOTE_MODEL_SCHEME_RE.match(cleaned_spec):
            raise PodcastTranscriptionError(
                failure_category="INVALID_MODEL_SPEC",
                detail=f"Remote URL model spec is forbidden for local faster-whisper: {cleaned_spec!r}",
            )

        self.model_size_or_path = cleaned_spec
        self.device = device
        self.compute_type = compute_type
        self.beam_size = beam_size
        self.vad_filter = vad_filter
        self.download_root = str(download_root) if download_root is not None else None
        self._model_factory = model_factory
        self._model: Any = None

    def _resolve_model_factory(self) -> Callable[..., Any]:
        if self._model_factory is not None:
            return self._model_factory
        try:
            import faster_whisper  # type: ignore[import-not-found]
        except ImportError as exc:
            raise PodcastTranscriptionError(
                failure_category="FASTER_WHISPER_UNAVAILABLE",
                detail="faster-whisper package is not installed in the local Python environment",
            ) from exc

        whisper_cls = getattr(faster_whisper, "WhisperModel", None)
        if whisper_cls is None:
            raise PodcastTranscriptionError(
                failure_category="FASTER_WHISPER_UNAVAILABLE",
                detail="faster_whisper.WhisperModel class is unavailable",
            )
        return whisper_cls

    def _get_or_load_model(self) -> Any:
        if self._model is not None:
            return self._model
        factory = self._resolve_model_factory()
        kwargs: dict[str, Any] = {
            "device": self.device,
            "compute_type": self.compute_type,
            "local_files_only": True,
        }
        if self.download_root is not None:
            kwargs["download_root"] = self.download_root
        try:
            self._model = factory(self.model_size_or_path, **kwargs)
        except PodcastExtractionError:
            raise
        except Exception as exc:
            raise PodcastTranscriptionError(
                failure_category="MODEL_LOAD_FAILED",
                detail=(
                    f"Failed to load local faster-whisper model {self.model_size_or_path!r} "
                    f"(local_files_only=True): {exc}"
                ),
            ) from exc
        return self._model

    def transcribe_audio(
        self,
        audio_path: str | Path,
        *,
        episode_id: str | None = None,
    ) -> EpisodeTranscriptResult:
        path = Path(audio_path)
        if not path.is_file() or path.stat().st_size <= 0:
            raise PodcastTranscriptionError(
                failure_category="MISSING_AUDIO_FILE",
                detail=f"Local audio file is missing or empty: {path}",
                episode_id=episode_id,
            )

        model = self._get_or_load_model()
        try:
            raw_segments, info = model.transcribe(
                str(path),
                beam_size=self.beam_size,
                vad_filter=self.vad_filter,
            )
            normalized_segments: list[TranscriptSegment] = []
            for raw_seg in raw_segments:
                validated = _validate_and_normalize_segment(
                    getattr(raw_seg, "start", None),
                    getattr(raw_seg, "end", None),
                    getattr(raw_seg, "text", None),
                    episode_id=episode_id,
                )
                if validated is not None:
                    normalized_segments.append(validated)
        except PodcastExtractionError:
            raise
        except Exception as exc:
            raise PodcastTranscriptionError(
                failure_category="TRANSCRIPTION_FAILED",
                detail=f"faster-whisper failed during episode transcription: {exc}",
                episode_id=episode_id,
            ) from exc

        formatted_text = format_timestamped_segments(
            normalized_segments,
            episode_id=episode_id,
        )
        language = getattr(info, "language", None) if info is not None else None
        raw_duration = getattr(info, "duration", None) if info is not None else None
        duration = (
            float(raw_duration)
            if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool)
            else None
        )
        return EpisodeTranscriptResult(
            text=formatted_text,
            segments=tuple(normalized_segments),
            extraction_method=self.extraction_method,
            language=language if isinstance(language, str) else None,
            duration_seconds=duration,
        )


def process_podcast_episodes(
    episodes: Sequence[PodcastEpisode],
    *,
    output_path: str | Path,
    manifest_path: str | Path,
    run_id: str,
    selection_metadata: Mapping[str, Any] | None = None,
    transcriber: Any = None,
    max_audio_bytes: int = DEFAULT_MAX_AUDIO_BYTES,
    session: Any = None,
) -> dict[str, Any]:
    """
    Download bounded audio, transcribe each episode via local faster-whisper adapter,
    and write per-episode timestamped files, aggregate transcript output, and JSON manifest.
    """
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"Invalid run_id: {run_id!r}")

    out_file = Path(output_path)
    man_file = Path(manifest_path)
    if out_file.resolve() == man_file.resolve():
        raise ValueError("Output and manifest must be different files")

    out_file.unlink(missing_ok=True)
    man_file.unlink(missing_ok=True)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    man_file.parent.mkdir(parents=True, exist_ok=True)

    adapter = transcriber if transcriber is not None else LocalFasterWhisperAdapter()
    written_episode_files: list[Path] = []
    aggregated_blocks: list[str] = []
    manifest_episodes: list[dict[str, Any]] = []

    try:
        with tempfile.TemporaryDirectory(prefix="simplecast_audio_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            for index, ep in enumerate(episodes, start=1):
                audio_tmp_path = tmp_root / f"{index:03d}-{ep.episode_id}.audio"
                try:
                    downloaded = download_episode_audio(
                        ep.audio_url,
                        audio_tmp_path,
                        episode_id=ep.episode_id,
                        max_bytes=max_audio_bytes,
                        session=session,
                    )
                    result = adapter.transcribe_audio(
                        downloaded.path,
                        episode_id=ep.episode_id,
                    )
                finally:
                    audio_tmp_path.unlink(missing_ok=True)

                if not isinstance(result.text, str) or not result.text.strip():
                    raise PodcastTranscriptionError(
                        failure_category="EMPTY_TRANSCRIPT",
                        detail="Transcriber returned empty per-episode text",
                        episode_id=ep.episode_id,
                    )

                episode_txt_path = man_file.parent / f"{run_id}-{ep.episode_id}.txt"
                if episode_txt_path.resolve().parent != man_file.resolve().parent:
                    raise PodcastFeedError(
                        failure_category="INCOMPLETE_FEED_ITEM",
                        detail=f"Unsafe resolved transcript filename for {ep.episode_id!r}",
                        episode_id=ep.episode_id,
                    )
                episode_txt_path.write_text(result.text + "\n", encoding="utf-8")
                written_episode_files.append(episode_txt_path)

                block = (
                    f"==================================================\n"
                    f"EPISODE TITLE: {ep.title}\n"
                    f"EPISODE ID: {ep.episode_id}\n"
                    f"PUBLISHED DATE: {ep.published_utc.isoformat()}\n"
                    f"URL: {ep.link}\n"
                    f"AUDIO URL: {ep.audio_url}\n"
                    f"EXTRACTION METHOD: {result.extraction_method}\n"
                    f"==================================================\n\n"
                    f"{result.text}\n\n"
                )
                aggregated_blocks.append(block)

                manifest_episodes.append(
                    {
                        **ep.to_metadata_dict(),
                        "audio_bytes": downloaded.byte_size,
                        "audio_content_type": downloaded.content_type,
                        "extraction_method": result.extraction_method,
                        "segment_count": len(result.segments),
                        "language": result.language,
                        "duration_seconds": result.duration_seconds,
                        "transcript_path": str(episode_txt_path.resolve()),
                    }
                )

        full_output = "\n".join(aggregated_blocks)
        out_file.write_text(full_output, encoding="utf-8")

        manifest_payload: dict[str, Any] = {"run_id": run_id}
        if selection_metadata is not None:
            for key in (
                "feed_url",
                "selection_mode",
                "window_days",
                "widen_14d",
                "reference_now_utc",
                "cutoff_utc",
                "feed_entry_count",
                "oldest_feed_published",
                "newest_feed_published",
            ):
                if key in selection_metadata:
                    manifest_payload[key] = selection_metadata[key]
        manifest_payload["episodes"] = manifest_episodes

        man_file.write_text(json.dumps(manifest_payload, indent=2), encoding="utf-8")
        return manifest_payload
    except BaseException:
        out_file.unlink(missing_ok=True)
        man_file.unlink(missing_ok=True)
        for path in written_episode_files:
            path.unlink(missing_ok=True)
        raise


def _run_self_test() -> None:
    validated = validate_simplecast_https_url(
        "https://cdn.simplecast.com/audio/episode.mp3",
        purpose="audio",
    )
    assert validated == "https://cdn.simplecast.com/audio/episode.mp3"
    anchor = parse_iso_utc_timestamp("2026-12-28T00:00:00Z")
    pub = parse_rss_pubdate_utc("Fri, 25 Dec 2026 10:00:00 -0500")
    ep = PodcastEpisode(
        episode_id="ep-self-test",
        guid="ep-self-test",
        title="Self Test Episode",
        published_utc=pub,
        audio_url=validated,
        link=validated,
    )
    selected = select_episodes_fixed_utc([ep], now_utc=anchor, widen_14d=False)
    assert len(selected["episodes"]) == 1
    formatted = format_timestamped_segments(
        [TranscriptSegment(start_seconds=0.0, end_seconds=4.2, text="Hello market.")]
    )
    assert formatted == "[00:00:00 - 00:00:04] Hello market."


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch and transcribe Simplecast podcast episodes for Watchlist Automation Pipeline"
    )
    parser.add_argument(
        "--auto-simplecast",
        action="store_true",
        help="Discover recent episodes from Simplecast RSS feed",
    )
    parser.add_argument(
        "--feed-url",
        type=str,
        default=DEFAULT_SIMPLECAST_FEED_URL,
        help="Public Simplecast HTTPS RSS feed URL",
    )
    parser.add_argument(
        "--widen-14d",
        action="store_true",
        help="Explicitly widen fixed UTC selection from 7-day all to 14-day newest five",
    )
    parser.add_argument(
        "--now-utc",
        type=str,
        default=None,
        help="Optional fixed ISO-8601 UTC reference timestamp (e.g. 2026-12-28T00:00:00Z)",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=DEFAULT_WHISPER_MODEL,
        help="Local faster-whisper model name or directory path (loaded with local_files_only=True)",
    )
    parser.add_argument(
        "--device",
        type=str,
        default="cpu",
        help="Compute device for local faster-whisper (default: cpu)",
    )
    parser.add_argument(
        "--compute-type",
        type=str,
        default="int8",
        help="Compute type for local faster-whisper (default: int8)",
    )
    parser.add_argument(
        "--max-audio-bytes",
        type=int,
        default=DEFAULT_MAX_AUDIO_BYTES,
        help="Maximum allowed bytes per episode audio stream",
    )
    parser.add_argument("--out", type=str, help="Explicit aggregate transcript output path")
    parser.add_argument("--manifest", type=str, help="Explicit JSON manifest output path")
    parser.add_argument("--run-id", type=str, help="Alphanumeric/dash/underscore run identity")
    parser.add_argument("--test", action="store_true", help="Run offline self-test and exit")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    session: Any = None,
    transcriber: Any = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.test:
        _run_self_test()
        print("Self-test passed!")
        return 0

    if not args.out or not args.manifest or not args.run_id or not RUN_ID_RE.fullmatch(args.run_id):
        parser.error("--out, --manifest and a valid --run-id are required")

    if Path(args.out).resolve() == Path(args.manifest).resolve():
        parser.error("Output and manifest must be different files")

    for target in (Path(args.out), Path(args.manifest)):
        target.unlink(missing_ok=True)

    try:
        anchor_utc = (
            parse_iso_utc_timestamp(args.now_utc, field_name="--now-utc")
            if args.now_utc is not None
            else datetime.datetime.now(datetime.timezone.utc)
        )
        discovery = fetch_recent_podcast_episodes_with_metadata(
            feed_url=args.feed_url,
            now_utc=anchor_utc,
            widen_14d=bool(args.widen_14d),
            session=session,
        )
        active_transcriber = (
            transcriber
            if transcriber is not None
            else LocalFasterWhisperAdapter(
                model_size_or_path=args.model,
                device=args.device,
                compute_type=args.compute_type,
            )
        )
        process_podcast_episodes(
            discovery["episodes"],
            output_path=args.out,
            manifest_path=args.manifest,
            run_id=args.run_id,
            selection_metadata=discovery,
            transcriber=active_transcriber,
            max_audio_bytes=args.max_audio_bytes,
            session=session,
        )
        return 0
    except PodcastExtractionError as exc:
        print(
            f"PODCAST_EXTRACTION_FAILURE {json.dumps(exc.to_diagnostic_dict(), sort_keys=True)}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
