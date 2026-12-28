"""Focused unit tests for standalone Simplecast podcast ingestion and local transcription."""

from __future__ import annotations

import datetime
import email.utils
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, Iterable

import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from update_pipeline.scripts import fetch_podcast


FIXED_NOW_UTC = datetime.datetime(2026, 12, 28, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _rfc2822(dt_value: datetime.datetime) -> str:
    return email.utils.format_datetime(dt_value)


def _build_rss_xml(items: Iterable[dict[str, Any]]) -> bytes:
    item_xml: list[str] = []
    for item in items:
        title = item.get("title", "Episode Title")
        guid = item.get("guid", "ep-1")
        pub_date = item.get("pubDate", _rfc2822(FIXED_NOW_UTC))
        audio_url = item.get("audio_url", f"https://cdn.simplecast.com/audio/{guid}.mp3")
        enc_type = item.get("type", "audio/mpeg")
        enc_len = item.get("length", "4096")
        link = item.get("link", f"https://player.simplecast.com/{guid}")
        enclosure_tag = (
            item["raw_enclosure"]
            if "raw_enclosure" in item
            else f'<enclosure url="{audio_url}" type="{enc_type}" length="{enc_len}" />'
        )
        item_xml.append(
            "<item>"
            f"<title>{title}</title>"
            f"<guid>{guid}</guid>"
            f"<pubDate>{pub_date}</pubDate>"
            f"<link>{link}</link>"
            f"{enclosure_tag}"
            "</item>"
        )
    body = "".join(item_xml)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel>'
        "<title>Investing with IBD</title>"
        f"{body}"
        "</channel></rss>"
    ).encode("utf-8")


class FakeHTTPResponse:
    """Minimal streaming HTTP response double matching requests.Response."""

    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        chunks: Iterable[bytes] = (),
    ) -> None:
        self.status_code = status_code
        self.headers = dict(headers or {})
        self._chunks = list(chunks)
        self.closed = False

    def iter_content(self, chunk_size: int = 65536):
        for chunk in self._chunks:
            yield chunk

    def close(self) -> None:
        self.closed = True


class FakeHTTPSession:
    """Deterministic URL->response router banning unexpected live network calls."""

    def __init__(self, routes: dict[str, list[FakeHTTPResponse] | FakeHTTPResponse | Exception]) -> None:
        self._routes: dict[str, list[FakeHTTPResponse | Exception]] = {}
        for url, target in routes.items():
            if isinstance(target, list):
                self._routes[url] = list(target)
            else:
                self._routes[url] = [target]
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeHTTPResponse:
        self.calls.append({"url": url, **kwargs})
        if url not in self._routes or not self._routes[url]:
            raise AssertionError(f"Unexpected HTTP GET to {url}")
        queue = self._routes[url]
        entry = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(entry, Exception):
            raise entry
        return entry


def _make_episode(
    episode_id: str,
    offset_seconds: float,
) -> fetch_podcast.PodcastEpisode:
    published = FIXED_NOW_UTC - datetime.timedelta(seconds=offset_seconds)
    return fetch_podcast.PodcastEpisode(
        episode_id=episode_id,
        guid=episode_id,
        title=f"Episode {episode_id}",
        published_utc=published,
        audio_url=f"https://cdn.simplecast.com/audio/{episode_id}.mp3",
        link=f"https://player.simplecast.com/{episode_id}",
    )


def test_fixed_utc_7_day_selects_all_in_window_newest_first() -> None:
    day = 86400
    episodes = [
        _make_episode("future-excluded", -1),
        _make_episode("ep-now-exact", 0),
        _make_episode("ep-1d", 1 * day),
        _make_episode("ep-2d", 2 * day),
        _make_episode("ep-3d", 3 * day),
        _make_episode("ep-4d", 4 * day),
        _make_episode("ep-5d", 5 * day),
        _make_episode("ep-6d", 6 * day),
        _make_episode("ep-7d-exact", 7 * day),
        _make_episode("ep-7d-plus-1s-excluded", 7 * day + 1),
        _make_episode("ep-10d-excluded", 10 * day),
    ]

    result = fetch_podcast.select_episodes_fixed_utc(
        episodes,
        now_utc=FIXED_NOW_UTC,
        widen_14d=False,
    )

    assert result["selection_mode"] == "7d_all"
    assert result["window_days"] == 7
    assert result["widen_14d"] is False
    # All 8 in-window episodes must be kept (not capped at 5 in 7-day mode).
    assert [ep.episode_id for ep in result["episodes"]] == [
        "ep-now-exact",
        "ep-1d",
        "ep-2d",
        "ep-3d",
        "ep-4d",
        "ep-5d",
        "ep-6d",
        "ep-7d-exact",
    ]


def test_fixed_utc_7_day_empty_window_does_not_auto_widen_and_14_day_widen_caps_newest_five() -> None:
    day = 86400
    episodes = [
        _make_episode("ep-8d", 8 * day),
        _make_episode("ep-9d", 9 * day),
        _make_episode("ep-10d", 10 * day),
        _make_episode("ep-11d", 11 * day),
        _make_episode("ep-12d", 12 * day),
        _make_episode("ep-13d", 13 * day),
        _make_episode("ep-14d-exact", 14 * day),
        _make_episode("ep-14d-plus-1s-excluded", 14 * day + 1),
    ]

    seven_day = fetch_podcast.select_episodes_fixed_utc(
        episodes,
        now_utc=FIXED_NOW_UTC,
        widen_14d=False,
    )
    assert seven_day["episodes"] == []

    widened = fetch_podcast.select_episodes_fixed_utc(
        episodes,
        now_utc=FIXED_NOW_UTC,
        widen_14d=True,
    )
    assert widened["selection_mode"] == "14d_widen_newest_5"
    assert widened["window_days"] == 14
    assert widened["widen_14d"] is True
    assert [ep.episode_id for ep in widened["episodes"]] == [
        "ep-8d",
        "ep-9d",
        "ep-10d",
        "ep-11d",
        "ep-12d",
    ]


def test_fixed_utc_timezone_offset_conversion_and_deterministic_tiebreak() -> None:
    # FIXED_NOW_UTC is 2026-12-28T12:00:00Z; 7d cutoff is 2026-12-21T12:00:00Z.
    xml_bytes = _build_rss_xml(
        [
            {
                "guid": "ep-est-inside",
                # 07:30 -0500 == 12:30Z on Dec 21 -> 30 minutes INSIDE 7d cutoff.
                "pubDate": "Mon, 21 Dec 2026 07:30:00 -0500",
            },
            {
                "guid": "ep-cet-outside",
                # 13:30 +0200 == 11:30Z on Dec 21 -> 30 minutes OUTSIDE 7d cutoff.
                "pubDate": "Mon, 21 Dec 2026 13:30:00 +0200",
            },
            {
                "guid": "ep-tie-b",
                "pubDate": "Fri, 25 Dec 2026 15:00:00 +0000",
            },
            {
                "guid": "ep-tie-a",
                "pubDate": "Fri, 25 Dec 2026 15:00:00 GMT",
            },
        ]
    )
    parsed = fetch_podcast.parse_simplecast_feed_xml(xml_bytes)
    selected = fetch_podcast.select_episodes_fixed_utc(
        parsed["episodes"],
        now_utc=FIXED_NOW_UTC,
        widen_14d=False,
    )
    assert [ep.episode_id for ep in selected["episodes"]] == [
        "ep-tie-a",
        "ep-tie-b",
        "ep-est-inside",
    ]


def test_selection_rejects_naive_reference_clock_and_non_bool_widen() -> None:
    naive_now = datetime.datetime(2026, 12, 28, 12, 0, 0)
    with pytest.raises(fetch_podcast.PodcastSelectionError) as exc_info:
        fetch_podcast.select_episodes_fixed_utc([], now_utc=naive_now, widen_14d=False)
    assert exc_info.value.failure_category == "NAIVE_REFERENCE_CLOCK"
    assert exc_info.value.stage == "selection"

    with pytest.raises(fetch_podcast.PodcastSelectionError) as mode_exc:
        fetch_podcast.select_episodes_fixed_utc(
            [],
            now_utc=FIXED_NOW_UTC,
            widen_14d=14,  # type: ignore[arg-type]
        )
    assert mode_exc.value.failure_category == "INVALID_SELECTION_MODE"


@pytest.mark.parametrize(
    ("bad_url", "purpose", "expected_category"),
    [
        ("http://cdn.simplecast.com/audio/ep1.mp3", "audio", "UNSAFE_AUDIO_URL"),
        ("https://evil-simplecast.com/audio/ep1.mp3", "audio", "UNSAFE_AUDIO_URL"),
        ("https://simplecast.com.attacker.invalid/audio/ep1.mp3", "audio", "UNSAFE_AUDIO_URL"),
        ("https://127.0.0.1/audio/ep1.mp3", "audio", "UNSAFE_AUDIO_URL"),
        ("https://user:supersecret@cdn.simplecast.com/audio/ep1.mp3", "audio", "UNSAFE_AUDIO_URL"),
        ("https://cdn.simplecast.com:8443/audio/ep1.mp3", "audio", "UNSAFE_AUDIO_URL"),
        ("https://cdn.simplecast.com/", "audio", "UNSAFE_AUDIO_URL"),
        ("http://feeds.simplecast.com/investing-with-ibd", "feed", "UNSAFE_FEED_URL"),
        ("https://example.com/feed.xml", "feed", "UNSAFE_FEED_URL"),
    ],
)
def test_validate_simplecast_https_url_blocks_unsafe_urls_and_redacts_secrets(
    bad_url: str,
    purpose: str,
    expected_category: str,
) -> None:
    with pytest.raises(fetch_podcast.PodcastExtractionError) as exc_info:
        fetch_podcast.validate_simplecast_https_url(bad_url, purpose=purpose)
    err = exc_info.value
    assert err.failure_category == expected_category
    assert "supersecret" not in str(err)
    assert "supersecret" not in json.dumps(err.to_diagnostic_dict())


def test_feed_parsing_explicit_failure_diagnostics() -> None:
    with pytest.raises(fetch_podcast.PodcastFeedError) as xml_err:
        fetch_podcast.parse_simplecast_feed_xml(b"<rss><channel><item></rss>")
    assert xml_err.value.failure_category == "INVALID_FEED_XML"

    entity_xml = (
        b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY xxe "boom">]>'
        b"<rss><channel></channel></rss>"
    )
    with pytest.raises(fetch_podcast.PodcastFeedError) as ent_err:
        fetch_podcast.parse_simplecast_feed_xml(entity_xml)
    assert ent_err.value.failure_category == "INVALID_FEED_XML"

    with pytest.raises(fetch_podcast.PodcastFeedError) as fmt_err:
        fetch_podcast.parse_simplecast_feed_xml(b"<feed xmlns='http://www.w3.org/2005/Atom'/>")
    assert fmt_err.value.failure_category == "INVALID_FEED_FORMAT"

    missing_enclosure = _build_rss_xml([{"guid": "ep-1", "raw_enclosure": ""}])
    with pytest.raises(fetch_podcast.PodcastFeedError) as inc_err:
        fetch_podcast.parse_simplecast_feed_xml(missing_enclosure)
    assert inc_err.value.failure_category == "INCOMPLETE_FEED_ITEM"

    naive_pubdate = _build_rss_xml([{"guid": "ep-1", "pubDate": "Fri, 25 Dec 2026 15:00:00"}])
    with pytest.raises(fetch_podcast.PodcastFeedError) as date_err:
        fetch_podcast.parse_simplecast_feed_xml(naive_pubdate)
    assert date_err.value.failure_category == "UNDATED_FEED_ITEM"

    neg_zero_tz = _build_rss_xml([{"guid": "ep-1", "pubDate": "Fri, 25 Dec 2026 15:00:00 -0000"}])
    with pytest.raises(fetch_podcast.PodcastFeedError) as neg_tz_err:
        fetch_podcast.parse_simplecast_feed_xml(neg_zero_tz)
    assert neg_tz_err.value.failure_category == "UNDATED_FEED_ITEM"

    duplicate_guid = _build_rss_xml([{"guid": "dup-1"}, {"guid": "dup-1"}])
    parsed_dup = fetch_podcast.parse_simplecast_feed_xml(duplicate_guid)
    assert parsed_dup["feed_entry_count"] == 2
    with pytest.raises(fetch_podcast.PodcastSelectionError) as dup_err:
        fetch_podcast.select_episodes_fixed_utc(
            parsed_dup["episodes"],
            now_utc=FIXED_NOW_UTC,
            widen_14d=False,
        )
    assert dup_err.value.failure_category == "DUPLICATE_EPISODE_ID"
    assert dup_err.value.stage == "selection"
    assert dup_err.value.episode_id == "dup-1"


def test_selection_allows_historical_duplicate_guid_conflicts_and_preserves_feed_coverage() -> None:
    feed_url = "https://feeds.simplecast.com/QeVni9a0"
    recent_dt = FIXED_NOW_UTC - datetime.timedelta(days=2)
    hist_a_dt = FIXED_NOW_UTC - datetime.timedelta(days=20)
    hist_b_dt = FIXED_NOW_UTC - datetime.timedelta(days=21)
    ten_day_dt = FIXED_NOW_UTC - datetime.timedelta(days=10)
    oldest_dt = FIXED_NOW_UTC - datetime.timedelta(days=45)

    xml_bytes = _build_rss_xml(
        [
            {
                "guid": "ep-recent-clean",
                "title": "Clean Recent Show",
                "pubDate": _rfc2822(recent_dt),
                "audio_url": "https://cdn.simplecast.com/audio/ep-recent-clean.mp3",
            },
            {
                "guid": "hist-dup-20d",
                "title": "Historical Cut V2",
                "pubDate": _rfc2822(hist_a_dt),
                "audio_url": "https://cdn.simplecast.com/audio/hist-20d-v2.mp3",
                "link": "https://player.simplecast.com/hist-20d-v2",
                "length": "8192",
            },
            {
                "guid": "hist-dup-20d",
                "title": "Historical Cut V1",
                "pubDate": _rfc2822(hist_b_dt),
                "audio_url": "https://cdn.simplecast.com/audio/hist-20d-v1.mp3",
                "link": "https://player.simplecast.com/hist-20d-v1",
                "length": "4096",
            },
            {
                "guid": "hist-dup-10d",
                "title": "Ten Day Reissue",
                "pubDate": _rfc2822(ten_day_dt),
                "audio_url": "https://cdn.simplecast.com/audio/hist-10d-new.mp3",
            },
            {
                "guid": "hist-dup-10d",
                "title": "Forty Five Day Original",
                "pubDate": _rfc2822(oldest_dt),
                "audio_url": "https://cdn.simplecast.com/audio/hist-10d-old.mp3",
            },
        ]
    )
    feed_response = FakeHTTPResponse(
        status_code=200,
        headers={"Content-Type": "application/rss+xml"},
        chunks=[xml_bytes],
    )

    discovery = fetch_podcast.fetch_recent_podcast_episodes_with_metadata(
        feed_url=feed_url,
        now_utc=FIXED_NOW_UTC,
        widen_14d=False,
        session=FakeHTTPSession({feed_url: feed_response}),
    )
    assert [ep.episode_id for ep in discovery["episodes"]] == ["ep-recent-clean"]
    assert discovery["feed_entry_count"] == 5
    assert discovery["oldest_feed_published"] == oldest_dt.isoformat()
    assert discovery["newest_feed_published"] == recent_dt.isoformat()

    # Widening to 14d makes one record of hist-dup-10d eligible, so selection must fail closed.
    with pytest.raises(fetch_podcast.PodcastSelectionError) as widen_err:
        fetch_podcast.fetch_recent_podcast_episodes_with_metadata(
            feed_url=feed_url,
            now_utc=FIXED_NOW_UTC,
            widen_14d=True,
            session=FakeHTTPSession({feed_url: feed_response}),
        )
    assert widen_err.value.failure_category == "DUPLICATE_EPISODE_ID"
    assert widen_err.value.stage == "selection"
    assert widen_err.value.episode_id == "hist-dup-10d"


def test_selection_rejects_eligible_duplicate_guid_conflicts_fail_closed() -> None:
    clean_item = {
        "guid": "ep-clean",
        "title": "Clean Episode",
        "pubDate": _rfc2822(FIXED_NOW_UTC - datetime.timedelta(days=1)),
    }
    eligible_conflict_item = {
        "guid": "dup-split",
        "title": "Updated Upload",
        "pubDate": _rfc2822(FIXED_NOW_UTC - datetime.timedelta(days=3)),
        "audio_url": "https://cdn.simplecast.com/audio/dup-split-v2.mp3",
    }
    historical_conflict_item = {
        "guid": "dup-split",
        "title": "Original Upload",
        "pubDate": _rfc2822(FIXED_NOW_UTC - datetime.timedelta(days=30)),
        "audio_url": "https://cdn.simplecast.com/audio/dup-split-v1.mp3",
    }

    for ordering in (
        [clean_item, eligible_conflict_item, historical_conflict_item],
        [historical_conflict_item, clean_item, eligible_conflict_item],
    ):
        parsed_split = fetch_podcast.parse_simplecast_feed_xml(_build_rss_xml(ordering))
        with pytest.raises(fetch_podcast.PodcastSelectionError) as split_err:
            fetch_podcast.select_episodes_fixed_utc(
                parsed_split["episodes"],
                now_utc=FIXED_NOW_UTC,
                widen_14d=False,
            )
        assert split_err.value.failure_category == "DUPLICATE_EPISODE_ID"
        assert split_err.value.stage == "selection"
        assert split_err.value.episode_id == "dup-split"

    both_in_window_xml = _build_rss_xml(
        [
            {
                "guid": "dup-both-in",
                "title": "Version A",
                "pubDate": _rfc2822(FIXED_NOW_UTC - datetime.timedelta(days=1)),
                "audio_url": "https://cdn.simplecast.com/audio/dup-both-a.mp3",
            },
            {
                "guid": "dup-both-in",
                "title": "Version B",
                "pubDate": _rfc2822(FIXED_NOW_UTC - datetime.timedelta(days=2)),
                "audio_url": "https://cdn.simplecast.com/audio/dup-both-b.mp3",
            },
        ]
    )
    parsed_both = fetch_podcast.parse_simplecast_feed_xml(both_in_window_xml)
    with pytest.raises(fetch_podcast.PodcastSelectionError) as both_err:
        fetch_podcast.select_episodes_fixed_utc(
            parsed_both["episodes"],
            now_utc=FIXED_NOW_UTC,
            widen_14d=False,
        )
    assert both_err.value.failure_category == "DUPLICATE_EPISODE_ID"
    assert both_err.value.episode_id == "dup-both-in"

    # Top-5 cap in 14d widen mode must not silently mask an eligible conflict inside the 14d window.
    widen_items = [
        {
            "guid": f"ep-{day}",
            "title": f"Clean Day {day}",
            "pubDate": _rfc2822(FIXED_NOW_UTC - datetime.timedelta(days=day)),
        }
        for day in range(1, 6)
    ] + [
        {
            "guid": "dup-14d-tail",
            "title": "Tail Reupload",
            "pubDate": _rfc2822(FIXED_NOW_UTC - datetime.timedelta(days=12)),
            "audio_url": "https://cdn.simplecast.com/audio/tail-v2.mp3",
        },
        {
            "guid": "dup-14d-tail",
            "title": "Tail Archive",
            "pubDate": _rfc2822(FIXED_NOW_UTC - datetime.timedelta(days=40)),
            "audio_url": "https://cdn.simplecast.com/audio/tail-v1.mp3",
        },
    ]
    parsed_widen = fetch_podcast.parse_simplecast_feed_xml(_build_rss_xml(widen_items))
    seven_day_ok = fetch_podcast.select_episodes_fixed_utc(
        parsed_widen["episodes"],
        now_utc=FIXED_NOW_UTC,
        widen_14d=False,
    )
    assert [ep.episode_id for ep in seven_day_ok["episodes"]] == [
        "ep-1",
        "ep-2",
        "ep-3",
        "ep-4",
        "ep-5",
    ]
    with pytest.raises(fetch_podcast.PodcastSelectionError) as tail_err:
        fetch_podcast.select_episodes_fixed_utc(
            parsed_widen["episodes"],
            now_utc=FIXED_NOW_UTC,
            widen_14d=True,
        )
    assert tail_err.value.failure_category == "DUPLICATE_EPISODE_ID"
    assert tail_err.value.episode_id == "dup-14d-tail"


def test_download_episode_audio_follows_validated_simplecast_redirect(tmp_path: Path) -> None:
    injector_url = "https://injector.simplecastaudio.com/d4e5/episodes/ep-1.mp3"
    cdn_url = "https://cdn.simplecast.com/audio/ep-1.mp3"
    session = FakeHTTPSession(
        {
            injector_url: FakeHTTPResponse(
                status_code=302,
                headers={"Location": cdn_url},
            ),
            cdn_url: FakeHTTPResponse(
                status_code=200,
                headers={"Content-Type": "audio/mpeg", "Content-Length": "10"},
                chunks=[b"abcde", b"fghij"],
            ),
        }
    )

    dest = tmp_path / "ep-1.mp3"
    downloaded = fetch_podcast.download_episode_audio(
        injector_url,
        dest,
        episode_id="ep-1",
        max_bytes=64,
        session=session,
    )

    assert downloaded.byte_size == 10
    assert downloaded.content_type == "audio/mpeg"
    assert downloaded.final_url == cdn_url
    assert dest.read_bytes() == b"abcdefghij"


def test_download_episode_audio_blocks_unsafe_redirect_and_bounds_payload(tmp_path: Path) -> None:
    start_url = "https://injector.simplecastaudio.com/ep.mp3"
    off_domain_session = FakeHTTPSession(
        {
            start_url: FakeHTTPResponse(
                status_code=302,
                headers={"Location": "https://s3.amazonaws.com/bucket/ep.mp3"},
            )
        }
    )
    dest = tmp_path / "blocked.mp3"
    with pytest.raises(fetch_podcast.PodcastAudioError) as redir_err:
        fetch_podcast.download_episode_audio(start_url, dest, session=off_domain_session)
    assert redir_err.value.failure_category == "UNSAFE_AUDIO_URL"
    assert len(off_domain_session.calls) == 1
    assert not dest.exists()

    # Declared Content-Length over max_bytes rejected immediately.
    cdn_url = "https://cdn.simplecast.com/audio/huge.mp3"
    header_over_session = FakeHTTPSession(
        {
            cdn_url: FakeHTTPResponse(
                status_code=200,
                headers={"Content-Type": "audio/mpeg", "Content-Length": "100"},
                chunks=[b"x" * 100],
            )
        }
    )
    with pytest.raises(fetch_podcast.PodcastAudioError) as size_err:
        fetch_podcast.download_episode_audio(
            cdn_url,
            dest,
            max_bytes=32,
            session=header_over_session,
        )
    assert size_err.value.failure_category == "AUDIO_SIZE_EXCEEDED"
    assert not dest.exists()

    # Chunked stream exceeding max_bytes without Content-Length aborted and unlinked.
    stream_over_session = FakeHTTPSession(
        {
            cdn_url: FakeHTTPResponse(
                status_code=200,
                headers={"Content-Type": "audio/mpeg"},
                chunks=[b"a" * 20, b"b" * 20],
            )
        }
    )
    with pytest.raises(fetch_podcast.PodcastAudioError) as stream_err:
        fetch_podcast.download_episode_audio(
            cdn_url,
            dest,
            max_bytes=32,
            session=stream_over_session,
        )
    assert stream_err.value.failure_category == "AUDIO_SIZE_EXCEEDED"
    assert not dest.exists()

    # Non-audio HTML body disguised as 200 OK rejected.
    html_session = FakeHTTPSession(
        {
            cdn_url: FakeHTTPResponse(
                status_code=200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                chunks=[b"<html>error</html>"],
            )
        }
    )
    with pytest.raises(fetch_podcast.PodcastAudioError) as ct_err:
        fetch_podcast.download_episode_audio(cdn_url, dest, session=html_session)
    assert ct_err.value.failure_category == "INVALID_AUDIO_CONTENT_TYPE"

    # Empty 0-byte audio stream rejected.
    empty_session = FakeHTTPSession(
        {
            cdn_url: FakeHTTPResponse(
                status_code=200,
                headers={"Content-Type": "audio/mpeg"},
                chunks=[],
            )
        }
    )
    with pytest.raises(fetch_podcast.PodcastAudioError) as empty_err:
        fetch_podcast.download_episode_audio(cdn_url, dest, session=empty_session)
    assert empty_err.value.failure_category == "EMPTY_AUDIO_PAYLOAD"

    # Truncated payload shorter than declared Content-Length rejected.
    truncated_session = FakeHTTPSession(
        {
            cdn_url: FakeHTTPResponse(
                status_code=200,
                headers={"Content-Type": "audio/mpeg", "Content-Length": "20"},
                chunks=[b"short"],
            )
        }
    )
    with pytest.raises(fetch_podcast.PodcastAudioError) as trunc_err:
        fetch_podcast.download_episode_audio(cdn_url, dest, session=truncated_session)
    assert trunc_err.value.failure_category == "TRUNCATED_AUDIO_PAYLOAD"
    assert not dest.exists()


def test_local_faster_whisper_adapter_enforces_local_only_and_formats_timestamps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio_file = tmp_path / "sample.mp3"
    audio_file.write_bytes(b"FAKE_MP3_BYTES")

    init_calls: list[dict[str, Any]] = []

    class FakeWhisperModel:
        def __init__(self, model_size_or_path: str, **kwargs: Any) -> None:
            init_calls.append({"model_size_or_path": model_size_or_path, **kwargs})

        def transcribe(self, path: str, **kwargs: Any):
            segments = (
                seg
                for seg in [
                    SimpleNamespace(start=0.0, end=4.8, text="  Welcome   to Investing with IBD. "),
                    SimpleNamespace(start=4.8, end=6.0, text="   "),
                    SimpleNamespace(start=3661.2, end=3668.9, text="One hour mark breakout review."),
                ]
            )
            info = SimpleNamespace(language="en", duration=3669.0)
            return segments, info

    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        SimpleNamespace(WhisperModel=FakeWhisperModel),
    )

    adapter = fetch_podcast.LocalFasterWhisperAdapter(
        model_size_or_path="base.en",
        device="cpu",
        compute_type="int8",
    )
    first = adapter.transcribe_audio(audio_file, episode_id="ep-1")
    second = adapter.transcribe_audio(audio_file, episode_id="ep-2")

    assert len(init_calls) == 1
    assert init_calls[0]["local_files_only"] is True
    assert init_calls[0]["device"] == "cpu"
    assert init_calls[0]["compute_type"] == "int8"
    assert first.extraction_method == "faster-whisper-local"
    assert first.language == "en"
    assert first.duration_seconds == 3669.0
    assert first.text == (
        "[00:00:00 - 00:00:04] Welcome to Investing with IBD.\n"
        "[01:01:01 - 01:01:08] One hour mark breakout review."
    )
    assert second.text == first.text


def test_local_faster_whisper_adapter_explicit_failure_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio_file = tmp_path / "sample.mp3"
    audio_file.write_bytes(b"FAKE_MP3_BYTES")

    with pytest.raises(fetch_podcast.PodcastTranscriptionError) as spec_err:
        fetch_podcast.LocalFasterWhisperAdapter("https://huggingface.co/remote/model")
    assert spec_err.value.failure_category == "INVALID_MODEL_SPEC"

    # Simulate missing faster_whisper package in local environment.
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    missing_pkg_adapter = fetch_podcast.LocalFasterWhisperAdapter("base.en")
    with pytest.raises(fetch_podcast.PodcastTranscriptionError) as dep_err:
        missing_pkg_adapter.transcribe_audio(audio_file, episode_id="ep-dep")
    assert dep_err.value.failure_category == "FASTER_WHISPER_UNAVAILABLE"

    # Missing local model weights failure when local_files_only=True.
    def failing_factory(*args: Any, **kwargs: Any) -> Any:
        assert kwargs.get("local_files_only") is True
        raise FileNotFoundError("Local CTranslate2 model directory not cached")

    load_fail_adapter = fetch_podcast.LocalFasterWhisperAdapter(
        "/nonexistent/model",
        model_factory=failing_factory,
    )
    with pytest.raises(fetch_podcast.PodcastTranscriptionError) as load_err:
        load_fail_adapter.transcribe_audio(audio_file, episode_id="ep-load")
    assert load_err.value.failure_category == "MODEL_LOAD_FAILED"

    # Lazy generator failure mid-stream.
    class BrokenStreamModel:
        def transcribe(self, path: str, **kwargs: Any):
            def broken_gen():
                yield SimpleNamespace(start=0.0, end=2.0, text="Initial words")
                raise RuntimeError("corrupt frame decode error")

            return broken_gen(), SimpleNamespace(language="en", duration=10.0)

    mid_fail_adapter = fetch_podcast.LocalFasterWhisperAdapter(
        "base.en",
        model_factory=lambda *a, **kw: BrokenStreamModel(),
    )
    with pytest.raises(fetch_podcast.PodcastTranscriptionError) as mid_err:
        mid_fail_adapter.transcribe_audio(audio_file, episode_id="ep-mid")
    assert mid_err.value.failure_category == "TRANSCRIPTION_FAILED"

    # Reversed / invalid timestamps.
    class BadTimestampModel:
        def transcribe(self, path: str, **kwargs: Any):
            return [SimpleNamespace(start=10.0, end=5.0, text="Backwards")], None

    ts_adapter = fetch_podcast.LocalFasterWhisperAdapter(
        "base.en",
        model_factory=lambda *a, **kw: BadTimestampModel(),
    )
    with pytest.raises(fetch_podcast.PodcastTranscriptionError) as ts_err:
        ts_adapter.transcribe_audio(audio_file, episode_id="ep-ts")
    assert ts_err.value.failure_category == "INVALID_SEGMENT_TIMESTAMPS"

    # Silent / empty transcript.
    class SilentModel:
        def transcribe(self, path: str, **kwargs: Any):
            return [SimpleNamespace(start=0.0, end=3.0, text="   ")], None

    silent_adapter = fetch_podcast.LocalFasterWhisperAdapter(
        "base.en",
        model_factory=lambda *a, **kw: SilentModel(),
    )
    with pytest.raises(fetch_podcast.PodcastTranscriptionError) as empty_err:
        silent_adapter.transcribe_audio(audio_file, episode_id="ep-silent")
    assert empty_err.value.failure_category == "EMPTY_TRANSCRIPT"


def test_cli_end_to_end_widen_14d_and_atomic_rollback_on_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert fetch_podcast.main(["--test"]) == 0
    assert "Self-test passed!" in capsys.readouterr().out

    feed_url = "https://feeds.simplecast.com/investing-with-ibd"
    items = []
    routes: dict[str, Any] = {}
    for day_offset in range(1, 8):
        guid = f"ep-day-{day_offset * 2}"
        pub_dt = FIXED_NOW_UTC - datetime.timedelta(days=day_offset * 2)
        audio_url = f"https://cdn.simplecast.com/audio/{guid}.mp3"
        items.append({"guid": guid, "title": f"Show {guid}", "pubDate": _rfc2822(pub_dt), "audio_url": audio_url})
        routes[audio_url] = FakeHTTPResponse(
            status_code=200,
            headers={"Content-Type": "audio/mpeg", "Content-Length": "12"},
            chunks=[b"AUDIO_BYTES!"],
        )
    routes[feed_url] = FakeHTTPResponse(
        status_code=200,
        headers={"Content-Type": "application/rss+xml"},
        chunks=[_build_rss_xml(items)],
    )

    class DeterministicModel:
        def transcribe(self, path: str, **kwargs: Any):
            assert Path(path).is_file()
            return (
                [
                    SimpleNamespace(start=0.0, end=5.4, text="Market breadth improved."),
                    SimpleNamespace(start=5.4, end=12.1, text="Leading semiconductor stocks held support."),
                ],
                SimpleNamespace(language="en", duration=12.1),
            )

    transcriber = fetch_podcast.LocalFasterWhisperAdapter(
        "base.en",
        model_factory=lambda *a, **kw: DeterministicModel(),
    )
    out_path = tmp_path / "out" / "podcast_weekly.txt"
    manifest_path = tmp_path / "manifest" / "podcast_manifest.json"

    rc = fetch_podcast.main(
        [
            "--auto-simplecast",
            "--feed-url",
            feed_url,
            "--widen-14d",
            "--now-utc",
            "2026-12-28T12:00:00Z",
            "--out",
            str(out_path),
            "--manifest",
            str(manifest_path),
            "--run-id",
            "run_20261228",
        ],
        session=FakeHTTPSession(routes),
        transcriber=transcriber,
    )
    assert rc == 0
    assert out_path.is_file()
    assert manifest_path.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["run_id"] == "run_20261228"
    assert manifest["selection_mode"] == "14d_widen_newest_5"
    assert manifest["window_days"] == 14
    assert manifest["widen_14d"] is True
    assert [ep["episode_id"] for ep in manifest["episodes"]] == [
        "ep-day-2",
        "ep-day-4",
        "ep-day-6",
        "ep-day-8",
        "ep-day-10",
    ]
    for ep_entry in manifest["episodes"]:
        per_ep_file = Path(ep_entry["transcript_path"])
        assert per_ep_file.is_file()
        per_ep_text = per_ep_file.read_text(encoding="utf-8")
        assert "[00:00:00 - 00:00:05] Market breadth improved." in per_ep_text
        assert "[00:00:05 - 00:00:12] Leading semiconductor stocks held support." in per_ep_text

    aggregate_text = out_path.read_text(encoding="utf-8")
    assert "EPISODE TITLE: Show ep-day-2" in aggregate_text
    assert "[00:00:00 - 00:00:05] Market breadth improved." in aggregate_text

    # Failure on second episode must emit diagnostic to stderr and clean up partial outputs.
    fail_routes: dict[str, Any] = {
        feed_url: FakeHTTPResponse(
            status_code=200,
            headers={"Content-Type": "application/rss+xml"},
            chunks=[_build_rss_xml(items[:2])],
        ),
        "https://cdn.simplecast.com/audio/ep-day-2.mp3": FakeHTTPResponse(
            status_code=200,
            headers={"Content-Type": "audio/mpeg"},
            chunks=[b"OK_AUDIO"],
        ),
        "https://cdn.simplecast.com/audio/ep-day-4.mp3": requests.ConnectionError("upstream reset"),
    }
    fail_out = tmp_path / "fail" / "agg.txt"
    fail_manifest = tmp_path / "fail" / "manifest.json"
    capsys.readouterr()

    fail_rc = fetch_podcast.main(
        [
            "--feed-url",
            feed_url,
            "--now-utc",
            "2026-12-28T12:00:00Z",
            "--out",
            str(fail_out),
            "--manifest",
            str(fail_manifest),
            "--run-id",
            "run_fail",
        ],
        session=FakeHTTPSession(fail_routes),
        transcriber=transcriber,
    )
    captured = capsys.readouterr()
    assert fail_rc == 1
    assert "AUDIO_FETCH_FAILED" in captured.err
    assert not fail_out.exists()
    assert not fail_manifest.exists()
    assert not (fail_manifest.parent / "run_fail-ep-day-2.txt").exists()
