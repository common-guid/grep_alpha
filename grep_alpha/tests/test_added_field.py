"""`added` = frozen first-seen date; `date` = last updated."""
import datetime
import importlib.util
import os
import shutil
import tempfile

from src.yaml_manager import YAMLManager

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_spec = importlib.util.spec_from_file_location(
    "merge_watchlists", os.path.join(_ROOT, "update_pipeline", "scripts", "merge_watchlists.py"))
mw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mw)

TODAY = datetime.date.today().strftime("%Y-%m-%d")


def test_merge_new_symbol_gets_added_today():
    out = mw.merge_flipcharts_watchlist([], {"tickers": [{"symbol": "new", "thesis": "x", "tags": ""}]})
    assert out[0]["symbol"] == "NEW"
    assert out[0]["added"] == TODAY and out[0]["date"] == TODAY


def test_merge_existing_symbol_keeps_added_and_bumps_date():
    existing = [{"symbol": "AAPL", "status": "watching", "target_entry": None, "thesis": "old",
                 "tags": "Big_Tech", "date": "2026-08-01", "added": "2026-07-23"}]
    out = mw.merge_flipcharts_watchlist(existing, {"tickers": [{"symbol": "AAPL", "thesis": "fresh", "tags": ""}]})
    assert out[0]["added"] == "2026-07-23"
    assert out[0]["date"] == TODAY


def test_merge_existing_without_added_does_not_invent_one():
    existing = [{"symbol": "MSFT", "status": "watching", "target_entry": None, "thesis": "t", "tags": "Software"}]
    out = mw.merge_flipcharts_watchlist(existing, {"tickers": [{"symbol": "MSFT", "thesis": "new", "tags": ""}]})
    assert "added" not in out[0]


def test_merge_untouched_entry_passes_through():
    existing = [{"symbol": "X", "date": "2026-09-01", "added": "2026-07-28"}]
    out = mw.merge_flipcharts_watchlist(existing, {"tickers": []})
    assert out == existing


def _mgr():
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "t.yaml"), "w") as f:
        f.write("name: T\ntickers:\n  - symbol: AAPL\n    status: watching\n    thesis: ''\n"
                "    date: '2026-08-01'\n    added: '2026-07-23'\n")
    return d, YAMLManager(d)


def test_yaml_manager_add_sets_added_only_for_new():
    d, m = _mgr()
    try:
        m.add_ticker("t", "MSFT", "thesis")
        m.add_ticker("t", "AAPL", "dup")  # existing: no-op
        tk = {t["symbol"]: t for t in m.get_watchlist("t")["tickers"]}
        assert tk["MSFT"]["added"] == TODAY and tk["MSFT"]["date"] == TODAY
        assert tk["AAPL"]["added"] == "2026-07-23" and tk["AAPL"]["date"] == "2026-08-01"
    finally:
        shutil.rmtree(d)


def test_yaml_manager_updates_never_change_added():
    d, m = _mgr()
    try:
        m.update_ticker_status("t", "AAPL", "trimmed")
        m.update_thesis("t", "AAPL", "more")
        t = m.get_watchlist("t")["tickers"][0]
        assert t["added"] == "2026-07-23"
        assert t["date"] == TODAY
    finally:
        shutil.rmtree(d)


def test_legacy_core_holding_status_maps_to_watching():
    from backend.main import TickerCreate, TickerUpdate
    assert TickerCreate(symbol="AAPL", status="core_holding").status == "watching"
    assert TickerUpdate(status="core_holding").status == "watching"
    assert TickerUpdate(status="trimmed").status == "trimmed"
    assert TickerUpdate().status is None


def test_preserves_extra_fields_thesis_prefix_and_noop():
    existing = [{'symbol': 'AAPL', 'status': 'held', 'thesis': ' old thesis  ',
                 'tags': 'Big_Tech', 'date': '2020-01-01', 'custom': {'x': 1}}]
    extracted = {'tickers': [{'symbol': 'AAPL', 'thesis': 'fresh', 'tags': 'Big_Tech'}]}
    first = mw.merge_flipcharts_watchlist(existing, extracted)
    assert first[0]['custom'] == {'x': 1}
    assert first[0]['thesis'].startswith(existing[0]['thesis'])
    assert mw.merge_flipcharts_watchlist(first, extracted) == first
    doc = {'name': 'test', 'updated': '2020-01-01', 'custom': 42, 'tickers': first}
    assert mw.merge_grep_alpha_watchlist(doc, extracted) == doc


def test_corrupt_existing_inputs_rejected():
    import pytest
    extracted = {'tickers': []}
    for data in (None, {}, [{'symbol': 'AAPL'}, {'symbol': 'aapl'}], [{}]):
        with pytest.raises(ValueError):
            mw.merge_flipcharts_watchlist(data, extracted)


def test_cli_noop_and_candidate_failure_leave_originals(tmp_path, monkeypatch):
    import sys
    import pytest
    import yaml
    flip = tmp_path / 'flip.yaml'
    other = tmp_path / 'idb.yaml'
    extracted = tmp_path / 'extracted.yaml'
    flip.write_text('# preserve formatting\n- symbol: AAPL\n  thesis: old\n  tags: Big_Tech\n')
    other.write_text('name: test\nupdated: old\ntickers:\n- symbol: AAPL\n  thesis: old\n  tags: Big_Tech\n')
    extracted.write_text(yaml.safe_dump({'tickers': [{'symbol': 'AAPL', 'thesis': '', 'tags': 'Big_Tech'}]}))
    before = (flip.read_bytes(), other.read_bytes())
    monkeypatch.setattr(sys, 'argv', ['merge', '--extracted', str(extracted), '--flipcharts-path', str(flip), '--grep-alpha-path', str(other), '--backups-dir', str(tmp_path / 'backups')])
    mw.main()
    assert (flip.read_bytes(), other.read_bytes()) == before
    other.write_text('tickers: [broken')
    with pytest.raises(Exception):
        mw.main()
    assert flip.read_bytes() == before[0]
    other.unlink()
    with pytest.raises(ValueError):
        mw.main()
    assert flip.read_bytes() == before[0]
    other.write_text('name: test\ntickers:\n- symbol: AAPL\n- symbol: aapl\n')
    with pytest.raises(ValueError):
        mw.main()
    assert flip.read_bytes() == before[0]


def test_candidate_write_failure_does_not_replace_originals(tmp_path, monkeypatch):
    import sys
    import pytest
    import yaml
    flip, other, extracted = (tmp_path / n for n in ('flip.yaml', 'other.yaml', 'extracted.yaml'))
    flip.write_text('[]\n')
    other.write_text('name: test\ntickers: []\n')
    extracted.write_text(yaml.safe_dump({'tickers': [{'symbol': 'AAPL', 'tags': 'Big_Tech', 'thesis': 'new'}]}))
    before = flip.read_bytes(), other.read_bytes()
    monkeypatch.setattr(sys, 'argv', ['merge', '--extracted', str(extracted), '--flipcharts-path', str(flip), '--grep-alpha-path', str(other), '--backups-dir', str(tmp_path / 'backups')])
    original = mw.tempfile.NamedTemporaryFile
    calls = []
    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError('fixture write failure')
        return original(*args, **kwargs)
    monkeypatch.setattr(mw.tempfile, 'NamedTemporaryFile', fail_second)
    with pytest.raises(OSError):
        mw.main()
    assert (flip.read_bytes(), other.read_bytes()) == before
