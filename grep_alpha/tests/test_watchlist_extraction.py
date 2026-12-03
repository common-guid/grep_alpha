import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("fetch_transcripts", ROOT / "update_pipeline/scripts/fetch_transcripts.py")
fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch)


def test_caption_failure_is_not_placeholder(monkeypatch):
    class Broken:
        def fetch(self, video_id):
            raise RuntimeError("caption unavailable")
    monkeypatch.setattr(fetch, "YouTubeTranscriptApi", Broken)
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("network blocked")))
    import pytest
    with pytest.raises(RuntimeError):
        fetch.get_transcript_text("abcdefghijk")


def test_discovery_filters_titles_and_rejects_invalid_dates(monkeypatch):
    import pytest
    from datetime import datetime, timezone
    published = datetime.now(timezone.utc).isoformat()
    def feed(title, date):
        return (f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>{title}</title>'
                f'<link href="https://www.youtube.com/watch?v=abcdefghijk"/>'
                f'<published>{date}</published></entry></feed>').encode()
    class Response:
        status_code = 200
        content = feed('Unrelated video', published)
        def raise_for_status(self): pass
    response = Response()
    monkeypatch.setattr(fetch.requests, 'get', lambda *a, **k: response)
    assert fetch.fetch_ibd_recent_videos() == []
    response.content = feed('Stock Market Today', 'bad-date')
    with pytest.raises((ValueError, RuntimeError)):
        fetch.fetch_ibd_recent_videos()
    response.content = feed('Stock Market Today', published)
    assert fetch.fetch_ibd_recent_videos()[0]['video_id'] == 'abcdefghijk'


def test_discovery_failure_does_not_fallback(monkeypatch):
    import pytest
    monkeypatch.setattr(fetch.requests, 'get', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('discovery failed')))
    with pytest.raises(RuntimeError):
        fetch.fetch_ibd_recent_videos()


def test_failed_partial_batch_cannot_reuse_stale_output(monkeypatch, tmp_path):
    import pytest
    output = tmp_path / 'transcripts.txt'
    output.write_text('stale')
    def captions(video_id):
        if video_id == 'second':
            raise RuntimeError('unavailable')
        return 'real text', 'fixture'
    monkeypatch.setattr(fetch, 'get_transcript_text', captions)
    with pytest.raises(RuntimeError):
        fetch.process_transcripts([{'video_id': 'first'}, {'video_id': 'second'}], str(output))
    assert not output.exists() or output.read_text() != 'stale'


def test_external_extraction_requires_exact_source_evidence(tmp_path):
    import json
    import pytest
    spec = importlib.util.spec_from_file_location('extractor', ROOT / 'update_pipeline/scripts/run_agent_extraction.py')
    extractor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(extractor)
    transcript = tmp_path / 'transcript.txt'
    transcript.write_text('AAPL makes devices and software.')
    manifest = {'run_id': 'run-1', 'videos': [{'video_id': 'abcdefghijk', 'transcript_path': str(transcript)}]}
    payload = {'run_id': 'run-1', 'videos_reviewed': ['abcdefghijk'], 'tickers': [
        {'symbol': 'AAPL', 'tags': ['Big_Tech'], 'thesis': 'makes devices',
         'evidence': [{'video_id': 'abcdefghijk', 'quote': 'makes devices'}]}]}
    tags = ROOT / 'available-tags.md'
    import socket
    from unittest.mock import patch
    with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')):
        formatted = extractor.validate_and_format_watchlist(payload, manifest, tags)
    assert formatted['tickers'][0]['symbol'] == 'AAPL'
    for change in (
        {'run_id': 'other'}, {'videos_reviewed': []}, {'extra': True},
        {'tickers': []},
        {'tickers': [dict(payload['tickers'][0], symbol='aapl')]},
        {'tickers': [dict(payload['tickers'][0], tags=['Made_Up'])]},
        {'tickers': [dict(payload['tickers'][0], evidence=[{'video_id': 'abcdefghijk', 'quote': 'invented'}])]},
    ):
        bad = dict(payload, **change)
        with pytest.raises(ValueError):
            extractor.validate_and_format_watchlist(bad, manifest, tags)


def test_validator_cli_real_json_to_yaml(tmp_path):
    import json
    import subprocess
    import sys
    import yaml
    transcript, manifest, payload, output = (tmp_path / n for n in ('source.txt', 'manifest.json', 'input.json', 'out.yaml'))
    transcript.write_text('AAPL makes devices')
    manifest.write_text(json.dumps({'run_id': 'r', 'videos': [{'video_id': 'abcdefghijk', 'transcript_path': str(transcript)}]}))
    payload.write_text(json.dumps({'run_id': 'r', 'videos_reviewed': ['abcdefghijk'], 'tickers': [
        {'symbol': 'AAPL', 'tags': ['Big_Tech'], 'thesis': 'devices', 'evidence': [{'video_id': 'abcdefghijk', 'quote': 'makes devices'}]}]}))
    result = subprocess.run([sys.executable, str(ROOT / 'update_pipeline/scripts/run_agent_extraction.py'), '--input-json', str(payload),
                             '--manifest', str(manifest), '--tags-file', str(ROOT / 'available-tags.md'), '--out', str(output)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert yaml.safe_load(output.read_text())['tickers'][0]['symbol'] == 'AAPL'


def test_schema_taxonomy_and_video_edges(tmp_path):
    import pytest
    spec = importlib.util.spec_from_file_location('extractor_edges', ROOT / 'update_pipeline/scripts/run_agent_extraction.py')
    extractor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(extractor)
    transcript = tmp_path / 'captions'
    transcript.write_text('quoted source')
    manifest = {'run_id': 'r', 'videos': [{'video_id': 'abcdefghijk', 'transcript_path': str(transcript)}]}
    ticker = {'symbol': 'BRK.B', 'tags': ['Big_Tech'], 'thesis': '',
              'evidence': [{'video_id': 'abcdefghijk', 'quote': 'quoted source'}]}
    payload = {'run_id': 'r', 'videos_reviewed': ['abcdefghijk'], 'tickers': [ticker]}
    assert extractor.validate_and_format_watchlist(payload, manifest, ROOT / 'available-tags.md')['tickers'][0]['symbol'] == 'BRK.B'
    cases = [dict(payload, videos_reviewed=['abcdefghijk', 'abcdefghijk']),
             dict(payload, tickers=[ticker, ticker]),
             dict(payload, tickers=[dict(ticker, tags=['Big_Tech', 'Big_Tech'])]),
             dict(payload, tickers=[dict(ticker, tags=['Unknown_Sector', 'Big_Tech'])]),
             dict(payload, tickers=[dict(ticker, evidence=[{'video_id': 'abcdefghijk', 'quote': ' '}])]),
             dict(payload, tickers=[dict(ticker, evidence=[{'video_id': 'unknown1234', 'quote': 'quoted source'}])]),
             dict(payload, tickers=[dict(ticker, status='held')])]
    for case in cases:
        with pytest.raises(ValueError):
            extractor.validate_and_format_watchlist(case, manifest, ROOT / 'available-tags.md')


def test_legacy_cli_rejects_before_steps(monkeypatch):
    import sys
    import pytest
    spec = importlib.util.spec_from_file_location('pipeline', ROOT / 'update_pipeline/update_watchlist.py')
    pipeline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pipeline)
    called = []
    monkeypatch.setattr(pipeline, 'run_step', lambda *args: called.append(args))
    monkeypatch.setattr(sys, 'argv', ['pipeline', '--auto-ibd', '--dry-run'])
    with pytest.raises(SystemExit):
        pipeline.main()
    assert not called


def test_empty_discovery_creates_explicit_fresh_manifest(monkeypatch, tmp_path):
    import json
    import sys
    output = tmp_path / 'aggregate.txt'
    manifest = tmp_path / 'manifest.json'
    output.write_text('stale')
    manifest.write_text('stale')
    monkeypatch.setattr(fetch, 'fetch_ibd_recent_videos', lambda days: [])
    monkeypatch.setattr(sys, 'argv', ['fetch', '--auto-ibd', '--out', str(output), '--manifest', str(manifest), '--run-id', 'run-1'])
    fetch.main()
    assert json.loads(manifest.read_text()) == {'run_id': 'run-1', 'videos': []}
    assert output.read_text() == ''


def test_manifest_nonempty_and_failed_discovery(monkeypatch, tmp_path):
    import json
    import sys
    import pytest
    output, manifest = tmp_path / 'aggregate', tmp_path / 'manifest.json'
    video = {'video_id': 'abcdefghijk', 'title': 'Stock Market Today',
             'published': '2026-11-30T00:00:00Z', 'link': 'https://youtu.be/abcdefghijk'}
    monkeypatch.setattr(fetch, 'fetch_ibd_recent_videos', lambda days: [video])
    monkeypatch.setattr(fetch, 'get_transcript_text', lambda video_id: ('actual caption', 'fixture'))
    monkeypatch.setattr(sys, 'argv', ['fetch', '--auto-ibd', '--out', str(output), '--manifest', str(manifest), '--run-id', 'run-1'])
    fetch.main()
    result = json.loads(manifest.read_text())
    assert result['run_id'] == 'run-1'
    assert result['videos'][0]['published'] == video['published']
    assert Path(result['videos'][0]['transcript_path']).read_text() == 'actual caption'
    monkeypatch.setattr(fetch, 'fetch_ibd_recent_videos', lambda days: (_ for _ in ()).throw(RuntimeError('failed')))
    with pytest.raises(RuntimeError):
        fetch.main()
    assert not output.exists() and not manifest.exists()
    monkeypatch.setattr(fetch, 'fetch_ibd_recent_videos', lambda days: [video, dict(video, video_id='lmnopqrstuv')])
    monkeypatch.setattr(fetch, 'get_transcript_text', lambda vid: ('caption', 'fixture') if vid == video['video_id'] else (_ for _ in ()).throw(RuntimeError('caption failed')))
    output.write_text('old')
    manifest.write_text('old')
    with pytest.raises(RuntimeError):
        fetch.main()
    assert not output.exists() and not manifest.exists()


def test_direct_undated_url_is_rejected(monkeypatch, tmp_path):
    import sys
    import pytest
    called = []
    monkeypatch.setattr(fetch, 'get_transcript_text', lambda video_id: called.append(video_id))
    monkeypatch.setattr(sys, 'argv', ['fetch', '--url', 'abcdefghijk', '--out', str(tmp_path / 'out'),
                                    '--manifest', str(tmp_path / 'manifest'), '--run-id', 'run-1'])
    with pytest.raises(SystemExit):
        fetch.main()
    assert not called


def test_root_cli_forwards_valid_extraction(tmp_path):
    import subprocess
    import sys
    import yaml
    flip, other, extracted = (tmp_path / name for name in ('flip.yaml', 'other.yaml', 'extracted.yaml'))
    flip.write_text('[]\n')
    other.write_text('name: test\nupdated: old\ntickers: []\n')
    extracted.write_text(yaml.safe_dump({'tickers': [{'symbol': 'AAPL', 'tags': 'Big_Tech', 'thesis': 'supported'}]}))
    result = subprocess.run([sys.executable, str(ROOT / 'update_watchlist.py'), '--extracted', str(extracted),
                             '--flipcharts-path', str(flip), '--grep-alpha-path', str(other),
                             '--backups-dir', str(tmp_path / 'backups')], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert yaml.safe_load(flip.read_text())[0]['symbol'] == 'AAPL'
    assert yaml.safe_load(other.read_text())['tickers'][0]['symbol'] == 'AAPL'
    before = flip.read_bytes(), other.read_bytes()
    repeat = subprocess.run([sys.executable, str(ROOT / 'update_watchlist.py'), '--extracted', str(extracted),
                             '--flipcharts-path', str(flip), '--grep-alpha-path', str(other),
                             '--backups-dir', str(tmp_path / 'backups')], capture_output=True, text=True)
    assert repeat.returncode == 0, repeat.stderr
    assert (flip.read_bytes(), other.read_bytes()) == before


def test_upcoming_broadcast_classification_is_strictly_positive(monkeypatch):
    import pytest
    from youtube_transcript_api._errors import VideoUnplayable

    class UpcomingApi:
        def fetch(self, video_id):
            raise VideoUnplayable(video_id, "This live event will begin in 119 minutes.", [])

    monkeypatch.setattr(fetch, "YouTubeTranscriptApi", UpcomingApi)
    with pytest.raises(fetch.UpcomingBroadcastError) as exc_info:
        fetch.get_transcript_text("ImEbI3588eM")
    assert isinstance(exc_info.value, RuntimeError)
    assert getattr(exc_info.value, "is_upcoming_broadcast", False) is True
    assert getattr(exc_info.value, "failure_category", None) == "UPCOMING_LIVE_EVENT"

    # Negative controls: generic VideoUnplayable, private, in-progress live, unknown errors, empty captions
    for bad_exc in (
        VideoUnplayable("abcdefghijk", "Video is private", []),
        VideoUnplayable("abcdefghijk", "This live stream is currently in progress", []),
        VideoUnplayable("abcdefghijk", "Video unavailable", []),
        VideoUnplayable("abcdefghijk", None, []),
        RuntimeError("This live event will begin in 119 minutes."),
    ):
        class BadApi:
            def fetch(self, video_id, _e=bad_exc):
                raise _e

        monkeypatch.setattr(fetch, "YouTubeTranscriptApi", BadApi)
        with pytest.raises(RuntimeError) as neg_info:
            fetch.get_transcript_text("abcdefghijk")
        assert not isinstance(neg_info.value, fetch.UpcomingBroadcastError)
