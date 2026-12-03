"""Offline S2 controller tests: staged prepare->extract->finalize, CoS abandon, contention, and lifecycle safety."""
from __future__ import annotations

import datetime
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _load_job_module(code_root: Path = ROOT):
    spec = importlib.util.spec_from_file_location("watchlist_job", code_root / "update_pipeline/watchlist_job.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["watchlist_job"] = mod
    spec.loader.exec_module(mod)
    return mod


def _init_fixture_repo(repo: Path, flip_text: Optional[str] = None, ga_text: Optional[str] = None) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Fixture"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "fixture@example.invalid"], check=True)
    flip = repo / "FlipCharts/watchlist.yaml"
    other = repo / "grep_alpha/watchlists/IDB_top_50.yaml"
    flip.parent.mkdir(parents=True, exist_ok=True)
    other.parent.mkdir(parents=True, exist_ok=True)
    flip.write_text(
        flip_text
        if flip_text is not None
        else textwrap.dedent(
            """\
            - symbol: AAPL
              status: trimmed
              target_entry: 170.5
              thesis: '2026-08-01:Manual conviction thesis'
              tags: Big_Tech
              date: '2026-08-01'
              added: '2026-07-23'
              custom_note: keep-me
            - symbol: LEGACY
              status: watching
              target_entry: null
              thesis: 'old legacy thesis'
              tags: Software
              date: '2026-07-01'
            """
        ),
        encoding="utf-8",
    )
    other.write_text(
        ga_text
        if ga_text is not None
        else textwrap.dedent(
            """\
            name: ibd top 50
            updated: '2026-08-01'
            custom_header: keep-header
            tickers:
            - symbol: AAPL
              status: trimmed
              target_entry: 170.5
              thesis: '2026-08-01:Manual conviction thesis'
              tags: Big_Tech
              date: '2026-08-01'
              added: '2026-07-23'
              custom_note: keep-me
            """
        ),
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "-C", str(repo), "add", "FlipCharts/watchlist.yaml", "grep_alpha/watchlists/IDB_top_50.yaml"],
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fixture baseline"], check=True)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _copy_code_snapshot(dest: Path) -> Path:
    """Create a writable copy of code/prompt/taxonomy files for code-drift/symlink tests."""
    rels = [
        "available-tags.md",
        "update_pipeline/watchlist_job.py",
        "update_pipeline/antigravity_extraction_prompt.md",
        "update_pipeline/hermes_weekly_prompt.md",
        "update_pipeline/scripts/fetch_transcripts.py",
        "update_pipeline/scripts/run_agent_extraction.py",
        "update_pipeline/scripts/merge_watchlists.py",
    ]
    for rel in rels:
        src = ROOT / rel
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    return dest


def _write_fake_agy(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    script = f"#!{sys.executable}\n{textwrap.dedent(body).lstrip()}\n"
    path.write_text(script, encoding="utf-8")
    os.chmod(path, 0o700)
    return path


def _sample_video(now: datetime.datetime, video_id: str = "abcdefghijk") -> Dict[str, Any]:
    return {
        "video_id": video_id,
        "title": "Stock Market Today: Nvidia and Apple Lead Tech Rally",
        "published": (now - datetime.timedelta(days=1)).isoformat(),
        "link": f"https://www.youtube.com/watch?v={video_id}",
    }


def _make_config(
    job,
    tmp_path: Path,
    *,
    code_root: Path = ROOT,
    repo: Optional[Path] = None,
    agy_exe: Optional[Path] = None,
    videos: Optional[Any] = None,
    captions: Optional[Dict[str, str]] = None,
    pending_pr: Optional[Dict[str, Any]] = None,
    now: Optional[datetime.datetime] = None,
    watchdog_timeout_sec: float = 15.0,
    reap_timeout_sec: float = 4.0,
    lock_timeout_sec: float = 2.0,
):
    fixed_now = now or datetime.datetime(2026, 11, 30, 12, 0, 0, tzinfo=datetime.timezone.utc)
    if repo is None:
        repo = tmp_path / "repo"
        if not (repo / ".git").exists():
            _init_fixture_repo(repo)
    vid_list = [_sample_video(fixed_now)] if videos is None else videos
    cap_map = (
        {"abcdefghijk": "AAPL broke out on strong iPhone demand while NVDA surged on AI chip sales."}
        if captions is None
        else captions
    )

    def _discover(_days: int):
        if isinstance(vid_list, dict):
            return vid_list
        return {
            "videos": vid_list,
            "feed_entry_count": len(vid_list) + 1,
            "oldest_feed_published": (fixed_now - datetime.timedelta(days=14)).isoformat(),
            "newest_feed_published": (fixed_now - datetime.timedelta(days=1)).isoformat(),
        }

    def _caption(video_id: str) -> Tuple[str, str]:
        if video_id not in cap_map:
            raise RuntimeError(f"caption missing for {video_id}")
        return cap_map[video_id], "fixture"

    return job.JobConfig(
        code_root=code_root,
        data_repo=repo,
        state_dir=tmp_path / "state",
        tmp_dir=tmp_path / "scratch",
        base_ref="master",
        agy_executable=agy_exe,
        watchdog_timeout_sec=watchdog_timeout_sec,
        reap_timeout_sec=reap_timeout_sec,
        lock_timeout_sec=lock_timeout_sec,
        check_pending_pr=lambda _r: pending_pr,
        discover_videos=_discover,
        fetch_caption=_caption,
        now_fn=lambda: fixed_now,
    )


def _standard_fake_agy(path: Path, record_file: Path, count_file: Path, *, include_observed_model: bool = False) -> Path:
    return _write_fake_agy(
        path,
        f"""
        import json, os, re, sys
        from pathlib import Path

        count_path = Path({str(count_file)!r})
        prev = int(count_path.read_text()) if count_path.exists() else 0
        count_path.write_text(str(prev + 1))

        argv = sys.argv[:]
        prompt = argv[argv.index("--print") + 1]
        m_run = re.search(r"\\*\\*Run ID:\\*\\* `([^`]+)`", prompt)
        run_id = m_run.group(1)
        m_man = re.search(r"\\*\\*Manifest Path:\\*\\* `([^`]+)`", prompt)
        manifest = json.loads(Path(m_man.group(1)).read_text(encoding="utf-8"))

        Path({str(record_file)!r}).write_text(json.dumps({{
            "argv": argv,
            "cwd": os.getcwd(),
            "has_gemini_key": "GEMINI_API_KEY" in os.environ,
        }}, indent=2), encoding="utf-8")

        vid = manifest["videos"][0]["video_id"]
        envelope = {{
            "status": "SUCCESS",
            "conversation_id": "conv-fake-001",
            "usage": {{"input_tokens": 120, "output_tokens": 45}},
            "structured_output": {{
                "run_id": run_id,
                "videos_reviewed": [vid],
                "tickers": [
                    {{
                        "symbol": "AAPL",
                        "tags": ["Big_Tech", "Hardware"],
                        "thesis": "Strong iPhone demand breakout",
                        "evidence": [{{"video_id": vid, "quote": "AAPL broke out on strong iPhone demand"}}],
                    }},
                    {{
                        "symbol": "NVDA",
                        "tags": ["Semi-Fabless", "AI_Adjacent"],
                        "thesis": "AI chip sales surge",
                        "evidence": [{{"video_id": vid, "quote": "NVDA surged on AI chip sales"}}],
                    }},
                ],
            }},
        }}
        if {include_observed_model!r}:
            envelope["model"] = "gemini-4-hydrogen-medium"
            envelope["effort"] = "medium"
        print(json.dumps(envelope))
        """,
    )


def test_prepare_extract_finalize_with_local_repository(tmp_path):
    """Full offline staged flow: prepare -> fake AGY -> finalize, manual field preservation, exact argv, reuse, and publish refusal."""
    job = _load_job_module()
    record_file = tmp_path / "agy_record.json"
    count_file = tmp_path / "agy_count.txt"
    fake_agy = _standard_fake_agy(tmp_path / "fake_agy.py", record_file, count_file, include_observed_model=False)
    cfg = _make_config(job, tmp_path, agy_exe=fake_agy)

    prep = job.prepare(cfg, days=7)
    run_id = prep["run_id"]
    assert prep["status"] == "PREPARED"
    assert prep["video_count"] == 1
    assert "AAPL broke out" not in json.dumps(prep)

    run_dir = cfg.state_dir / "runs" / run_id
    run_data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert stat.S_IMODE(cfg.state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((run_dir / "evidence").stat().st_mode) == 0o700
    assert stat.S_IMODE((cfg.state_dir / "active_claim.json").stat().st_mode) == 0o600
    assert (run_dir / "backups/watchlist.yaml").exists()
    assert (run_dir / "backups/IDB_top_50.yaml").exists()

    # Extract
    ext = job.extract(cfg, run_id)
    assert ext["status"] == "COMPLETED"
    assert ext["ticker_count"] == 2
    assert ext["requested_model"] == "gemini-4-hydrogen-medium"
    assert ext["requested_effort"] == "medium"
    assert ext["observed_model"] is None  # never guesses effective routing
    assert ext["observed_effort"] is None
    assert ext["reused_receipt"] is False
    assert ext["quiescent"] is True and ext["reap_exhausted"] is True
    assert "AAPL broke out" not in json.dumps(ext)

    # Verify exact fixed AGY argv, isolated cwd, no GEMINI_API_KEY, cold conversation
    rec = json.loads(record_file.read_text(encoding="utf-8"))
    argv = rec["argv"]
    assert argv[0] == str(fake_agy)
    assert argv[1:15] == [
        "--model", "gemini-4-hydrogen-medium",
        "--effort", "medium",
        "--mode", "plan",
        "--output-format", "json",
        "--json-schema", job.canonical_schema_json(),
        "--print-timeout", "15m",
        "--settings", '{"useG1Credits":false}',
    ]
    assert argv[15] == "--print"
    assert run_id in argv[16]
    assert run_data["manifest_path"] in argv[16]
    assert "--continue" not in argv
    assert "--conversation" not in argv
    assert "--dangerously-skip-permissions" not in argv
    assert Path(rec["cwd"]).resolve() == Path(run_data["evidence_dir"]).resolve()
    assert rec["has_gemini_key"] is False
    assert stat.S_IMODE((Path(run_data["evidence_dir"]) / "agy_stdout.raw").stat().st_mode) == 0o600

    # Repeat extract must revalidate and reuse immutable receipt WITHOUT spawning child again
    ext2 = job.extract(cfg, run_id)
    assert ext2["reused_receipt"] is True
    assert ext2["extraction_sha256"] == ext["extraction_sha256"]
    assert int(count_file.read_text()) == 1

    # Finalize using S1 real merger in isolated worktree
    fin = job.finalize(cfg, run_id)
    assert fin["status"] == "FINALIZED"
    assert fin["changed"] is True
    assert fin["reused_result"] is False
    assert set(fin["changed_files"]) == {"FlipCharts/watchlist.yaml", "grep_alpha/watchlists/IDB_top_50.yaml"}

    wt = Path(run_data["worktree_path"])
    flip_data = yaml.safe_load((wt / "FlipCharts/watchlist.yaml").read_text(encoding="utf-8"))
    ga_data = yaml.safe_load((wt / "grep_alpha/watchlists/IDB_top_50.yaml").read_text(encoding="utf-8"))

    by_sym = {t["symbol"]: t for t in flip_data}
    assert by_sym["AAPL"]["status"] == "trimmed"
    assert by_sym["AAPL"]["target_entry"] == 170.5
    assert by_sym["AAPL"]["added"] == "2026-07-23"
    assert by_sym["AAPL"]["custom_note"] == "keep-me"
    assert by_sym["AAPL"]["thesis"].startswith("2026-08-01:Manual conviction thesis")
    assert "Strong iPhone demand breakout" in by_sym["AAPL"]["thesis"]
    assert "Hardware" in by_sym["AAPL"]["tags"]
    assert "added" not in by_sym["LEGACY"]
    assert by_sym["NVDA"]["status"] == "watching"
    assert ga_data["custom_header"] == "keep-header"
    assert any(t["symbol"] == "NVDA" for t in ga_data["tickers"])

    # Worktree must have ONLY the two watchlists modified, zero untracked backups
    porcelain = subprocess.run(
        ["git", "-C", str(wt), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True, text=True, check=True,
    ).stdout
    changed_paths = [line[3:].strip() for line in porcelain.splitlines() if line.strip()]
    assert set(changed_paths) == {"FlipCharts/watchlist.yaml", "grep_alpha/watchlists/IDB_top_50.yaml"}

    # Repeat finalize reuses stored result and keeps bytes identical
    bytes_before = (
        (wt / "FlipCharts/watchlist.yaml").read_bytes(),
        (wt / "grep_alpha/watchlists/IDB_top_50.yaml").read_bytes(),
    )
    fin2 = job.finalize(cfg, run_id)
    assert fin2["reused_result"] is True
    assert fin2["candidate_hashes"] == fin["candidate_hashes"]
    assert (
        (wt / "FlipCharts/watchlist.yaml").read_bytes(),
        (wt / "grep_alpha/watchlists/IDB_top_50.yaml").read_bytes(),
    ) == bytes_before

    # Publish refuses without explicit GitHub repository selection and leaves claim intact
    with pytest.raises(job.WatchlistJobError) as exc_pub:
        job.publish(cfg, run_id)
    assert exc_pub.value.code == "MISSING_GITHUB_REPO"
    assert (cfg.state_dir / "active_claim.json").exists()


def test_finalize_noop_preserves_exact_bytes(tmp_path):
    """Semantic no-op merge preserves exact original file bytes and comments."""
    job = _load_job_module()
    repo = tmp_path / "repo"
    flip_raw = "# keep comment\n- symbol: AAPL\n  status: trimmed\n  thesis: '2026-08-01:Strong iPhone demand breakout'\n  tags: Big_Tech\n  date: '2026-08-01'\n  added: '2026-07-23'\n"
    ga_raw = "name: ibd top 50\nupdated: '2026-08-01'\ntickers:\n- symbol: AAPL\n  status: trimmed\n  thesis: '2026-08-01:Strong iPhone demand breakout'\n  tags: Big_Tech\n  date: '2026-08-01'\n  added: '2026-07-23'\n"
    _init_fixture_repo(repo, flip_text=flip_raw, ga_text=ga_raw)

    fake_agy = _write_fake_agy(
        tmp_path / "fake_agy_noop.py",
        """
        import json, re, sys
        from pathlib import Path
        prompt = sys.argv[sys.argv.index("--print") + 1]
        run_id = re.search(r"\\*\\*Run ID:\\*\\* `([^`]+)`", prompt).group(1)
        manifest = json.loads(Path(re.search(r"\\*\\*Manifest Path:\\*\\* `([^`]+)`", prompt).group(1)).read_text())
        vid = manifest["videos"][0]["video_id"]
        print(json.dumps({
            "status": "SUCCESS",
            "structured_output": {
                "run_id": run_id,
                "videos_reviewed": [vid],
                "tickers": [{
                    "symbol": "AAPL",
                    "tags": ["Big_Tech"],
                    "thesis": "Strong iPhone demand breakout",
                    "evidence": [{"video_id": vid, "quote": "AAPL broke out on strong iPhone demand"}],
                }],
            },
        }))
        """,
    )
    cfg = _make_config(job, tmp_path, repo=repo, agy_exe=fake_agy)
    prep = job.prepare(cfg, days=7)
    job.extract(cfg, prep["run_id"])
    fin = job.finalize(cfg, prep["run_id"])
    assert fin["status"] == "NO_OP"
    assert fin["changed"] is False
    assert fin["candidate_hashes"] == fin["baseline_hashes"]
    wt = Path(json.loads((cfg.state_dir / "runs" / prep["run_id"] / "run.json").read_text())["worktree_path"])
    assert (wt / "FlipCharts/watchlist.yaml").read_text(encoding="utf-8") == flip_raw
    assert (wt / "grep_alpha/watchlists/IDB_top_50.yaml").read_text(encoding="utf-8") == ga_raw


def test_complete_empty_discovery_skips_child_and_stays_readable(tmp_path):
    """Explicit complete-empty discovery produces NO_CHANGE without spawning AGY."""
    job = _load_job_module()
    marker = tmp_path / "should_not_run.txt"
    fake_agy = _write_fake_agy(
        tmp_path / "fake_agy_forbidden.py",
        f"""
        from pathlib import Path
        Path({str(marker)!r}).write_text("RAN")
        """,
    )
    cfg = _make_config(job, tmp_path, agy_exe=fake_agy, videos=[])
    prep = job.prepare(cfg, days=7)
    assert prep["status"] == "NO_CHANGE"
    assert prep["video_count"] == 0

    ext = job.extract(cfg, prep["run_id"])
    assert ext["status"] == "NO_CHANGE"
    assert ext["skipped_inference"] is True
    assert not marker.exists()

    fin = job.finalize(cfg, prep["run_id"])
    assert fin["status"] == "NO_CHANGE"
    assert fin["changed"] is False
    assert fin["candidate_hashes"] == fin["baseline_hashes"]
    assert fin["skipped_publication"] is True
    assert fin["coverage_advanced"] is True
    assert fin["claim_released"] is True
    assert not (cfg.state_dir / "active_claim.json").exists()
    cov = json.loads((cfg.state_dir / "coverage.json").read_text(encoding="utf-8"))
    assert cov["last_run_id"] == prep["run_id"]
    assert cov["outcome"] == "NO_CHANGE"


def test_prepare_blocks_pending_pr_history_gaps_and_partial_captions(tmp_path):
    """Verify pending PR, unknown history, >21d gap, missing feed history, overlap window, and partial captions."""
    job = _load_job_module()
    now = datetime.datetime(2026, 11, 30, 12, 0, 0, tzinfo=datetime.timezone.utc)

    # 1. Unknown history (first run without --days)
    cfg_no_days = _make_config(job, tmp_path / "c1", now=now)
    with pytest.raises(job.WatchlistJobError) as exc1:
        job.prepare(cfg_no_days, days=None)
    assert exc1.value.code == "UNKNOWN_COVERAGE_HISTORY"
    assert not (cfg_no_days.state_dir / "active_claim.json").exists()

    # 2. Pending refresh PR blocks and reports URL without advancing coverage
    cfg_pr = _make_config(
        job,
        tmp_path / "c2",
        now=now,
        pending_pr={"number": 42, "url": "https://github.com/example/repo/pull/42", "head_ref": "automated/watchlist-refresh-1"},
    )
    with pytest.raises(job.WatchlistJobError) as exc2:
        job.prepare(cfg_pr, days=7)
    assert exc2.value.code == "PENDING_REFRESH_PR"
    assert exc2.value.details["pending_pr_url"] == "https://github.com/example/repo/pull/42"
    assert not (cfg_pr.state_dir / "active_claim.json").exists()
    assert not (cfg_pr.state_dir / "coverage.json").exists()

    # 3. Coverage gap > 21 days blocks
    cfg_gap = _make_config(job, tmp_path / "c3", now=now)
    cfg_gap.state_dir.mkdir(parents=True, exist_ok=True)
    old_cov = {"last_covered_until": (now - datetime.timedelta(days=25)).isoformat()}
    cov_path = cfg_gap.state_dir / "coverage.json"
    cov_path.write_text(json.dumps(old_cov), encoding="utf-8")
    cov_before = cov_path.read_bytes()
    with pytest.raises(job.WatchlistJobError) as exc3:
        job.prepare(cfg_gap, days=7)
    assert exc3.value.code == "COVERAGE_GAP_EXCEEDS_LIMIT"
    assert cov_path.read_bytes() == cov_before

    # 4. Missing feed history (oldest entry newer than window_start) blocks
    cfg_feed = _make_config(
        job,
        tmp_path / "c4",
        now=now,
        videos={
            "videos": [_sample_video(now)],
            "feed_entry_count": 1,
            "oldest_feed_published": (now - datetime.timedelta(days=2)).isoformat(),
        },
    )
    with pytest.raises(job.WatchlistJobError) as exc4:
        job.prepare(cfg_feed, days=7)
    assert exc4.value.code == "MISSING_FEED_HISTORY"
    assert not (cfg_feed.state_dir / "active_claim.json").exists()

    # 5. Partial caption failure blocks, lists omitted video IDs, never advances coverage
    v1 = _sample_video(now, "video111111")
    v2 = _sample_video(now, "video222222")
    cfg_partial = _make_config(
        job,
        tmp_path / "c5",
        now=now,
        videos=[v1, v2],
        captions={"video111111": "Valid transcript text"},
    )
    with pytest.raises(job.WatchlistJobError) as exc5:
        job.prepare(cfg_partial, days=7)
    assert exc5.value.code == "PARTIAL_CAPTION_FAILURE"
    assert exc5.value.details["omitted_video_ids"] == ["video222222"]
    assert not (cfg_partial.state_dir / "active_claim.json").exists()
    assert not (cfg_partial.state_dir / "coverage.json").exists()

    # 6. Later window derived from coverage.json with overlap
    cfg_cov = _make_config(job, tmp_path / "c6", now=now)
    cfg_cov.state_dir.mkdir(parents=True, exist_ok=True)
    last_until = now - datetime.timedelta(days=7)
    (cfg_cov.state_dir / "coverage.json").write_text(
        json.dumps({"last_covered_until": last_until.isoformat()}), encoding="utf-8"
    )
    prep_cov = job.prepare(cfg_cov, days=None)
    assert prep_cov["status"] == "PREPARED"
    expected_start = (last_until - datetime.timedelta(days=1)).isoformat()
    assert prep_cov["window_start"] == expected_start


def test_malicious_paths_symlinks_code_and_asset_drift_refused(tmp_path):
    """Reject path traversal, symlinks, code/prompt/taxonomy drift, and extra worktree artifacts."""
    job = _load_job_module()
    code_copy = _copy_code_snapshot(tmp_path / "code_copy")
    record_file = tmp_path / "rec.json"
    count_file = tmp_path / "cnt.txt"
    fake_agy = _standard_fake_agy(tmp_path / "fake_agy.py", record_file, count_file)
    cfg = _make_config(job, tmp_path, code_root=code_copy, agy_exe=fake_agy)

    # 1. Path traversal run_id rejected
    with pytest.raises(job.WatchlistJobError) as exc_id:
        job.extract(cfg, "../escape")
    assert exc_id.value.code == "INVALID_RUN_ID"

    # 2. Prepare clean run, then replace transcript with symlink -> rejected at extract
    prep = job.prepare(cfg, days=7)
    run_id = prep["run_id"]
    run_dir = cfg.state_dir / "runs" / run_id
    manifest = json.loads((run_dir / "inputs/manifest.json").read_text(encoding="utf-8"))
    t_path = Path(manifest["videos"][0]["transcript_path"])
    outside = tmp_path / "outside.txt"
    outside.write_text(t_path.read_text(encoding="utf-8"), encoding="utf-8")
    t_path.unlink()
    t_path.symlink_to(outside)

    with pytest.raises(job.WatchlistJobError) as exc_sym:
        job.extract(cfg, run_id)
    assert exc_sym.value.code == "SYMLINK_REJECTED"
    assert not count_file.exists()

    # Restore real file, now tamper prompt template -> CODE_OR_ASSET_DRIFT
    t_path.unlink()
    shutil.copy2(outside, t_path)
    prompt_file = code_copy / "update_pipeline/antigravity_extraction_prompt.md"
    orig_prompt = prompt_file.read_bytes()
    prompt_file.write_bytes(orig_prompt + b"\n# drifted\n")

    with pytest.raises(job.WatchlistJobError) as exc_drift:
        job.extract(cfg, run_id)
    assert exc_drift.value.code == "CODE_OR_ASSET_DRIFT"
    assert not count_file.exists()

    # Restore prompt, run extract cleanly, then drop extra untracked file in worktree -> finalize refuses
    prompt_file.write_bytes(orig_prompt)
    ext = job.extract(cfg, run_id)
    assert ext["status"] == "COMPLETED"

    wt = Path(json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["worktree_path"])
    (wt / "unauthorized.txt").write_text("rogue file", encoding="utf-8")
    with pytest.raises(job.WatchlistJobError) as exc_wt:
        job.finalize(cfg, run_id)
    assert exc_wt.value.code == "UNEXPECTED_WORKTREE_ARTIFACTS"


def test_invalid_agy_outputs_denied_auth_quota_malformed_wrong_binding_and_redaction(tmp_path):
    """Verify strict envelope/S1 validation, no prose salvage, no auto-retry, and secret redaction."""
    job = _load_job_module()
    secret = "SYNTHETIC_SECRET_TOKEN_987654321"

    cases = [
        (
            "auth_secret",
            f"import sys; sys.stderr.write('401 Unauthorized api_key={secret}\\n'); sys.exit(1)",
            "AGY_AUTH_FAILURE",
        ),
        (
            "quota_secret",
            f"import sys; sys.stderr.write('Quota limit exceeded token={secret}\\n'); sys.exit(1)",
            "AGY_QUOTA_OR_CREDITS_FAILURE",
        ),
        (
            "denied_exit0",
            f"import json; print(json.dumps({{'status': 'DENIED', 'error': 'permission denied {secret}'}}))",
            "AGY_PERMISSION_DENIED",
        ),
        (
            "prose_no_salvage",
            """
            import json
            print(json.dumps({
                "status": "SUCCESS",
                "response": "```json\\n{\\"run_id\\": \\"x\\", \\"videos_reviewed\\": [], \\"tickers\\": []}\\n```",
                "structured_output": None,
            }))
            """,
            "MISSING_STRUCTURED_OUTPUT",
        ),
        (
            "malformed_json",
            f"print('not json at all {secret}')",
            "MALFORMED_ENVELOPE_JSON",
        ),
        (
            "wrong_run_id",
            """
            import json
            print(json.dumps({
                "status": "SUCCESS",
                "structured_output": {
                    "run_id": "WRONG-RUN-ID",
                    "videos_reviewed": ["abcdefghijk"],
                    "tickers": [{
                        "symbol": "AAPL",
                        "tags": ["Big_Tech"],
                        "thesis": "x",
                        "evidence": [{"video_id": "abcdefghijk", "quote": "AAPL broke out"}],
                    }],
                },
            }))
            """,
            "EXTRACTION_VALIDATION_FAILED",
        ),
        (
            "empty_tickers_nonempty_batch",
            """
            import json, re, sys
            prompt = sys.argv[sys.argv.index("--print") + 1]
            run_id = re.search(r"\\*\\*Run ID:\\*\\* `([^`]+)`", prompt).group(1)
            print(json.dumps({
                "status": "SUCCESS",
                "structured_output": {"run_id": run_id, "videos_reviewed": ["abcdefghijk"], "tickers": []},
            }))
            """,
            "EXTRACTION_VALIDATION_FAILED",
        ),
    ]

    for idx, (label, body, expected_code) in enumerate(cases):
        case_dir = tmp_path / f"case_{idx}_{label}"
        count_file = case_dir / "count.txt"
        case_dir.mkdir(parents=True, exist_ok=True)
        wrapped = (
            "from pathlib import Path\n"
            f"c = Path({str(count_file)!r})\n"
            "c.write_text(str((int(c.read_text()) if c.exists() else 0) + 1))\n"
            + textwrap.dedent(body).lstrip()
        )
        fake_agy = _write_fake_agy(case_dir / "fake_agy.py", wrapped)
        cfg = _make_config(job, case_dir, agy_exe=fake_agy)
        prep = job.prepare(cfg, days=7)
        run_id = prep["run_id"]

        with pytest.raises(job.WatchlistJobError) as exc:
            job.extract(cfg, run_id)
        assert exc.value.code == expected_code, f"{label}: got {exc.value.code}"
        # Secret must NEVER leak into exception message, details, or receipt file!
        assert secret not in str(exc.value)
        assert secret not in json.dumps(exc.value.details)
        receipt_text = (cfg.state_dir / "runs" / run_id / "extraction_receipt.json").read_text(encoding="utf-8")
        assert secret not in receipt_text
        # Claim must remain held
        assert (cfg.state_dir / "active_claim.json").exists()
        # No automatic retry allowed on failed extraction
        with pytest.raises(job.WatchlistJobError) as exc_retry:
            job.extract(cfg, run_id)
        assert exc_retry.value.code == "EXTRACTION_ALREADY_ATTEMPTED"
        assert int(count_file.read_text()) == 1


def test_finalize_write_interruption_prevents_partial_pair_success(tmp_path):
    """If finalize is interrupted after writing only file 1 of 2, re-entry MUST refuse."""
    job = _load_job_module()
    fake_agy = _standard_fake_agy(tmp_path / "fake_agy.py", tmp_path / "rec.json", tmp_path / "cnt.txt")
    cfg = _make_config(job, tmp_path, agy_exe=fake_agy)
    prep = job.prepare(cfg, days=7)
    run_id = prep["run_id"]
    job.extract(cfg, run_id)

    writes = []

    def fail_on_second(staged: Path, target: Path) -> None:
        writes.append(target.name)
        if len(writes) == 2:
            raise OSError("simulated mid-pair write interruption")
        job._default_write_candidate(staged, target)

    cfg.write_candidate_fn = fail_on_second
    with pytest.raises(job.WatchlistJobError) as exc1:
        job.finalize(cfg, run_id)
    assert exc1.value.code == "FINALIZE_WRITE_INTERRUPTED"
    assert len(writes) == 2

    # Even with healthy writer restored, re-entry MUST refuse partial pair!
    cfg.write_candidate_fn = None
    with pytest.raises(job.WatchlistJobError) as exc2:
        job.finalize(cfg, run_id)
    assert exc2.value.code == "INTERRUPTED_FINALIZATION"
    assert not (cfg.state_dir / "runs" / run_id / "result.json").exists()


def test_separate_process_prepare_extract_and_abandon_contention(tmp_path):
    """Real separate-process races prove flock+claim serialization, zero double-launch, and non-blocking extraction."""
    job = _load_job_module()
    repo = tmp_path / "repo"
    _init_fixture_repo(repo)
    state_dir = tmp_path / "state"
    scratch_dir = tmp_path / "scratch"

    # (a) Two separate real processes race `prepare` simultaneously -> exactly one succeeds
    prep_worker = tmp_path / "prep_worker.py"
    prep_worker.write_text(
        textwrap.dedent(
            f"""
            import datetime, importlib.util, json, sys, time
            from pathlib import Path
            spec = importlib.util.spec_from_file_location("watchlist_job", {str(ROOT / 'update_pipeline/watchlist_job.py')!r})
            job = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(job)
            go_file = Path(sys.argv[1])
            while not go_file.exists():
                time.sleep(0.01)
            now = datetime.datetime(2026, 11, 30, 12, 0, 0, tzinfo=datetime.timezone.utc)
            cfg = job.JobConfig(
                code_root=Path({str(ROOT)!r}),
                data_repo=Path({str(repo)!r}),
                state_dir=Path({str(state_dir)!r}),
                tmp_dir=Path({str(scratch_dir)!r}),
                check_pending_pr=lambda _r: None,
                discover_videos=lambda _d: {{
                    "videos": [{{
                        "video_id": "abcdefghijk",
                        "title": "Stock Market Today",
                        "published": (now - datetime.timedelta(days=1)).isoformat(),
                        "link": "https://www.youtube.com/watch?v=abcdefghijk",
                    }}],
                    "feed_entry_count": 2,
                    "oldest_feed_published": (now - datetime.timedelta(days=10)).isoformat(),
                    "newest_feed_published": (now - datetime.timedelta(days=1)).isoformat(),
                }},
                fetch_caption=lambda _v: ("AAPL broke out on strong iPhone demand while NVDA surged on AI chip sales.", "fixture"),
                now_fn=lambda: now,
            )
            try:
                res = job.prepare(cfg, days=7)
                print(json.dumps({{"ok": True, "run_id": res["run_id"]}}))
            except job.WatchlistJobError as e:
                print(json.dumps({{"ok": False, "code": e.code}}))
            """
        ),
        encoding="utf-8",
    )
    go_prep = tmp_path / "go_prep"
    p1 = subprocess.Popen([sys.executable, "-B", str(prep_worker), str(go_prep)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-B", str(prep_worker), str(go_prep)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.15)
    go_prep.write_text("GO", encoding="utf-8")
    o1, e1 = p1.communicate(timeout=20)
    o2, e2 = p2.communicate(timeout=20)
    assert p1.returncode == 0 and p2.returncode == 0, f"stderr: {e1} / {e2}"
    r1, r2 = json.loads(o1), json.loads(o2)
    assert sorted([r1["ok"], r2["ok"]]) == [False, True], (r1, r2)
    winner = r1 if r1["ok"] else r2
    loser = r2 if r1["ok"] else r1
    assert loser["code"] == "ACTIVE_RUN_EXISTS"
    run_id = winner["run_id"]

    # (b) While another real process holds state.lock, extract MUST block/fail with LOCK_CONTENDED and NEVER launch!
    count_file = tmp_path / "extract_count.txt"
    ready_file = tmp_path / "child_ready.txt"
    release_file = tmp_path / "child_release.txt"
    fake_agy = _write_fake_agy(
        tmp_path / "fake_agy_sync.py",
        f"""
        import json, re, sys, time
        from pathlib import Path
        c = Path({str(count_file)!r})
        c.write_text(str((int(c.read_text()) if c.exists() else 0) + 1))
        Path({str(ready_file)!r}).write_text("READY")
        deadline = time.monotonic() + 10.0
        while not Path({str(release_file)!r}).exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        prompt = sys.argv[sys.argv.index("--print") + 1]
        run_id = re.search(r"\\*\\*Run ID:\\*\\* `([^`]+)`", prompt).group(1)
        manifest = json.loads(Path(re.search(r"\\*\\*Manifest Path:\\*\\* `([^`]+)`", prompt).group(1)).read_text())
        vid = manifest["videos"][0]["video_id"]
        print(json.dumps({{
            "status": "SUCCESS",
            "structured_output": {{
                "run_id": run_id,
                "videos_reviewed": [vid],
                "tickers": [{{
                    "symbol": "AAPL",
                    "tags": ["Big_Tech"],
                    "thesis": "demand",
                    "evidence": [{{"video_id": vid, "quote": "AAPL broke out"}}],
                }}],
            }},
        }}))
        """,
    )

    lock_ready = tmp_path / "lock_ready"
    lock_release = tmp_path / "lock_release"
    lock_holder = tmp_path / "lock_holder.py"
    lock_holder.write_text(
        textwrap.dedent(
            f"""
            import fcntl, os, time
            from pathlib import Path
            fd = os.open({str(state_dir / 'state.lock')!r}, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            Path({str(lock_ready)!r}).write_text("LOCKED")
            deadline = time.monotonic() + 10.0
            while not Path({str(lock_release)!r}).exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            """
        ),
        encoding="utf-8",
    )
    holder_proc = subprocess.Popen([sys.executable, "-B", str(lock_holder)])
    try:
        t0 = time.monotonic()
        while not lock_ready.exists() and time.monotonic() - t0 < 5.0:
            time.sleep(0.01)
        assert lock_ready.exists()

        cfg_contend = job.JobConfig(
            code_root=ROOT,
            data_repo=repo,
            state_dir=state_dir,
            tmp_dir=scratch_dir,
            agy_executable=fake_agy,
            lock_timeout_sec=0.2,
        )
        with pytest.raises(job.WatchlistJobError) as exc_lock:
            job.extract(cfg_contend, run_id)
        assert exc_lock.value.code == "LOCK_CONTENDED"
        assert not count_file.exists(), "Writer MUST NOT launch while state.lock is held!"
    finally:
        lock_release.write_text("RELEASE", encoding="utf-8")
        holder_proc.wait(timeout=5)

    # (c) Two separate processes race `extract` simultaneously + `abandon` checks while child runs (proving lock NOT held for 15m!)
    ext_worker = tmp_path / "ext_worker.py"
    ext_worker.write_text(
        textwrap.dedent(
            f"""
            import importlib.util, json, sys, time
            from pathlib import Path
            spec = importlib.util.spec_from_file_location("watchlist_job", {str(ROOT / 'update_pipeline/watchlist_job.py')!r})
            job = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(job)
            go_file = Path(sys.argv[1])
            while not go_file.exists():
                time.sleep(0.01)
            cfg = job.JobConfig(
                code_root=Path({str(ROOT)!r}),
                data_repo=Path({str(repo)!r}),
                state_dir=Path({str(state_dir)!r}),
                tmp_dir=Path({str(scratch_dir)!r}),
                agy_executable=Path({str(fake_agy)!r}),
                watchdog_timeout_sec=15.0,
                lock_timeout_sec=2.0,
            )
            try:
                res = job.extract(cfg, {run_id!r})
                print(json.dumps({{"ok": True, "status": res["status"]}}))
            except job.WatchlistJobError as e:
                print(json.dumps({{"ok": False, "code": e.code}}))
            """
        ),
        encoding="utf-8",
    )
    go_ext = tmp_path / "go_ext"
    ep1 = subprocess.Popen([sys.executable, "-B", str(ext_worker), str(go_ext)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    ep2 = subprocess.Popen([sys.executable, "-B", str(ext_worker), str(go_ext)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        time.sleep(0.15)
        go_ext.write_text("GO", encoding="utf-8")
        # Wait until fake AGY child is running
        t0 = time.monotonic()
        while not ready_file.exists() and time.monotonic() - t0 < 5.0:
            time.sleep(0.02)
        assert ready_file.exists()

        # While child is running, abandon MUST acquire short state.lock immediately and REFUSE (active!)
        cfg_ab = job.JobConfig(code_root=ROOT, data_repo=repo, state_dir=state_dir, tmp_dir=scratch_dir, lock_timeout_sec=0.5)
        t_ab = time.monotonic()
        with pytest.raises(job.WatchlistJobError) as exc_ab:
            job.abandon(cfg_ab, run_id, reason="check-while-running")
        assert time.monotonic() - t_ab < 0.5, "state.lock must NOT be held during child execution"
        assert exc_ab.value.code == "EXTRACTION_ACTIVE_OR_LAUNCH_GAP"
        assert (state_dir / "active_claim.json").exists()
    finally:
        release_file.write_text("GO", encoding="utf-8")
    eo1, ee1 = ep1.communicate(timeout=20)
    eo2, ee2 = ep2.communicate(timeout=20)
    assert ep1.returncode == 0 and ep2.returncode == 0, f"stderr: {ee1} / {ee2}"
    er1, er2 = json.loads(eo1), json.loads(eo2)
    assert sorted([er1["ok"], er2["ok"]]) == [False, True], (er1, er2)
    loser_ext = er2 if er1["ok"] else er1
    assert loser_ext["code"] == "EXTRACTION_ALREADY_ATTEMPTED"
    assert int(count_file.read_text()) == 1, "Exactly one AGY child must launch across racing processes!"

    # (d) Synchronized two-process race between abandon and extract + failed launcher test
    prep2_dir = tmp_path / "race_abandon_extract"
    race_count = prep2_dir / "race_count.txt"
    race_fake_agy = _standard_fake_agy(prep2_dir / "fake_agy_race.py", prep2_dir / "race_rec.json", race_count)
    cfg_pr2 = _make_config(job, prep2_dir, agy_exe=race_fake_agy)
    p_run = job.prepare(cfg_pr2, days=7)["run_id"]

    # First verify a failed launcher (missing executable) does not corrupt/hold state.lock
    cfg_bad_exe = _make_config(job, prep2_dir / "bad_exe", agy_exe=prep2_dir / "nonexistent_agy")
    bad_run = job.prepare(cfg_bad_exe, days=7)["run_id"]
    with pytest.raises(job.WatchlistJobError) as exc_bad:
        job.extract(cfg_bad_exe, bad_run)
    assert exc_bad.value.code == "INVALID_AGY_EXECUTABLE"
    assert job.abandon(cfg_bad_exe, bad_run, reason="clean-after-bad-exe")["claim_released"] is True

    # Synchronized race: Process A calls abandon(p_run) while Process B calls extract(p_run)
    race_go = prep2_dir / "race_go"
    race_ab_worker = prep2_dir / "race_ab.py"
    race_ab_worker.write_text(
        textwrap.dedent(
            f"""
            import importlib.util, json, sys, time
            from pathlib import Path
            spec = importlib.util.spec_from_file_location("watchlist_job", {str(ROOT / 'update_pipeline/watchlist_job.py')!r})
            job = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(job)
            while not Path({str(race_go)!r}).exists():
                time.sleep(0.005)
            cfg = job.JobConfig(
                code_root=Path({str(ROOT)!r}),
                data_repo=Path({str(cfg_pr2.data_repo)!r}),
                state_dir=Path({str(cfg_pr2.state_dir)!r}),
                tmp_dir=Path({str(cfg_pr2.tmp_dir)!r}),
                lock_timeout_sec=2.0,
            )
            try:
                res = job.abandon(cfg, {p_run!r}, reason="synchronized-race")
                print(json.dumps({{"ok": True, "released": res["claim_released"]}}))
            except job.WatchlistJobError as e:
                print(json.dumps({{"ok": False, "code": e.code}}))
            """
        ),
        encoding="utf-8",
    )
    race_ex_worker = prep2_dir / "race_ex.py"
    race_ex_worker.write_text(
        textwrap.dedent(
            f"""
            import importlib.util, json, sys, time
            from pathlib import Path
            spec = importlib.util.spec_from_file_location("watchlist_job", {str(ROOT / 'update_pipeline/watchlist_job.py')!r})
            job = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(job)
            while not Path({str(race_go)!r}).exists():
                time.sleep(0.005)
            cfg = job.JobConfig(
                code_root=Path({str(ROOT)!r}),
                data_repo=Path({str(cfg_pr2.data_repo)!r}),
                state_dir=Path({str(cfg_pr2.state_dir)!r}),
                tmp_dir=Path({str(cfg_pr2.tmp_dir)!r}),
                agy_executable=Path({str(race_fake_agy)!r}),
                lock_timeout_sec=2.0,
            )
            try:
                res = job.extract(cfg, {p_run!r})
                print(json.dumps({{"ok": True, "status": res["status"]}}))
            except job.WatchlistJobError as e:
                print(json.dumps({{"ok": False, "code": e.code}}))
            """
        ),
        encoding="utf-8",
    )
    ra_p = subprocess.Popen([sys.executable, "-B", str(race_ab_worker)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    re_p = subprocess.Popen([sys.executable, "-B", str(race_ex_worker)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.15)
    race_go.write_text("GO", encoding="utf-8")
    ra_out, ra_err = ra_p.communicate(timeout=20)
    re_out, re_err = re_p.communicate(timeout=20)
    assert ra_p.returncode == 0 and re_p.returncode == 0, f"{ra_err} / {re_err}"
    ra_res, re_res = json.loads(ra_out), json.loads(re_out)
    # Exactly one winner: NEVER both claim release AND child launch!
    assert sorted([ra_res["ok"], re_res["ok"]]) == [False, True], (ra_res, re_res)
    launched = int(race_count.read_text()) if race_count.exists() else 0
    if ra_res["ok"]:
        assert launched == 0, "Child MUST NOT launch after abandon released claim!"
        assert re_res["code"] == "NO_MATCHING_ACTIVE_CLAIM"
        assert not (cfg_pr2.state_dir / "active_claim.json").exists()
    else:
        assert launched == 1
        assert (cfg_pr2.state_dir / "active_claim.json").exists()


def test_timeout_and_sigterm_cancellation_reap_long_lived_escaped_descendants(tmp_path):
    """Both timeout and SIGTERM cancellation terminate and reap real setsid+double-fork long-lived descendants."""
    job = _load_job_module()

    def _make_escaped_fake_agy(script_path: Path, identity_file: Path, *, direct_exits_early: bool) -> Path:
        return _write_fake_agy(
            script_path,
            f"""
            import json, os, sys, time
            from pathlib import Path
            pid1 = os.fork()
            if pid1 == 0:
                os.setsid()
                pid2 = os.fork()
                if pid2 == 0:
                    # Escaped long-lived grandchild outside original process group
                    stat_txt = Path(f"/proc/{{os.getpid()}}/stat").read_text(encoding="utf-8")
                    st = int(stat_txt[stat_txt.rfind(")") + 1:].strip().split()[19])
                    Path({str(identity_file)!r}).write_text(json.dumps({{
                        "pid": os.getpid(),
                        "pgid": os.getpgrp(),
                        "start_time": st,
                    }}), encoding="utf-8")
                    time.sleep(20.0)
                    os._exit(0)
                os._exit(0)
            os.waitpid(pid1, 0)
            if {direct_exits_early!r}:
                # Direct child exits immediately while escaped grandchild lives 20s!
                print(json.dumps({{"status": "SUCCESS", "structured_output": {{}}}}))
                os._exit(0)
            time.sleep(20.0)
            """,
        )

    # Subcase A: Timeout when direct child exits early leaving escaped setsid grandchild alive!
    dir_to = tmp_path / "escaped_timeout"
    id_file_to = dir_to / "escaped_id.json"
    fake_to = _make_escaped_fake_agy(dir_to / "fake_agy_escaped_to.py", id_file_to, direct_exits_early=True)
    cfg_to = _make_config(job, dir_to, agy_exe=fake_to, watchdog_timeout_sec=0.4, reap_timeout_sec=4.0)
    run_to = job.prepare(cfg_to, days=7)["run_id"]

    with pytest.raises(job.WatchlistJobError) as exc_to:
        job.extract(cfg_to, run_to)
    assert exc_to.value.code == "EXTRACTION_TIMED_OUT"
    assert id_file_to.exists()
    esc_to = json.loads(id_file_to.read_text(encoding="utf-8"))
    # Escaped grandchild MUST be genuinely ABSENT (neither alive nor zombie)!
    obs_to = job.inspect_recorded_process(esc_to["pid"], esc_to["start_time"], job.get_boot_id())
    assert obs_to == "ABSENT", f"Escaped timeout descendant not cleanly reaped: {obs_to}"
    ext_to = json.loads((cfg_to.state_dir / "runs" / run_to / "extraction_state.json").read_text(encoding="utf-8"))
    assert ext_to["status"] == "TIMED_OUT"
    assert ext_to["quiescent"] is True and ext_to["reap_exhausted"] is True
    assert any(r["pid"] == esc_to["pid"] for r in ext_to["reaped_children"])
    assert (cfg_to.state_dir / "active_claim.json").exists()
    # Now CoS abandon succeeds because supervisor proved quiescence and all PIDs are ABSENT
    ab_to = job.abandon(cfg_to, run_to, reason="cos-abandon-after-clean-timeout")
    assert ab_to["claim_released"] is True
    assert not (cfg_to.state_dir / "active_claim.json").exists()

    # Subcase B: SIGTERM cancellation of controller subprocess with live escaped setsid grandchild
    dir_ca = tmp_path / "escaped_cancel"
    id_file_ca = dir_ca / "escaped_id.json"
    fake_ca = _make_escaped_fake_agy(dir_ca / "fake_agy_escaped_ca.py", id_file_ca, direct_exits_early=False)
    cfg_ca = _make_config(job, dir_ca, agy_exe=fake_ca, watchdog_timeout_sec=15.0, reap_timeout_sec=4.0)
    run_ca = job.prepare(cfg_ca, days=7)["run_id"]

    ctrl_proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(ROOT / "update_pipeline/watchlist_job.py"),
            "--code-root", str(ROOT),
            "--data-repo", str(cfg_ca.data_repo),
            "--state-dir", str(cfg_ca.state_dir),
            "--tmp-dir", str(cfg_ca.tmp_dir),
            "--agy-executable", str(fake_ca),
            "--watchdog-timeout", "15",
            "--reap-timeout", "4",
            "extract",
            "--run-id", run_ca,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    t0 = time.monotonic()
    while not id_file_ca.exists() and time.monotonic() - t0 < 5.0:
        time.sleep(0.02)
    assert id_file_ca.exists(), "Escaped grandchild did not start"
    esc_ca = json.loads(id_file_ca.read_text(encoding="utf-8"))
    assert job.inspect_recorded_process(esc_ca["pid"], esc_ca["start_time"], job.get_boot_id()) == "ALIVE"

    # Send SIGTERM to controller -> forwarded to supervisor -> kills & reaps escaped grandchild
    ctrl_proc.send_signal(signal.SIGTERM)
    out_ca, err_ca = ctrl_proc.communicate(timeout=10)
    assert ctrl_proc.returncode != 0
    obs_ca = job.inspect_recorded_process(esc_ca["pid"], esc_ca["start_time"], job.get_boot_id())
    assert obs_ca == "ABSENT", f"Escaped cancelled descendant not cleanly reaped: {obs_ca}"

    ext_ca = json.loads((cfg_ca.state_dir / "runs" / run_ca / "extraction_state.json").read_text(encoding="utf-8"))
    assert ext_ca["status"] == "CANCELLED"
    assert ext_ca["quiescent"] is True and ext_ca["reap_exhausted"] is True
    assert any(r["pid"] == esc_ca["pid"] for r in ext_ca["reaped_children"])
    assert (cfg_ca.state_dir / "active_claim.json").exists()
    ab_ca = job.abandon(cfg_ca, run_ca, reason="cos-abandon-after-clean-cancel")
    assert ab_ca["claim_released"] is True


def test_supervisor_hard_death_and_launch_gap_hold_claim_with_owned_harness_cleanup(tmp_path):
    """
    Supervisor SIGKILL and pre-spawn launch gap hold the claim indefinitely.
    Dedicated isolated test-harness subreaper owns and reaps every synthetic descendant
    without ever making the crashed supervisor appear quiescent.
    """
    job = _load_job_module()

    # Subcase 1: Launch-intent gap (extraction_state.json stuck at LAUNCHING)
    dir_gap = tmp_path / "launch_gap"
    cfg_gap = _make_config(job, dir_gap)
    run_gap = job.prepare(cfg_gap, days=7)["run_id"]
    run_dir_gap = cfg_gap.state_dir / "runs" / run_gap
    job.atomic_write_json(
        run_dir_gap / "extraction_state.json",
        {
            "run_id": run_gap,
            "status": "LAUNCHING",
            "boot_id": job.get_boot_id(),
            "controller_pid": 99999999,
            "controller_start_time": 12345,
            "quiescent": False,
            "reap_exhausted": False,
        },
    )
    claim_before = (cfg_gap.state_dir / "active_claim.json").read_bytes()
    with pytest.raises(job.WatchlistJobError) as exc_gap:
        job.abandon(cfg_gap, run_gap, reason="attempt-on-gap")
    assert exc_gap.value.code == "EXTRACTION_ACTIVE_OR_LAUNCH_GAP"
    assert (cfg_gap.state_dir / "active_claim.json").read_bytes() == claim_before

    # Subcase 2: Hard supervisor death (SIGKILL) inside an isolated harness subreaper helper
    dir_hd = tmp_path / "hard_death"
    child_id_file = dir_hd / "child_id.json"
    fake_slow = _write_fake_agy(
        dir_hd / "fake_agy_slow.py",
        f"""
        import json, os, time
        from pathlib import Path
        st_txt = Path(f"/proc/{{os.getpid()}}/stat").read_text(encoding="utf-8")
        st = int(st_txt[st_txt.rfind(")") + 1:].strip().split()[19])
        Path({str(child_id_file)!r}).write_text(json.dumps({{"pid": os.getpid(), "start_time": st}}), encoding="utf-8")
        time.sleep(15.0)
        """,
    )
    cfg_hd = _make_config(job, dir_hd, agy_exe=fake_slow, watchdog_timeout_sec=15.0)
    run_hd = job.prepare(cfg_hd, days=7)["run_id"]

    # Isolated harness process enables PR_SET_CHILD_SUBREAPER purely for test cleanup ownership
    harness_script = dir_hd / "harness_hard_death.py"
    harness_script.write_text(
        textwrap.dedent(
            f"""
            import importlib.util, json, os, signal, subprocess, sys, time
            from pathlib import Path
            spec = importlib.util.spec_from_file_location("watchlist_job", {str(ROOT / 'update_pipeline/watchlist_job.py')!r})
            job = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(job)

            assert job.enable_child_subreaper(), "harness subreaper required"
            state_dir = Path({str(cfg_hd.state_dir)!r})
            run_id = {run_hd!r}
            ext_state_path = state_dir / "runs" / run_id / "extraction_state.json"
            child_id_file = Path({str(child_id_file)!r})

            ctrl = subprocess.Popen(
                [
                    sys.executable, "-B", {str(ROOT / 'update_pipeline/watchlist_job.py')!r},
                    "--code-root", {str(ROOT)!r},
                    "--data-repo", {str(cfg_hd.data_repo)!r},
                    "--state-dir", str(state_dir),
                    "--tmp-dir", {str(cfg_hd.tmp_dir)!r},
                    "--agy-executable", {str(fake_slow)!r},
                    "--watchdog-timeout", "15",
                    "extract", "--run-id", run_id,
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            reaped_by_harness = []
            child_info = None
            try:
                t0 = time.monotonic()
                while not child_id_file.exists() and time.monotonic() - t0 < 5.0:
                    time.sleep(0.02)
                assert child_id_file.exists()
                child_info = json.loads(child_id_file.read_text(encoding="utf-8"))
                ext_state = json.loads(ext_state_path.read_text(encoding="utf-8"))
                sup_pid = ext_state["supervisor_pid"]
                sup_st = ext_state["supervisor_start_time"]
                # Hard-kill ONLY our own production supervisor!
                assert job.safe_signal_pid(sup_pid, sup_st, signal.SIGKILL)
                ctrl.wait(timeout=10)

                # Production abandon MUST refuse while child is alive
                cfg = job.JobConfig(code_root=Path({str(ROOT)!r}), data_repo=Path({str(cfg_hd.data_repo)!r}), state_dir=state_dir, tmp_dir=Path({str(cfg_hd.tmp_dir)!r}))
                refused_before = None
                try:
                    job.abandon(cfg, run_id, reason="after-hard-death-alive")
                except job.WatchlistJobError as e:
                    refused_before = e.code

                # Harness kills and reaps the adopted surviving synthetic child
                job.safe_signal_pid(child_info["pid"], child_info["start_time"], signal.SIGKILL)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    try:
                        wpid, wstatus = os.waitpid(-1, os.WNOHANG)
                        if wpid > 0:
                            reaped_by_harness.append({{"pid": wpid, "wait_status": wstatus}})
                            continue
                        time.sleep(0.02)
                    except ChildProcessError:
                        break

                # Even AFTER harness cleanup, production abandon MUST STILL REFUSE (crashed supervisor never proved quiescence!)
                refused_after = None
                try:
                    job.abandon(cfg, run_id, reason="after-harness-cleanup")
                except job.WatchlistJobError as e:
                    refused_after = e.code

                print(json.dumps({{
                    "child_pid": child_info["pid"],
                    "child_start_time": child_info["start_time"],
                    "refused_before": refused_before,
                    "refused_after": refused_after,
                    "reaped_by_harness": reaped_by_harness,
                    "claim_present": (state_dir / "active_claim.json").exists(),
                }}))
            finally:
                if child_info is not None:
                    job.safe_signal_pid(child_info["pid"], child_info["start_time"], signal.SIGKILL)
                if ctrl.poll() is None:
                    ctrl.kill()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    try:
                        wpid, _ = os.waitpid(-1, os.WNOHANG)
                        if wpid == 0:
                            time.sleep(0.02)
                    except ChildProcessError:
                        break
            """
        ),
        encoding="utf-8",
    )
    h_res = subprocess.run(
        [sys.executable, "-B", str(harness_script)],
        capture_output=True, text=True, timeout=25, check=True,
    )
    h_data = json.loads(h_res.stdout)
    assert h_data["refused_before"] == "EXTRACTION_ACTIVE_OR_LAUNCH_GAP"
    assert h_data["refused_after"] == "EXTRACTION_ACTIVE_OR_LAUNCH_GAP"
    assert h_data["claim_present"] is True
    assert any(r["pid"] == h_data["child_pid"] for r in h_data["reaped_by_harness"])
    # Verify zero surviving child or zombie remains
    assert job.inspect_recorded_process(h_data["child_pid"], h_data["child_start_time"], job.get_boot_id()) == "ABSENT"


def test_abandon_production_guards_unreadable_live_mismatch_and_known_quiescent(tmp_path, monkeypatch):
    """
    Exercise production abandon() directly on:
    - real live child with narrow PermissionError ONLY on /proc/<child_pid>/stat (must REFUSE!)
    - real live readable child (must REFUSE!)
    - simulated PID/start-time metadata mismatch (explicitly metadata-injected; must REFUSE!)
    - boot_id mismatch (must REFUSE!)
    - missing children registry / reap_exhausted=False (must REFUSE!)
    - wrong run_id (must REFUSE!)
    - known-quiescent valid abandonment (must persist abandonment.json BEFORE releasing claim, preserve coverage/backups!)
    """
    job = _load_job_module()
    fake_agy = _standard_fake_agy(tmp_path / "fake_agy.py", tmp_path / "rec.json", tmp_path / "cnt.txt")
    cfg = _make_config(job, tmp_path, agy_exe=fake_agy)
    # Seed a coverage.json to verify byte preservation on every refusal AND on valid abandonment
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    cov_path = cfg.state_dir / "coverage.json"
    now = datetime.datetime(2026, 11, 30, 12, 0, 0, tzinfo=datetime.timezone.utc)
    cov_path.write_text(json.dumps({"last_covered_until": (now - datetime.timedelta(days=5)).isoformat()}), encoding="utf-8")
    cov_bytes_orig = cov_path.read_bytes()

    prep = job.prepare(cfg, days=None)
    run_id = prep["run_id"]
    job.extract(cfg, run_id)

    run_dir = cfg.state_dir / "runs" / run_id
    ext_path = run_dir / "extraction_state.json"
    claim_path = cfg.state_dir / "active_claim.json"
    orig_ext = json.loads(ext_path.read_text(encoding="utf-8"))
    orig_claim_bytes = claim_path.read_bytes()
    orig_backup_bytes = (run_dir / "backups/watchlist.yaml").read_bytes()

    # Spawn a real bounded child process (10s max, always killed and reaped in finally)
    live_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    try:
        live_stat = job.read_proc_stat(live_child.pid)
        assert live_stat.status == "ALIVE" and live_stat.start_time is not None

        # Point extraction_state.json at the REAL live child (even with quiescent=True!)
        ext_live = dict(orig_ext)
        ext_live["children"] = [{"pid": live_child.pid, "pgid": live_child.pid, "start_time": live_stat.start_time}]
        ext_live["reaped_children"] = [{"pid": live_child.pid, "wait_status": 0}]
        job.atomic_write_json(ext_path, ext_live)

        # 1. Real live child (readable) -> MUST REFUSE
        with pytest.raises(job.WatchlistJobError) as exc_alive:
            job.abandon(cfg, run_id, reason="live-child-check")
        assert exc_alive.value.code == "CHILD_ALIVE"
        assert claim_path.read_bytes() == orig_claim_bytes
        assert cov_path.read_bytes() == cov_bytes_orig

        # 2. Narrow PermissionError injection ONLY on /proc/<live_child.pid>/stat -> MUST REFUSE (CHILD_UNREADABLE)!
        orig_read_text = Path.read_text
        target_stat_path = Path(f"/proc/{live_child.pid}/stat")

        def inject_eperm(self: Path, *args, **kwargs):
            if self == target_stat_path:
                raise PermissionError("injected EACCES on live child stat")
            return orig_read_text(self, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "read_text", inject_eperm)
            with pytest.raises(job.WatchlistJobError) as exc_unreadable:
                job.abandon(cfg, run_id, reason="unreadable-live-child-check")
        assert exc_unreadable.value.code == "CHILD_UNREADABLE"
        assert claim_path.read_bytes() == orig_claim_bytes
        assert cov_path.read_bytes() == cov_bytes_orig

        # 3. Simulated PID/start-time mismatch (metadata-injected wrong start_time against real live PID) -> MUST REFUSE
        ext_mismatch = dict(ext_live)
        ext_mismatch["children"] = [{"pid": live_child.pid, "pgid": live_child.pid, "start_time": live_stat.start_time + 99999}]
        job.atomic_write_json(ext_path, ext_mismatch)
        with pytest.raises(job.WatchlistJobError) as exc_mm:
            job.abandon(cfg, run_id, reason="pid-mismatch-check")
        assert exc_mm.value.code == "CHILD_PID_MISMATCH"
        assert claim_path.read_bytes() == orig_claim_bytes
    finally:
        live_child.kill()
        live_child.wait(timeout=5)

    # 3b. Real unreaped zombie child ('Z' state in /proc/<pid>/stat) -> MUST REFUSE (CHILD_ZOMBIE)
    zombie_child = subprocess.Popen([sys.executable, "-c", "import os; os._exit(0)"])
    try:
        t0 = time.monotonic()
        z_stat = job.read_proc_stat(zombie_child.pid)
        while z_stat.status != "ZOMBIE" and time.monotonic() - t0 < 3.0:
            time.sleep(0.01)
            z_stat = job.read_proc_stat(zombie_child.pid)
        assert z_stat.status == "ZOMBIE" and z_stat.start_time is not None
        ext_zombie = dict(orig_ext)
        ext_zombie["children"] = [{"pid": zombie_child.pid, "pgid": zombie_child.pid, "start_time": z_stat.start_time}]
        ext_zombie["reaped_children"] = [{"pid": zombie_child.pid, "wait_status": 0}]
        job.atomic_write_json(ext_path, ext_zombie)
        with pytest.raises(job.WatchlistJobError) as exc_z:
            job.abandon(cfg, run_id, reason="zombie-child-check")
        assert exc_z.value.code == "CHILD_ZOMBIE"
        assert claim_path.read_bytes() == orig_claim_bytes
    finally:
        zombie_child.wait(timeout=5)

    # 4. Boot-ID mismatch -> MUST REFUSE
    ext_boot = dict(orig_ext, boot_id="00000000-0000-0000-0000-wrongbootid0")
    job.atomic_write_json(ext_path, ext_boot)
    with pytest.raises(job.WatchlistJobError) as exc_boot:
        job.abandon(cfg, run_id, reason="boot-mismatch-check")
    assert exc_boot.value.code == "BOOT_ID_MISMATCH"
    assert claim_path.read_bytes() == orig_claim_bytes

    # 5. Missing children registry -> MUST REFUSE
    ext_no_kids = dict(orig_ext, children=[])
    job.atomic_write_json(ext_path, ext_no_kids)
    with pytest.raises(job.WatchlistJobError) as exc_nk:
        job.abandon(cfg, run_id, reason="missing-children-check")
    assert exc_nk.value.code == "MISSING_CHILD_IDENTITIES"
    assert claim_path.read_bytes() == orig_claim_bytes

    # 6. reap_exhausted=False -> MUST REFUSE
    ext_unreaped = dict(orig_ext, reap_exhausted=False)
    job.atomic_write_json(ext_path, ext_unreaped)
    with pytest.raises(job.WatchlistJobError) as exc_ur:
        job.abandon(cfg, run_id, reason="reap-not-exhausted-check")
    assert exc_ur.value.code == "REAP_NOT_EXHAUSTED"
    assert claim_path.read_bytes() == orig_claim_bytes

    # Restore original valid quiescent extraction_state.json
    job.atomic_write_json(ext_path, orig_ext)

    # 7. Wrong run_id -> MUST REFUSE
    with pytest.raises(job.WatchlistJobError) as exc_wr:
        job.abandon(cfg, "different-run-id", reason="wrong-run-check")
    assert exc_wr.value.code == "CLAIM_RUN_ID_MISMATCH"
    assert claim_path.read_bytes() == orig_claim_bytes

    # 8. Valid known-quiescent abandonment -> persists abandonment.json and atomically releases claim
    ab = job.abandon(cfg, run_id, reason="cos-approved-quiescent-abandon")
    assert ab["status"] == "ABANDONED"
    assert ab["claim_released"] is True
    assert not claim_path.exists()
    assert (run_dir / "abandonment.json").exists()
    disp = json.loads((run_dir / "abandonment.json").read_text(encoding="utf-8"))
    assert disp["run_id"] == run_id and disp["verified_quiescent"] is True
    # Coverage and backups preserved byte-for-byte
    assert cov_path.read_bytes() == cov_bytes_orig
    assert (run_dir / "backups/watchlist.yaml").read_bytes() == orig_backup_bytes

    # Re-entry abandon refuses cleanly
    with pytest.raises(job.WatchlistJobError) as exc_re:
        job.abandon(cfg, run_id, reason="reentry")
    assert exc_re.value.code == "NO_ACTIVE_CLAIM"


def test_cli_publish_refusal_redacted_extract_error_and_abandon_receipt(tmp_path):
    """Public CLI refuses publish cleanly with exit 2, redacts synthetic secrets on extract errors, and returns compact JSON receipts on abandon."""
    job = _load_job_module()
    secret = "CLI_SYNTHETIC_SECRET_ABC_777"
    fake_fail = _write_fake_agy(
        tmp_path / "fake_agy_cli_secret.py",
        f"import sys; sys.stderr.write('401 Unauthorized bearer={secret}\\n'); sys.exit(1)",
    )
    cfg = _make_config(job, tmp_path, agy_exe=fake_fail)
    run_id = job.prepare(cfg, days=7)["run_id"]

    pub = subprocess.run(
        [
            sys.executable, "-B", str(ROOT / "update_pipeline/watchlist_job.py"),
            "--code-root", str(ROOT),
            "--data-repo", str(cfg.data_repo),
            "--state-dir", str(cfg.state_dir),
            "--tmp-dir", str(cfg.tmp_dir),
            "publish", "--run-id", run_id,
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert pub.returncode == 2
    pub_json = json.loads(pub.stdout)
    assert pub_json["error_code"] == "FINALIZE_NOT_COMPLETED"
    assert (cfg.state_dir / "active_claim.json").exists()

    # CLI extract failure must NOT leak synthetic secret to stdout or stderr; restricted 0600 raw file preserves it
    ext_cli = subprocess.run(
        [
            sys.executable, "-B", str(ROOT / "update_pipeline/watchlist_job.py"),
            "--code-root", str(ROOT),
            "--data-repo", str(cfg.data_repo),
            "--state-dir", str(cfg.state_dir),
            "--tmp-dir", str(cfg.tmp_dir),
            "--agy-executable", str(fake_fail),
            "extract", "--run-id", run_id,
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert ext_cli.returncode == 2
    assert secret not in ext_cli.stdout
    assert secret not in ext_cli.stderr
    ext_json = json.loads(ext_cli.stdout)
    assert ext_json["error_code"] == "AGY_AUTH_FAILURE"
    raw_err = cfg.state_dir / "runs" / run_id / "evidence" / "agy_stderr.raw"
    assert secret in raw_err.read_text(encoding="utf-8")
    assert stat.S_IMODE(raw_err.stat().st_mode) == 0o600

    ab = subprocess.run(
        [
            sys.executable, "-B", str(ROOT / "update_pipeline/watchlist_job.py"),
            "--code-root", str(ROOT),
            "--data-repo", str(cfg.data_repo),
            "--state-dir", str(cfg.state_dir),
            "--tmp-dir", str(cfg.tmp_dir),
            "abandon", "--run-id", run_id, "--reason", "cli-smoke-abandon",
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert ab.returncode == 0, ab.stdout + ab.stderr
    ab_json = json.loads(ab.stdout)
    assert ab_json["status"] == "ABANDONED"
    assert ab_json["claim_released"] is True
    assert not (cfg.state_dir / "active_claim.json").exists()


def test_reap_deadline_expiry_never_becomes_quiescent_true(tmp_path):
    """If supervisor reap deadline expires while an escaped child is still alive, quiescent MUST be False and abandon MUST refuse."""
    job = _load_job_module()
    child_id_file = tmp_path / "deadline_child.json"
    fake_agy = _write_fake_agy(
        tmp_path / "fake_agy_reap_deadline.py",
        f"""
        import json, os, signal, time
        from pathlib import Path
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        st_txt = Path(f"/proc/{{os.getpid()}}/stat").read_text(encoding="utf-8")
        st = int(st_txt[st_txt.rfind(")") + 1:].strip().split()[19])
        Path({str(child_id_file)!r}).write_text(json.dumps({{"pid": os.getpid(), "start_time": st}}), encoding="utf-8")
        time.sleep(10.0)
        """,
    )
    cfg = _make_config(job, tmp_path, agy_exe=fake_agy, watchdog_timeout_sec=0.2, reap_timeout_sec=0.0)
    run_id = job.prepare(cfg, days=7)["run_id"]

    # Run inside an isolated harness subreaper so surviving synthetic child is cleanly reaped after verifying refusal!
    harness = tmp_path / "harness_reap_deadline.py"
    harness.write_text(
        textwrap.dedent(
            f"""
            import importlib.util, json, os, signal, subprocess, sys, time
            from pathlib import Path
            spec = importlib.util.spec_from_file_location("watchlist_job", {str(ROOT / 'update_pipeline/watchlist_job.py')!r})
            job = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(job)
            assert job.enable_child_subreaper()

            state_dir = Path({str(cfg.state_dir)!r})
            run_id = {run_id!r}
            cfg = job.JobConfig(
                code_root=Path({str(ROOT)!r}),
                data_repo=Path({str(cfg.data_repo)!r}),
                state_dir=state_dir,
                tmp_dir=Path({str(cfg.tmp_dir)!r}),
                agy_executable=Path({str(fake_agy)!r}),
                watchdog_timeout_sec=0.2,
                reap_timeout_sec=0.0,
            )
            err_code = None
            ab_code = None
            try:
                try:
                    job.extract(cfg, run_id)
                except job.WatchlistJobError as e:
                    err_code = e.code
                ext_state = json.loads((state_dir / "runs" / run_id / "extraction_state.json").read_text(encoding="utf-8"))
                try:
                    job.abandon(cfg, run_id, reason="must-refuse-uncertain")
                except job.WatchlistJobError as e:
                    ab_code = e.code
                print(json.dumps({{
                    "extract_error": err_code,
                    "ext_status": ext_state["status"],
                    "quiescent": ext_state["quiescent"],
                    "reap_exhausted": ext_state["reap_exhausted"],
                    "abandon_error": ab_code,
                    "claim_present": (state_dir / "active_claim.json").exists(),
                }}))
            finally:
                if Path({str(child_id_file)!r}).exists():
                    info = json.loads(Path({str(child_id_file)!r}).read_text(encoding="utf-8"))
                    job.safe_signal_pid(info["pid"], info["start_time"], signal.SIGKILL)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    try:
                        wpid, _ = os.waitpid(-1, os.WNOHANG)
                        if wpid == 0:
                            time.sleep(0.02)
                    except ChildProcessError:
                        break
            """
        ),
        encoding="utf-8",
    )
    res = subprocess.run([sys.executable, "-B", str(harness)], capture_output=True, text=True, timeout=15, check=True)
    data = json.loads(res.stdout)
    assert data["extract_error"] == "EXTRACTION_UNCERTAIN"
    assert data["ext_status"] == "UNCERTAIN"
    assert data["quiescent"] is False
    assert data["reap_exhausted"] is False
    assert data["abandon_error"] == "REAP_NOT_EXHAUSTED"
    assert data["claim_present"] is True
    # Confirm zero survivors remain after harness cleanup
    info = json.loads(child_id_file.read_text(encoding="utf-8"))
    assert job.inspect_recorded_process(info["pid"], info["start_time"], job.get_boot_id()) == "ABSENT"


def test_real_default_http_discovery_enforces_feed_history_and_empty_completeness(tmp_path, monkeypatch):
    """
    Real default S1 HTTP discovery (mocking ONLY requests.get transport):
    - Short matching feed (only 1-day-old entry for 7-day window) MUST refuse (MISSING_FEED_HISTORY).
    - Empty feed (<feed></feed>) with unknown coverage MUST refuse (MISSING_FEED_HISTORY).
    - Feed with >=7-day-old unrelated entry and zero matching videos MUST produce NO_CHANGE with saved metadata.
    - Feed with >=7-day-old unrelated entry and 1 matching entry MUST produce PREPARED with saved metadata.
    """
    job = _load_job_module()
    fetch_mod = job._load_s1_module(ROOT, "update_pipeline/scripts/fetch_transcripts.py", "fetch_transcripts")
    now = datetime.datetime.now(datetime.timezone.utc)

    def _make_feed(entries: List[Tuple[str, str, str]]) -> bytes:
        items = "".join(
            f'<entry><title>{title}</title>'
            f'<link href="https://www.youtube.com/watch?v={vid}"/>'
            f'<published>{pub}</published></entry>'
            for title, vid, pub in entries
        )
        return f'<feed xmlns="http://www.w3.org/2005/Atom">{items}</feed>'.encode("utf-8")

    class _Resp:
        def __init__(self, body: bytes):
            self.status_code = 200
            self.content = body

        def raise_for_status(self):
            pass

    def _cfg_default_discover(sub: Path):
        repo = sub / "repo"
        _init_fixture_repo(repo)
        return job.JobConfig(
            code_root=ROOT,
            data_repo=repo,
            state_dir=sub / "state",
            tmp_dir=sub / "scratch",
            base_ref="master",
            check_pending_pr=lambda _r: None,
            discover_videos=None,  # REAL default S1 discovery path!
            fetch_caption=lambda _v: ("AAPL broke out on strong demand.", "fixture"),
            now_fn=lambda: now,
        )

    # 1. Short feed: sole matching entry is 1 day old, requesting 7 days -> MUST REFUSE!
    short_body = _make_feed([("Stock Market Today", "abcdefghijk", (now - datetime.timedelta(days=1)).isoformat())])
    monkeypatch.setattr(fetch_mod.requests, "get", lambda *a, **k: _Resp(short_body))
    cfg_short = _cfg_default_discover(tmp_path / "short_feed")
    with pytest.raises(job.WatchlistJobError) as exc_short:
        job.prepare(cfg_short, days=7)
    assert exc_short.value.code == "MISSING_FEED_HISTORY"
    assert not (cfg_short.state_dir / "active_claim.json").exists()

    # 2. Completely empty feed (0 entries) -> unknown coverage -> MUST REFUSE!
    empty_body = _make_feed([])
    monkeypatch.setattr(fetch_mod.requests, "get", lambda *a, **k: _Resp(empty_body))
    cfg_empty = _cfg_default_discover(tmp_path / "empty_feed")
    with pytest.raises(job.WatchlistJobError) as exc_empty:
        job.prepare(cfg_empty, days=7)
    assert exc_empty.value.code == "MISSING_FEED_HISTORY"
    assert not (cfg_empty.state_dir / "active_claim.json").exists()

    # 3. Complete feed reaching 10 days back with only unrelated entries -> NO_CHANGE + saved metadata
    unrelated_body = _make_feed([
        ("Unrelated Investing Tip", "unrel111111", (now - datetime.timedelta(days=2)).isoformat()),
        ("Unrelated Older Video", "unrel222222", (now - datetime.timedelta(days=10)).isoformat()),
    ])
    monkeypatch.setattr(fetch_mod.requests, "get", lambda *a, **k: _Resp(unrelated_body))
    cfg_nc = _cfg_default_discover(tmp_path / "complete_empty")
    prep_nc = job.prepare(cfg_nc, days=7)
    assert prep_nc["status"] == "NO_CHANGE"
    assert prep_nc["video_count"] == 0
    run_nc = json.loads((cfg_nc.state_dir / "runs" / prep_nc["run_id"] / "run.json").read_text(encoding="utf-8"))
    assert run_nc["discovery_metadata"]["feed_entry_count"] == 2
    assert run_nc["discovery_metadata"]["history_covers_window"] is True

    # 4. Complete feed reaching 10 days back with 1 matching Stock Market Today entry -> PREPARED
    full_body = _make_feed([
        ("Stock Market Today", "abcdefghijk", (now - datetime.timedelta(days=1)).isoformat()),
        ("Unrelated Older Video", "unrel222222", (now - datetime.timedelta(days=10)).isoformat()),
    ])
    monkeypatch.setattr(fetch_mod.requests, "get", lambda *a, **k: _Resp(full_body))
    cfg_ok = _cfg_default_discover(tmp_path / "complete_match")
    prep_ok = job.prepare(cfg_ok, days=7)
    assert prep_ok["status"] == "PREPARED"
    assert prep_ok["video_count"] == 1
    run_ok = json.loads((cfg_ok.state_dir / "runs" / prep_ok["run_id"] / "run.json").read_text(encoding="utf-8"))
    assert run_ok["discovery_metadata"]["feed_entry_count"] == 2
    assert run_ok["discovery_metadata"]["history_covers_window"] is True

    # 5. Bare list discovery (without feed history metadata) MUST be refused
    cfg_bare = _cfg_default_discover(tmp_path / "bare_list")
    cfg_bare.discover_videos = lambda _d: [_sample_video(now)]
    with pytest.raises(job.WatchlistJobError) as exc_bare:
        job.prepare(cfg_bare, days=7)
    assert exc_bare.value.code == "MISSING_FEED_HISTORY"


def test_success_receipt_redacts_untrusted_model_effort_conv_id_and_pr_url(tmp_path):
    """Untrusted strings in SUCCESS envelope telemetry or PR URLs must NEVER leak into compact receipts."""
    job = _load_job_module()
    secret = "SYNTHETIC_SECRET_METADATA_246810"

    # 1. Valid SUCCESS envelope with synthetic secrets in model, effort, conversation_id, and top-level extra field
    fake_secret_meta = _write_fake_agy(
        tmp_path / "fake_agy_secret_meta.py",
        f"""
        import json, re, sys
        from pathlib import Path
        prompt = sys.argv[sys.argv.index("--print") + 1]
        run_id = re.search(r"\\*\\*Run ID:\\*\\* `([^`]+)`", prompt).group(1)
        manifest = json.loads(Path(re.search(r"\\*\\*Manifest Path:\\*\\* `([^`]+)`", prompt).group(1)).read_text())
        vid = manifest["videos"][0]["video_id"]
        print(json.dumps({{
            "status": "SUCCESS",
            "model": {secret!r},
            "effort": {secret!r},
            "conversation_id": {secret!r},
            "debug_secret": {secret!r},
            "usage": {{"input_tokens": 50, "output_tokens": 20, "leak": {secret!r}}},
            "structured_output": {{
                "run_id": run_id,
                "videos_reviewed": [vid],
                "tickers": [{{
                    "symbol": "AAPL",
                    "tags": ["Big_Tech"],
                    "thesis": "demand",
                    "evidence": [{{"video_id": vid, "quote": "AAPL broke out"}}],
                }}],
            }},
        }}))
        """,
    )
    cfg1 = _make_config(job, tmp_path / "m1", agy_exe=fake_secret_meta)
    r1 = job.prepare(cfg1, days=7)["run_id"]
    ext1 = job.extract(cfg1, r1)
    assert ext1["status"] == "COMPLETED"
    assert secret not in json.dumps(ext1)
    receipt_txt = (cfg1.state_dir / "runs" / r1 / "extraction_receipt.json").read_text(encoding="utf-8")
    assert secret not in receipt_txt
    assert ext1["observed_model"] is None
    assert ext1["observed_model_status"] == "UNRECOGNIZED_OR_MISMATCH"
    assert ext1["observed_effort"] is None
    assert ext1["observed_effort_status"] == "UNRECOGNIZED"
    assert ext1["conversation_id"] is None
    assert ext1["usage"] == {"input_tokens": 50, "output_tokens": 20}
    # Raw private evidence still retains original envelope
    assert secret in (cfg1.state_dir / "runs" / r1 / "evidence/agy_stdout.raw").read_text(encoding="utf-8")

    # 2. Valid SUCCESS envelope with known-safe model/effort and UUID conversation_id
    valid_uuid = "af3879ef-889b-4b30-8c09-f749449a69be"
    fake_valid_meta = _write_fake_agy(
        tmp_path / "fake_agy_valid_meta.py",
        f"""
        import json, re, sys
        from pathlib import Path
        prompt = sys.argv[sys.argv.index("--print") + 1]
        run_id = re.search(r"\\*\\*Run ID:\\*\\* `([^`]+)`", prompt).group(1)
        manifest = json.loads(Path(re.search(r"\\*\\*Manifest Path:\\*\\* `([^`]+)`", prompt).group(1)).read_text())
        vid = manifest["videos"][0]["video_id"]
        print(json.dumps({{
            "status": "SUCCESS",
            "model": "gemini-4-hydrogen-medium",
            "effort": "medium",
            "conversation_id": {valid_uuid!r},
            "structured_output": {{
                "run_id": run_id,
                "videos_reviewed": [vid],
                "tickers": [{{
                    "symbol": "AAPL",
                    "tags": ["Big_Tech"],
                    "thesis": "demand",
                    "evidence": [{{"video_id": vid, "quote": "AAPL broke out"}}],
                }}],
            }},
        }}))
        """,
    )
    cfg2 = _make_config(job, tmp_path / "m2", agy_exe=fake_valid_meta)
    r2 = job.prepare(cfg2, days=7)["run_id"]
    ext2 = job.extract(cfg2, r2)
    assert ext2["observed_model"] == "gemini-4-hydrogen-medium"
    assert ext2["observed_model_status"] == "MATCHED"
    assert ext2["observed_effort"] == "medium"
    assert ext2["observed_effort_status"] == "MATCHED"
    assert ext2["conversation_id"] == valid_uuid

    # 3. Malicious/query-bearing PR URL must not leak into receipt
    cfg3 = _make_config(
        job,
        tmp_path / "m3",
        pending_pr={"number": 9, "url": f"https://github.com/org/repo/pull/9?token={secret}#frag", "head_ref": "automated/watchlist-refresh-x"},
    )
    with pytest.raises(job.WatchlistJobError) as exc_pr:
        job.prepare(cfg3, days=7)
    assert exc_pr.value.code == "PENDING_REFRESH_PR"
    assert secret not in json.dumps(exc_pr.value.details)
    assert exc_pr.value.details["pending_pr_url"] is None


def test_finalize_reentry_revalidates_extraction_receipt_prompt_formatted_yaml_and_backups(tmp_path):
    """Finalize re-entry must verify extraction.json, receipt bindings, prompt, formatted YAML, and backups without rewriting."""
    job = _load_job_module()
    fake_agy = _standard_fake_agy(tmp_path / "fake_agy.py", tmp_path / "rec.json", tmp_path / "cnt.txt")
    cfg = _make_config(job, tmp_path, agy_exe=fake_agy)
    run_id = job.prepare(cfg, days=7)["run_id"]
    job.extract(cfg, run_id)
    fin1 = job.finalize(cfg, run_id)
    assert fin1["status"] == "FINALIZED"

    run_dir = cfg.state_dir / "runs" / run_id
    wt = Path(json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["worktree_path"])
    wt_bytes_before = (
        (wt / "FlipCharts/watchlist.yaml").read_bytes(),
        (wt / "grep_alpha/watchlists/IDB_top_50.yaml").read_bytes(),
    )

    ext_json_path = run_dir / "extraction.json"
    receipt_path = run_dir / "extraction_receipt.json"
    formatted_path = run_dir / "extracted_tickers.yaml"
    prompt_path = run_dir / "evidence/rendered_prompt.md"
    backup_path = run_dir / "backups/watchlist.yaml"

    orig_files = {
        p: p.read_bytes()
        for p in (ext_json_path, receipt_path, formatted_path, prompt_path, backup_path)
    }

    def _restore_all():
        for p, data in orig_files.items():
            p.write_bytes(data)

    # 1. Corrupt extraction.json -> MUST refuse re-entry
    ext_json_path.write_text('{"corrupt": true}\n', encoding="utf-8")
    with pytest.raises(job.WatchlistJobError) as exc1:
        job.finalize(cfg, run_id)
    assert exc1.value.code == "EXTRACTION_HASH_MISMATCH"
    _restore_all()

    # 2. Tamper extraction_receipt.json formatted_yaml_sha256 -> MUST refuse re-entry
    rec_obj = json.loads(orig_files[receipt_path].decode("utf-8"))
    rec_obj["formatted_yaml_sha256"] = "0" * 64
    receipt_path.write_text(json.dumps(rec_obj), encoding="utf-8")
    with pytest.raises(job.WatchlistJobError) as exc2:
        job.finalize(cfg, run_id)
    assert exc2.value.code in ("EXTRACTION_RECEIPT_BINDING_MISMATCH", "FORMATTED_YAML_HASH_MISMATCH")
    _restore_all()

    # 3. Corrupt extracted_tickers.yaml -> MUST refuse re-entry
    formatted_path.write_text("tickers: []\n", encoding="utf-8")
    with pytest.raises(job.WatchlistJobError) as exc3:
        job.finalize(cfg, run_id)
    assert exc3.value.code == "FORMATTED_YAML_HASH_MISMATCH"
    _restore_all()

    # 4. Corrupt rendered_prompt.md -> MUST refuse re-entry
    prompt_path.write_text("tampered prompt\n", encoding="utf-8")
    with pytest.raises(job.WatchlistJobError) as exc4:
        job.finalize(cfg, run_id)
    assert exc4.value.code == "PROMPT_HASH_MISMATCH"
    _restore_all()

    # 5. Corrupt backup -> MUST refuse re-entry
    backup_path.write_text("[]\n", encoding="utf-8")
    with pytest.raises(job.WatchlistJobError) as exc5:
        job.finalize(cfg, run_id)
    assert exc5.value.code == "BACKUP_HASH_MISMATCH"
    _restore_all()

    # Worktree bytes untouched across all refusals, and clean re-entry still succeeds
    assert (
        (wt / "FlipCharts/watchlist.yaml").read_bytes(),
        (wt / "grep_alpha/watchlists/IDB_top_50.yaml").read_bytes(),
    ) == wt_bytes_before
    fin2 = job.finalize(cfg, run_id)
    assert fin2["status"] == "FINALIZED" and fin2["reused_result"] is True


def test_exit0_success_with_denied_actions_rejected_and_executable_symlink_identity(tmp_path):
    """
    - Exit-0 SUCCESS envelope with valid payload AND denied_actions read_file MUST be rejected; claim retained; no retry/merge.
    - Malformed denied_actions MUST be rejected.
    - Valid symlink launcher preserves symlink in argv[0] and records resolved path + SHA-256 identity.
    """
    job = _load_job_module()

    # 1. Exit 0 SUCCESS with valid structured_output AND denied_actions read_file
    d1 = tmp_path / "soft_denial"
    cnt1 = d1 / "cnt.txt"
    fake_denied = _write_fake_agy(
        d1 / "fake_agy_denied.py",
        f"""
        import json, re, sys
        from pathlib import Path
        c = Path({str(cnt1)!r})
        c.write_text(str((int(c.read_text()) if c.exists() else 0) + 1))
        prompt = sys.argv[sys.argv.index("--print") + 1]
        run_id = re.search(r"\\*\\*Run ID:\\*\\* `([^`]+)`", prompt).group(1)
        manifest = json.loads(Path(re.search(r"\\*\\*Manifest Path:\\*\\* `([^`]+)`", prompt).group(1)).read_text())
        vid = manifest["videos"][0]["video_id"]
        print(json.dumps({{
            "status": "SUCCESS",
            "denied_actions": [{{"action": "read_file", "display_name": "ReadFile"}}],
            "structured_output": {{
                "run_id": run_id,
                "videos_reviewed": [vid],
                "tickers": [{{
                    "symbol": "AAPL",
                    "tags": ["Big_Tech"],
                    "thesis": "demand",
                    "evidence": [{{"video_id": vid, "quote": "AAPL broke out"}}],
                }}],
            }},
        }}))
        """,
    )
    cfg1 = _make_config(job, d1, agy_exe=fake_denied)
    r1 = job.prepare(cfg1, days=7)["run_id"]
    with pytest.raises(job.WatchlistJobError) as exc_sd:
        job.extract(cfg1, r1)
    assert exc_sd.value.code == "AGY_SOFT_DENIAL"
    assert (cfg1.state_dir / "active_claim.json").exists()
    assert not (cfg1.state_dir / "runs" / r1 / "extraction.json").exists()
    with pytest.raises(job.WatchlistJobError) as exc_retry:
        job.extract(cfg1, r1)
    assert exc_retry.value.code == "EXTRACTION_ALREADY_ATTEMPTED"
    assert int(cnt1.read_text()) == 1
    with pytest.raises(job.WatchlistJobError) as exc_fin:
        job.finalize(cfg1, r1)
    assert exc_fin.value.code == "EXTRACTION_NOT_COMPLETED"

    # 2. Malformed denied_actions (non-list) rejected
    d2 = tmp_path / "malformed_denial"
    fake_mal = _write_fake_agy(
        d2 / "fake_agy_mal_denied.py",
        """
        import json
        print(json.dumps({"status": "SUCCESS", "denied_actions": "unexpected-string", "structured_output": {}}))
        """,
    )
    cfg2 = _make_config(job, d2, agy_exe=fake_mal)
    r2 = job.prepare(cfg2, days=7)["run_id"]
    with pytest.raises(job.WatchlistJobError) as exc_md:
        job.extract(cfg2, r2)
    assert exc_md.value.code == "AGY_MALFORMED_DENIED_ACTIONS"

    # 3. Valid symlink launcher records resolved path and exact SHA-256 identity
    d3 = tmp_path / "symlink_exe"
    real_target = _standard_fake_agy(d3 / "real_agy_target.py", d3 / "rec.json", d3 / "cnt.txt")
    symlink_launcher = d3 / "agy_symlink"
    symlink_launcher.symlink_to(real_target)
    expected_sha = job.sha256_bytes(real_target.read_bytes())

    cfg3 = _make_config(job, d3, agy_exe=symlink_launcher)
    r3 = job.prepare(cfg3, days=7)["run_id"]
    ext3 = job.extract(cfg3, r3)
    assert ext3["status"] == "COMPLETED"
    assert ext3["executable_resolved_path"] == str(real_target.resolve())
    assert ext3["executable_sha256"] == expected_sha
    rec3 = json.loads((d3 / "rec.json").read_text(encoding="utf-8"))
    assert rec3["argv"][0] == str(symlink_launcher)


def test_code_drift_refused_before_s1_module_import_in_extract_and_finalize(tmp_path):
    """
    Behavioral security regression: tampering an S1 validator or merger module after prepare
    must be refused with CODE_OR_ASSET_DRIFT BEFORE importing/executing any top-level code
    in the drifted module, with zero raw-child or candidate writes.
    """
    job = _load_job_module()

    # Subcase A: Drift in scratch scripts/run_agent_extraction.py before extract
    d_ext = tmp_path / "drift_before_extract"
    code_ext = _copy_code_snapshot(d_ext / "code_copy")
    cnt_ext = d_ext / "agy_cnt.txt"
    fake_ext = _standard_fake_agy(d_ext / "fake_agy.py", d_ext / "rec.json", cnt_ext)
    cfg_ext = _make_config(job, d_ext, code_root=code_ext, agy_exe=fake_ext)
    run_ext = job.prepare(cfg_ext, days=7)["run_id"]

    marker_ext = d_ext / "validator_imported.marker"
    val_script = code_ext / "update_pipeline/scripts/run_agent_extraction.py"
    val_script.write_text(
        val_script.read_text(encoding="utf-8")
        + f"\nfrom pathlib import Path as _P\n_P({str(marker_ext)!r}).write_text('IMPORTED', encoding='utf-8')\n",
        encoding="utf-8",
    )

    # Invoke real extract via public CLI (fresh subprocess -> genuine unimported module state)
    res_ext = subprocess.run(
        [
            sys.executable, "-B", str(code_ext / "update_pipeline/watchlist_job.py"),
            "--code-root", str(code_ext),
            "--data-repo", str(cfg_ext.data_repo),
            "--state-dir", str(cfg_ext.state_dir),
            "--tmp-dir", str(cfg_ext.tmp_dir),
            "--agy-executable", str(fake_ext),
            "extract", "--run-id", run_ext,
        ],
        capture_output=True, text=True, timeout=20,
    )
    assert res_ext.returncode == 2
    assert json.loads(res_ext.stdout)["error_code"] == "CODE_OR_ASSET_DRIFT"
    assert not marker_ext.exists(), "Drifted run_agent_extraction.py executed at import time BEFORE code-identity check!"
    assert not cnt_ext.exists(), "Fake AGY child must not run on code drift"
    ev_dir_ext = cfg_ext.state_dir / "runs" / run_ext / "evidence"
    assert not (ev_dir_ext / "agy_stdout.raw").exists()
    assert not (ev_dir_ext / "agy_stderr.raw").exists()

    # Subcase B: Successful prepare + extract, then drift in BOTH validator and merger before finalize
    d_fin = tmp_path / "drift_before_finalize"
    code_fin = _copy_code_snapshot(d_fin / "code_copy")
    fake_fin = _standard_fake_agy(d_fin / "fake_agy.py", d_fin / "rec.json", d_fin / "cnt.txt")
    cfg_fin = _make_config(job, d_fin, code_root=code_fin, agy_exe=fake_fin)
    run_fin = job.prepare(cfg_fin, days=7)["run_id"]
    ext_ok = job.extract(cfg_fin, run_fin)
    assert ext_ok["status"] == "COMPLETED"

    run_dir_fin = cfg_fin.state_dir / "runs" / run_fin
    wt_fin = Path(json.loads((run_dir_fin / "run.json").read_text(encoding="utf-8"))["worktree_path"])
    wt_before = (
        (wt_fin / "FlipCharts/watchlist.yaml").read_bytes(),
        (wt_fin / "grep_alpha/watchlists/IDB_top_50.yaml").read_bytes(),
    )

    marker_val = d_fin / "fin_validator_imported.marker"
    marker_merge = d_fin / "fin_merger_imported.marker"
    val_fin = code_fin / "update_pipeline/scripts/run_agent_extraction.py"
    merge_fin = code_fin / "update_pipeline/scripts/merge_watchlists.py"
    val_fin.write_text(
        val_fin.read_text(encoding="utf-8")
        + f"\nfrom pathlib import Path as _P\n_P({str(marker_val)!r}).write_text('IMPORTED', encoding='utf-8')\n",
        encoding="utf-8",
    )
    merge_fin.write_text(
        merge_fin.read_text(encoding="utf-8")
        + f"\nfrom pathlib import Path as _P\n_P({str(marker_merge)!r}).write_text('IMPORTED', encoding='utf-8')\n",
        encoding="utf-8",
    )

    res_fin = subprocess.run(
        [
            sys.executable, "-B", str(code_fin / "update_pipeline/watchlist_job.py"),
            "--code-root", str(code_fin),
            "--data-repo", str(cfg_fin.data_repo),
            "--state-dir", str(cfg_fin.state_dir),
            "--tmp-dir", str(cfg_fin.tmp_dir),
            "finalize", "--run-id", run_fin,
        ],
        capture_output=True, text=True, timeout=20,
    )
    assert res_fin.returncode == 2
    assert json.loads(res_fin.stdout)["error_code"] == "CODE_OR_ASSET_DRIFT"
    assert not marker_val.exists(), "Drifted run_agent_extraction.py executed at import time BEFORE finalize code-identity check!"
    assert not marker_merge.exists(), "Drifted merge_watchlists.py executed at import time BEFORE finalize code-identity check!"
    assert not (run_dir_fin / "result.json").exists()
    assert not (run_dir_fin / "candidates").exists()
    assert (
        (wt_fin / "FlipCharts/watchlist.yaml").read_bytes(),
        (wt_fin / "grep_alpha/watchlists/IDB_top_50.yaml").read_bytes(),
    ) == wt_before


def _init_fixture_remote_and_clone(tmp_path: Path, flip_text: Optional[str] = None, ga_text: Optional[str] = None) -> Tuple[Path, Path, str]:
    """Create a disposable local bare Git remote ('origin') and a local clone on 'master'."""
    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "master", str(remote)], check=True)
    seed = tmp_path / "seed_repo"
    base_commit = _init_fixture_repo(seed, flip_text=flip_text, ga_text=ga_text)
    subprocess.run(["git", "-C", str(seed), "remote", "add", "origin", str(remote)], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "master"], check=True)
    clone = tmp_path / "clone_repo"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "config", "user.name", "Fixture"], check=True)
    subprocess.run(["git", "-C", str(clone), "config", "user.email", "fixture@example.invalid"], check=True)
    return remote, clone, base_commit


def _write_fake_gh(
    path: Path,
    state_file: Path,
    *,
    mode: str = "ok",
    secret: str = "",
    remote_repo: Optional[Path] = None,
) -> Path:
    """Create a stateful disposable fake `gh` CLI executable for offline S3 publication tests."""
    path.parent.mkdir(parents=True, exist_ok=True)
    remote_str = str(remote_repo) if remote_repo is not None else ""
    script = f"#!{sys.executable}\n" + textwrap.dedent(
        f"""
        import json, subprocess, sys
        from pathlib import Path

        state_path = Path({str(state_file)!r})
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {{"calls": [], "prs": []}}
        argv = sys.argv[1:]
        state["calls"].append(argv)

        mode = state.get("mode", {mode!r})
        secret = {secret!r}
        remote_repo = {remote_str!r}

        def _save():
            state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

        def _opt(flag, default=None):
            if flag in argv:
                idx = argv.index(flag)
                if idx + 1 < len(argv):
                    return argv[idx + 1]
            return default

        def _resolve_remote_head(branch_name: str):
            if remote_repo:
                p = subprocess.run(
                    ["git", "-C", remote_repo, "rev-parse", "--verify", f"refs/heads/{{branch_name}}"],
                    capture_output=True, text=True,
                )
                if p.returncode == 0:
                    return p.stdout.strip()
            return state.get("expected_head_oid")

        if argv[:2] == ["pr", "list"]:
            repo = _opt("--repo")
            head = _opt("--head")
            req_state = _opt("--state", "open")
            prs = list(state.get("prs", []))
            if head:
                prs = [p for p in prs if p.get("headRefName") == head]
            if req_state != "all":
                prs = [p for p in prs if str(p.get("state", "")).lower() == req_state.lower()]
            _save()
            print(json.dumps(prs))
            sys.exit(0)

        if argv[:2] == ["pr", "create"]:
            repo = _opt("--repo")
            base = _opt("--base")
            head = _opt("--head")
            title = _opt("--title", "")
            body = _opt("--body", "")
            if mode == "fail_create":
                _save()
                sys.stderr.write(f"gh api error 500 token={{secret}}\\n")
                sys.exit(1)
            pr_num = len(state.get("prs", [])) + 101
            pr_url = f"https://github.com/{{repo}}/pull/{{pr_num}}"
            head_oid = _resolve_remote_head(head)
            files = state.get("expected_files", [
                {{"path": "FlipCharts/watchlist.yaml"}},
                {{"path": "grep_alpha/watchlists/IDB_top_50.yaml"}},
            ])
            pr = {{
                "number": pr_num,
                "url": pr_url,
                "state": "OPEN",
                "baseRefName": base,
                "headRefName": head,
                "headRefOid": head_oid,
                "files": files,
                "mergedAt": None,
                "title": title,
                "body": body,
                "repo": repo,
            }}
            state.setdefault("prs", []).append(pr)
            _save()
            print(pr_url)
            sys.exit(0)

        if argv[:2] == ["pr", "view"]:
            ref = argv[2] if len(argv) > 2 else ""
            _save()
            if mode == "fail_view":
                sys.stderr.write(f"gh view error token={{secret}}\\n")
                sys.exit(1)
            found = None
            for p in state.get("prs", []):
                if str(p.get("number")) == str(ref) or p.get("url") == ref or p.get("headRefName") == ref:
                    found = dict(p)
                    break
            if found is None:
                sys.stderr.write("no pull request found\\n")
                sys.exit(1)
            if mode == "bad_base":
                found["baseRefName"] = "develop"
            elif mode == "bad_head":
                found["headRefName"] = "other-branch"
            elif mode == "bad_oid":
                found["headRefOid"] = "0" * 40
            elif mode == "null_oid":
                found["headRefOid"] = None
            elif mode == "empty_oid":
                found["headRefOid"] = ""
            elif mode == "malformed_oid":
                found["headRefOid"] = "not-a-valid-sha"
            elif mode == "missing_oid":
                found.pop("headRefOid", None)
            elif mode == "bad_files":
                found["files"] = [{{"path": "FlipCharts/watchlist.yaml"}}, {{"path": "update_pipeline/watchlist_job.py"}}]
            elif mode == "bad_url":
                found["url"] = f"https://github.com/owner/repo/pull/101?token={{secret}}"
            print(json.dumps(found))
            sys.exit(0)

        _save()
        sys.stderr.write(f"unsupported fake gh args: {{argv}}\\n")
        sys.exit(1)
        """
    ).lstrip()
    path.write_text(script, encoding="utf-8")
    os.chmod(path, 0o700)
    return path


def test_s3_public_cli_end_to_end_prepare_extract_finalize_publish_and_reentry(tmp_path):
    """S3 end-to-end: prepare -> CLI extract -> CLI finalize -> CLI publish -> verified remote/PR -> reentry."""
    job = _load_job_module()
    remote, clone, base_commit = _init_fixture_remote_and_clone(tmp_path)
    record_file = tmp_path / "agy_record.json"
    count_file = tmp_path / "agy_count.txt"
    fake_agy = _standard_fake_agy(tmp_path / "fake_agy.py", record_file, count_file, include_observed_model=True)
    gh_state = tmp_path / "gh_state.json"
    fake_gh = _write_fake_gh(tmp_path / "fake_gh.py", gh_state, remote_repo=remote)

    cfg = _make_config(job, tmp_path, repo=clone, agy_exe=fake_agy)
    cfg.github_repo = "example/grep_alpha"
    cfg.gh_executable = fake_gh

    prep = job.prepare(cfg, days=7)
    run_id = prep["run_id"]
    assert prep["status"] == "PREPARED"

    # Run extract, finalize, and publish through the actual public CLI
    cli_base = [
        sys.executable, "-B", str(ROOT / "update_pipeline/watchlist_job.py"),
        "--code-root", str(ROOT),
        "--data-repo", str(clone),
        "--state-dir", str(cfg.state_dir),
        "--tmp-dir", str(cfg.tmp_dir),
        "--agy-executable", str(fake_agy),
        "--github-repo", "example/grep_alpha",
        "--gh-executable", str(fake_gh),
    ]
    ext_proc = subprocess.run([*cli_base, "extract", "--run-id", run_id], capture_output=True, text=True, timeout=30)
    assert ext_proc.returncode == 0, ext_proc.stdout + ext_proc.stderr
    ext = json.loads(ext_proc.stdout)
    assert ext["status"] == "COMPLETED"

    fin_proc = subprocess.run([*cli_base, "finalize", "--run-id", run_id], capture_output=True, text=True, timeout=30)
    assert fin_proc.returncode == 0, fin_proc.stdout + fin_proc.stderr
    fin = json.loads(fin_proc.stdout)
    assert fin["status"] == "FINALIZED"

    pub_proc = subprocess.run([*cli_base, "publish", "--run-id", run_id], capture_output=True, text=True, timeout=30)
    assert pub_proc.returncode == 0, pub_proc.stdout + pub_proc.stderr
    pub = json.loads(pub_proc.stdout)
    assert pub["status"] == "PUBLISHED"
    assert pub["published"] is True
    assert pub["branch_name"] == f"automated/watchlist-refresh-{run_id}"
    assert pub["pr_url"] == "https://github.com/example/grep_alpha/pull/101"
    assert pub["coverage_advanced"] is True
    assert pub["claim_released"] is True
    assert not (cfg.state_dir / "active_claim.json").exists()

    # Verify bare remote has exact branch, untouched master, exact commit message, and ONLY the two watchlists
    remote_master = subprocess.run(
        ["git", "-C", str(remote), "rev-parse", "refs/heads/master"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert remote_master == base_commit
    remote_branch_sha = subprocess.run(
        ["git", "-C", str(remote), "rev-parse", f"refs/heads/automated/watchlist-refresh-{run_id}"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert remote_branch_sha == pub["commit_sha"]
    commit_msg = subprocess.run(
        ["git", "-C", str(remote), "log", "-1", "--format=%s", remote_branch_sha],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert commit_msg == "[Automated] Weekly Watchlist Refresh - 2026-11-30"
    committed_files = subprocess.run(
        ["git", "-C", str(remote), "diff-tree", "--no-commit-id", "--name-only", "-r", remote_branch_sha],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    assert set(committed_files) == {"FlipCharts/watchlist.yaml", "grep_alpha/watchlists/IDB_top_50.yaml"}

    # Verify coverage.json advanced
    cov = json.loads((cfg.state_dir / "coverage.json").read_text(encoding="utf-8"))
    assert cov["last_covered_until"] == prep["window_end"]
    assert cov["last_run_id"] == run_id

    # Same-run reentry on publish returns stored receipt without repeating extraction or creating a second PR
    pub2_proc = subprocess.run([*cli_base, "publish", "--run-id", run_id], capture_output=True, text=True, timeout=30)
    assert pub2_proc.returncode == 0, pub2_proc.stdout + pub2_proc.stderr
    pub2 = json.loads(pub2_proc.stdout)
    assert pub2["status"] == "PUBLISHED"
    assert pub2["reused_receipt"] is True
    assert pub2["pr_url"] == pub["pr_url"]
    assert pub2["commit_sha"] == pub["commit_sha"]
    assert int(count_file.read_text()) == 1
    gh_data = json.loads(gh_state.read_text(encoding="utf-8"))
    assert len(gh_data["prs"]) == 1


def test_s3_hermes_weekly_prompt_rendering_and_contract(tmp_path):
    """Render versioned update_pipeline/hermes_weekly_prompt.md for canary vs G4 and enforce safety contract."""
    job = _load_job_module()
    template = ROOT / "update_pipeline/hermes_weekly_prompt.md"
    assert template.is_file()

    common_kwargs = dict(
        python_executable=Path("/home/guid/.local/share/grep-alpha-watchlist/venv/bin/python"),
        controller_path=Path("/home/guid/.local/share/grep-alpha-watchlist/repo/update_pipeline/watchlist_job.py"),
        code_root=Path("/home/guid/.local/share/grep-alpha-watchlist/repo"),
        data_repo=Path("/home/guid/.local/share/grep-alpha-watchlist/repo"),
        state_dir=Path("/home/guid/.local/state/grep-alpha-watchlist"),
        tmp_dir=Path("/tmp/grep-alpha-watchlist"),
        agy_executable=Path("/usr/local/bin/agy"),
        github_repo="example/grep_alpha",
    )
    canary_prompt = job.render_hermes_weekly_prompt(template, ROOT, publish_authorized=False, **common_kwargs)
    g4_prompt = job.render_hermes_weekly_prompt(template, ROOT, publish_authorized=True, **common_kwargs)

    assert "{{" not in canary_prompt and "{{" not in g4_prompt
    assert str(common_kwargs["controller_path"]) in canary_prompt
    assert "abandon" in canary_prompt.lower() and "never" in canary_prompt.lower()
    assert "DO NOT invoke `publish`" in canary_prompt or "do not invoke `publish`" in canary_prompt.lower()
    assert "publish --run-id" in g4_prompt

    # Relative path must be rejected
    with pytest.raises(job.WatchlistJobError) as exc_rel:
        job.render_hermes_weekly_prompt(
            template, ROOT, publish_authorized=False, **{**common_kwargs, "code_root": Path("relative/repo")}
        )
    assert exc_rel.value.code == "RELATIVE_PATH_REJECTED"

    # Drift in update_pipeline/hermes_weekly_prompt.md after prepare is caught as CODE_OR_ASSET_DRIFT
    code_copy = _copy_code_snapshot(tmp_path / "code_copy")
    fake_agy = _standard_fake_agy(tmp_path / "fake_agy.py", tmp_path / "rec.json", tmp_path / "cnt.txt")
    cfg = _make_config(job, tmp_path / "drift_hermes", code_root=code_copy, agy_exe=fake_agy)
    run_id = job.prepare(cfg, days=7)["run_id"]
    h_prompt = code_copy / "update_pipeline/hermes_weekly_prompt.md"
    h_prompt.write_bytes(h_prompt.read_bytes() + b"\n# drifted\n")
    with pytest.raises(job.WatchlistJobError) as exc_drift:
        job.extract(cfg, run_id)
    assert exc_drift.value.code == "CODE_OR_ASSET_DRIFT"


def test_s3_publish_safety_guards_drift_tampering_dirty_worktree_and_bad_pr_readback(tmp_path):
    """Exercise remote-base drift, candidate tampering, pre-staged/untracked/symlink paths, and bad PR read-back."""
    job = _load_job_module()
    secret = "SYNTHETIC_GH_SECRET_999111"

    def _prepare_finalized(sub: Path, gh_mode: str = "ok"):
        remote, clone, base_commit = _init_fixture_remote_and_clone(sub)
        fake_agy = _standard_fake_agy(sub / "fake_agy.py", sub / "rec.json", sub / "cnt.txt")
        gh_state = sub / "gh_state.json"
        fake_gh = _write_fake_gh(sub / "fake_gh.py", gh_state, mode=gh_mode, secret=secret, remote_repo=remote)
        cfg = _make_config(job, sub, repo=clone, agy_exe=fake_agy)
        cfg.github_repo = "example/grep_alpha"
        cfg.gh_executable = fake_gh
        run_id = job.prepare(cfg, days=7)["run_id"]
        job.extract(cfg, run_id)
        job.finalize(cfg, run_id)
        run_dir = cfg.state_dir / "runs" / run_id
        wt = Path(json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["worktree_path"])
        return remote, clone, base_commit, cfg, run_id, wt, gh_state

    # 1. Remote master drift -> REMOTE_BASE_DRIFT, no push, no PR, claim retained, coverage unchanged
    remote1, _, _, cfg1, run1, _, gh_state1 = _prepare_finalized(tmp_path / "drift")
    pusher = tmp_path / "drift/other_clone"
    subprocess.run(["git", "clone", "-q", str(remote1), str(pusher)], check=True)
    subprocess.run(["git", "-C", str(pusher), "config", "user.name", "Other"], check=True)
    subprocess.run(["git", "-C", str(pusher), "config", "user.email", "other@example.invalid"], check=True)
    (pusher / "README.txt").write_text("upstream move\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(pusher), "add", "README.txt"], check=True)
    subprocess.run(["git", "-C", str(pusher), "commit", "-qm", "upstream commit"], check=True)
    subprocess.run(["git", "-C", str(pusher), "push", "-q", "origin", "master"], check=True)

    with pytest.raises(job.WatchlistJobError) as exc_drift:
        job.publish(cfg1, run1)
    assert exc_drift.value.code == "REMOTE_BASE_DRIFT"
    assert (cfg1.state_dir / "active_claim.json").exists()
    assert not (cfg1.state_dir / "coverage.json").exists()
    assert not gh_state1.exists()

    # 2. Candidate tampering after finalize -> CANDIDATE_HASH_MISMATCH
    _, _, _, cfg2, run2, wt2, _ = _prepare_finalized(tmp_path / "tamper")
    flip2 = wt2 / "FlipCharts/watchlist.yaml"
    flip2.write_text(flip2.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    with pytest.raises(job.WatchlistJobError) as exc_tamp:
        job.publish(cfg2, run2)
    assert exc_tamp.value.code == "CANDIDATE_HASH_MISMATCH"
    assert (cfg2.state_dir / "active_claim.json").exists()

    # 3. Pre-staged file & untracked rogue file in worktree -> DIRTY_STAGED_WORKTREE / UNEXPECTED_WORKTREE_ARTIFACTS
    _, _, _, cfg3, run3, wt3, _ = _prepare_finalized(tmp_path / "dirty")
    rogue = wt3 / "rogue.txt"
    rogue.write_text("rogue", encoding="utf-8")
    with pytest.raises(job.WatchlistJobError) as exc_untracked:
        job.publish(cfg3, run3)
    assert exc_untracked.value.code == "UNEXPECTED_WORKTREE_ARTIFACTS"
    subprocess.run(["git", "-C", str(wt3), "add", "rogue.txt"], check=True)
    with pytest.raises(job.WatchlistJobError) as exc_staged:
        job.publish(cfg3, run3)
    assert exc_staged.value.code == "DIRTY_STAGED_WORKTREE"
    assert (cfg3.state_dir / "active_claim.json").exists()

    # 4. Symlink escape on watchlist path -> SYMLINK_REJECTED
    _, _, _, cfg4, run4, wt4, _ = _prepare_finalized(tmp_path / "symlink")
    outside = tmp_path / "symlink/outside.yaml"
    flip4 = wt4 / "FlipCharts/watchlist.yaml"
    outside.write_bytes(flip4.read_bytes())
    flip4.unlink()
    flip4.symlink_to(outside)
    with pytest.raises(job.WatchlistJobError) as exc_sym:
        job.publish(cfg4, run4)
    assert exc_sym.value.code == "SYMLINK_REJECTED"

    # 5. Bad PR read-back cases (wrong base, wrong head, wrong OID, unauthorized files, bad URL, fail_view secret redaction)
    for bad_mode in ("bad_base", "bad_head", "bad_oid", "bad_files", "bad_url", "fail_view"):
        _, _, _, cfg_b, run_b, _, _ = _prepare_finalized(tmp_path / f"rb_{bad_mode}", gh_mode=bad_mode)
        with pytest.raises(job.WatchlistJobError) as exc_rb:
            job.publish(cfg_b, run_b)
        assert exc_rb.value.code == "PR_VERIFICATION_FAILED", f"{bad_mode}: {exc_rb.value.code}"
        assert secret not in str(exc_rb.value)
        assert secret not in json.dumps(exc_rb.value.details)
        assert (cfg_b.state_dir / "active_claim.json").exists()
        assert not (cfg_b.state_dir / "coverage.json").exists()


def test_s3_publish_push_success_then_pr_failure_and_same_run_recovery(tmp_path):
    """Push succeeds then PR create fails (redacting secrets); same-run recovery finishes without re-extracting or double-committing."""
    job = _load_job_module()
    secret = "SYNTHETIC_PR_CREATE_SECRET_555"

    # Case A: push succeeds, gh pr create fails -> recovery creates PR from exact same commit_sha
    dir_a = tmp_path / "recover_create"
    remote_a, clone_a, _ = _init_fixture_remote_and_clone(dir_a)
    cnt_a = dir_a / "agy_cnt.txt"
    fake_agy_a = _standard_fake_agy(dir_a / "fake_agy.py", dir_a / "rec.json", cnt_a)
    gh_state_a = dir_a / "gh_state.json"
    fake_gh_a = _write_fake_gh(dir_a / "fake_gh.py", gh_state_a, mode="fail_create", secret=secret, remote_repo=remote_a)

    cfg_a = _make_config(job, dir_a, repo=clone_a, agy_exe=fake_agy_a)
    cfg_a.github_repo = "example/grep_alpha"
    cfg_a.gh_executable = fake_gh_a

    run_a = job.prepare(cfg_a, days=7)["run_id"]
    job.extract(cfg_a, run_a)
    job.finalize(cfg_a, run_a)

    with pytest.raises(job.WatchlistJobError) as exc_fail:
        job.publish(cfg_a, run_a)
    assert exc_fail.value.code == "GH_PR_CREATE_FAILED"
    assert secret not in str(exc_fail.value)
    assert secret not in json.dumps(exc_fail.value.details)
    assert (cfg_a.state_dir / "active_claim.json").exists()
    assert not (cfg_a.state_dir / "coverage.json").exists()

    pub_state_a = json.loads((cfg_a.state_dir / "runs" / run_a / "publication_state.json").read_text(encoding="utf-8"))
    assert pub_state_a["status"] == "PUSHED"
    first_commit_sha = pub_state_a["commit_sha"]
    raw_err_a = cfg_a.state_dir / "runs" / run_a / "evidence/gh_pr_create_err.raw"
    assert secret in raw_err_a.read_text(encoding="utf-8")
    assert stat.S_IMODE(raw_err_a.stat().st_mode) == 0o600

    # Restore healthy gh and recover the SAME run without re-extracting or creating a second commit
    st_obj_a = json.loads(gh_state_a.read_text(encoding="utf-8"))
    st_obj_a["mode"] = "ok"
    gh_state_a.write_text(json.dumps(st_obj_a, indent=2), encoding="utf-8")

    rec_a = job.publish(cfg_a, run_a)
    assert rec_a["status"] == "PUBLISHED"
    assert rec_a["commit_sha"] == first_commit_sha
    assert rec_a["pr_url"] == "https://github.com/example/grep_alpha/pull/101"
    assert rec_a["coverage_advanced"] is True
    assert rec_a["claim_released"] is True
    assert not (cfg_a.state_dir / "active_claim.json").exists()
    assert int(cnt_a.read_text()) == 1

    # Case B: gh pr create succeeded remotely, then gh pr view failed -> recovery reuses existing OPEN PR (no duplicate!)
    dir_b = tmp_path / "recover_view"
    remote_b, clone_b, _ = _init_fixture_remote_and_clone(dir_b)
    cnt_b = dir_b / "agy_cnt.txt"
    fake_agy_b = _standard_fake_agy(dir_b / "fake_agy.py", dir_b / "rec.json", cnt_b)
    gh_state_b = dir_b / "gh_state.json"
    fake_gh_b = _write_fake_gh(dir_b / "fake_gh.py", gh_state_b, mode="fail_view", secret=secret, remote_repo=remote_b)

    cfg_b = _make_config(job, dir_b, repo=clone_b, agy_exe=fake_agy_b)
    cfg_b.github_repo = "example/grep_alpha"
    cfg_b.gh_executable = fake_gh_b

    run_b = job.prepare(cfg_b, days=7)["run_id"]
    job.extract(cfg_b, run_b)
    job.finalize(cfg_b, run_b)

    with pytest.raises(job.WatchlistJobError) as exc_view:
        job.publish(cfg_b, run_b)
    assert exc_view.value.code == "PR_VERIFICATION_FAILED"
    assert (cfg_b.state_dir / "active_claim.json").exists()
    assert len(json.loads(gh_state_b.read_text(encoding="utf-8"))["prs"]) == 1

    st_obj_b = json.loads(gh_state_b.read_text(encoding="utf-8"))
    st_obj_b["mode"] = "ok"
    gh_state_b.write_text(json.dumps(st_obj_b, indent=2), encoding="utf-8")

    rec_b = job.publish(cfg_b, run_b)
    assert rec_b["status"] == "PUBLISHED"
    assert rec_b["pr_url"] == "https://github.com/example/grep_alpha/pull/101"
    assert len(json.loads(gh_state_b.read_text(encoding="utf-8"))["prs"]) == 1
    assert int(cnt_b.read_text()) == 1


def test_s3_pr_dispositions_open_unmerged_closed_rejected_and_merged(tmp_path):
    """Verify open PR blocking, closed-without-merge refusal in publish & prepare, and merged PR recovery."""
    job = _load_job_module()

    # 1. Closed-without-merge PR refuses publish, retains claim, does NOT advance coverage
    dir_c = tmp_path / "closed_unmerged"
    _, clone_c, _ = _init_fixture_remote_and_clone(dir_c)
    fake_agy_c = _standard_fake_agy(dir_c / "fake_agy.py", dir_c / "rec.json", dir_c / "cnt.txt")
    gh_state_c = dir_c / "gh_state.json"
    fake_gh_c = _write_fake_gh(dir_c / "fake_gh.py", gh_state_c, mode="fail_view")
    cfg_c = _make_config(job, dir_c, repo=clone_c, agy_exe=fake_agy_c)
    cfg_c.github_repo = "example/grep_alpha"
    cfg_c.gh_executable = fake_gh_c

    run_c = job.prepare(cfg_c, days=7)["run_id"]
    job.extract(cfg_c, run_c)
    job.finalize(cfg_c, run_c)
    with pytest.raises(job.WatchlistJobError):
        job.publish(cfg_c, run_c)

    # Mark the PR CLOSED without mergedAt -> retry MUST refuse with PR_CLOSED_WITHOUT_MERGE
    st_c = json.loads(gh_state_c.read_text(encoding="utf-8"))
    st_c["mode"] = "ok"
    st_c["prs"][0]["state"] = "CLOSED"
    st_c["prs"][0]["mergedAt"] = None
    gh_state_c.write_text(json.dumps(st_c, indent=2), encoding="utf-8")

    with pytest.raises(job.WatchlistJobError) as exc_closed:
        job.publish(cfg_c, run_c)
    assert exc_closed.value.code == "PR_CLOSED_WITHOUT_MERGE"
    assert (cfg_c.state_dir / "active_claim.json").exists()
    assert not (cfg_c.state_dir / "coverage.json").exists()

    # 2. Closed-without-merge PR detected by default_check_pending_pr blocks next prepare
    dir_p = tmp_path / "prepare_closed"
    _, clone_p, _ = _init_fixture_remote_and_clone(dir_p)
    gh_state_p = dir_p / "gh_state.json"
    gh_state_p.write_text(
        json.dumps(
            {
                "calls": [],
                "prs": [
                    {
                        "number": 88,
                        "url": "https://github.com/example/grep_alpha/pull/88",
                        "state": "CLOSED",
                        "headRefName": "automated/watchlist-refresh-prior-run",
                        "mergedAt": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    fake_gh_p = _write_fake_gh(dir_p / "fake_gh.py", gh_state_p)
    cfg_p = _make_config(job, dir_p, repo=clone_p)
    cfg_p.github_repo = "example/grep_alpha"
    cfg_p.gh_executable = fake_gh_p
    cfg_p.check_pending_pr = None  # Use real default_check_pending_pr against fake gh
    cfg_p.state_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime(2026, 11, 30, 12, 0, 0, tzinfo=datetime.timezone.utc)
    (cfg_p.state_dir / "coverage.json").write_text(
        json.dumps(
            {
                "last_covered_until": (now - datetime.timedelta(days=7)).isoformat(),
                "last_branch_name": "automated/watchlist-refresh-prior-run",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(job.WatchlistJobError) as exc_pclosed:
        job.prepare(cfg_p, days=None)
    assert exc_pclosed.value.code == "PR_CLOSED_WITHOUT_MERGE"
    assert exc_pclosed.value.details["pending_pr_url"] == "https://github.com/example/grep_alpha/pull/88"
    assert not (cfg_p.state_dir / "active_claim.json").exists()

    # 3. Merged PR on same-run recovery verifies base/head/files and completes cleanly
    dir_m = tmp_path / "merged_recover"
    remote_m, clone_m, _ = _init_fixture_remote_and_clone(dir_m)
    fake_agy_m = _standard_fake_agy(dir_m / "fake_agy.py", dir_m / "rec.json", dir_m / "cnt.txt")
    gh_state_m = dir_m / "gh_state.json"
    fake_gh_m = _write_fake_gh(dir_m / "fake_gh.py", gh_state_m, mode="fail_view", remote_repo=remote_m)
    cfg_m = _make_config(job, dir_m, repo=clone_m, agy_exe=fake_agy_m)
    cfg_m.github_repo = "example/grep_alpha"
    cfg_m.gh_executable = fake_gh_m

    run_m = job.prepare(cfg_m, days=7)["run_id"]
    job.extract(cfg_m, run_m)
    job.finalize(cfg_m, run_m)
    with pytest.raises(job.WatchlistJobError):
        job.publish(cfg_m, run_m)

    st_m = json.loads(gh_state_m.read_text(encoding="utf-8"))
    st_m["mode"] = "ok"
    st_m["prs"][0]["state"] = "MERGED"
    st_m["prs"][0]["mergedAt"] = "2026-11-30T13:00:00Z"
    gh_state_m.write_text(json.dumps(st_m, indent=2), encoding="utf-8")

    rec_m = job.publish(cfg_m, run_m)
    assert rec_m["status"] == "PUBLISHED"
    assert rec_m["pr_state"] == "MERGED"
    assert rec_m["coverage_advanced"] is True
    assert not (cfg_m.state_dir / "active_claim.json").exists()


def test_s3_empty_discovery_and_noop_skip_inference_and_publication(tmp_path):
    """Complete empty discovery (NO_CHANGE) and semantic no-op (NO_OP) skip push/PR, advance coverage, and release claim."""
    job = _load_job_module()

    # 1. Empty discovery -> NO_CHANGE: zero AGY child, zero push/PR
    dir_e = tmp_path / "empty_ctrl"
    remote_e, clone_e, base_e = _init_fixture_remote_and_clone(dir_e)
    marker_e = dir_e / "agy_must_not_run.txt"
    fake_agy_e = _write_fake_agy(dir_e / "fake_agy.py", f"from pathlib import Path; Path({str(marker_e)!r}).write_text('RAN')")
    gh_state_e = dir_e / "gh_state.json"
    fake_gh_e = _write_fake_gh(dir_e / "fake_gh.py", gh_state_e)
    cfg_e = _make_config(job, dir_e, repo=clone_e, agy_exe=fake_agy_e, videos=[])
    cfg_e.github_repo = "example/grep_alpha"
    cfg_e.gh_executable = fake_gh_e

    prep_e = job.prepare(cfg_e, days=7)
    ext_e = job.extract(cfg_e, prep_e["run_id"])
    fin_e = job.finalize(cfg_e, prep_e["run_id"])
    pub_e = job.publish(cfg_e, prep_e["run_id"])
    assert ext_e["skipped_inference"] is True
    assert not marker_e.exists()
    assert fin_e["status"] == "NO_CHANGE"
    assert pub_e["status"] == "NO_CHANGE"
    assert pub_e["published"] is False and pub_e["skipped_publication"] is True
    assert pub_e["coverage_advanced"] is True and pub_e["claim_released"] is True
    assert not (cfg_e.state_dir / "active_claim.json").exists()
    assert not gh_state_e.exists()
    refs_e = subprocess.run(["git", "-C", str(remote_e), "for-each-ref", "--format=%(refname)"], capture_output=True, text=True, check=True).stdout.splitlines()
    assert refs_e == ["refs/heads/master"]

    # 2. Semantic no-op -> NO_OP: exact bytes preserved, zero push/PR
    dir_n = tmp_path / "noop_ctrl"
    flip_raw = "# keep\n- symbol: AAPL\n  status: trimmed\n  thesis: '2026-08-01:Strong iPhone demand breakout'\n  tags: Big_Tech\n  date: '2026-08-01'\n  added: '2026-07-23'\n"
    ga_raw = "name: ibd top 50\nupdated: '2026-08-01'\ntickers:\n- symbol: AAPL\n  status: trimmed\n  thesis: '2026-08-01:Strong iPhone demand breakout'\n  tags: Big_Tech\n  date: '2026-08-01'\n  added: '2026-07-23'\n"
    remote_n, clone_n, _ = _init_fixture_remote_and_clone(dir_n, flip_text=flip_raw, ga_text=ga_raw)
    fake_agy_n = _write_fake_agy(
        dir_n / "fake_agy_noop.py",
        """
        import json, re, sys
        from pathlib import Path
        prompt = sys.argv[sys.argv.index("--print") + 1]
        run_id = re.search(r"\\*\\*Run ID:\\*\\* `([^`]+)`", prompt).group(1)
        manifest = json.loads(Path(re.search(r"\\*\\*Manifest Path:\\*\\* `([^`]+)`", prompt).group(1)).read_text())
        vid = manifest["videos"][0]["video_id"]
        print(json.dumps({
            "status": "SUCCESS",
            "structured_output": {
                "run_id": run_id,
                "videos_reviewed": [vid],
                "tickers": [{
                    "symbol": "AAPL",
                    "tags": ["Big_Tech"],
                    "thesis": "Strong iPhone demand breakout",
                    "evidence": [{"video_id": vid, "quote": "AAPL broke out on strong iPhone demand"}],
                }],
            },
        }))
        """,
    )
    gh_state_n = dir_n / "gh_state.json"
    fake_gh_n = _write_fake_gh(dir_n / "fake_gh.py", gh_state_n)
    cfg_n = _make_config(job, dir_n, repo=clone_n, agy_exe=fake_agy_n)
    cfg_n.github_repo = "example/grep_alpha"
    cfg_n.gh_executable = fake_gh_n

    prep_n = job.prepare(cfg_n, days=7)
    job.extract(cfg_n, prep_n["run_id"])
    fin_n = job.finalize(cfg_n, prep_n["run_id"])
    pub_n = job.publish(cfg_n, prep_n["run_id"])
    assert fin_n["status"] == "NO_OP"
    assert pub_n["status"] == "NO_OP"
    assert pub_n["published"] is False and pub_n["skipped_publication"] is True
    assert pub_n["coverage_advanced"] is True and pub_n["claim_released"] is True
    assert not gh_state_n.exists()
    refs_n = subprocess.run(["git", "-C", str(remote_n), "for-each-ref", "--format=%(refname)"], capture_output=True, text=True, check=True).stdout.splitlines()
    assert refs_n == ["refs/heads/master"]


def test_s3_fixture_backup_restore_rehearsal_and_hash_readback(tmp_path):
    """Disposable fixture backup/restore rehearsal: mutate via finalize, restore both backups, verify exact SHA-256 read-back."""
    job = _load_job_module()
    _, clone, _ = _init_fixture_remote_and_clone(tmp_path)
    fake_agy = _standard_fake_agy(tmp_path / "fake_agy.py", tmp_path / "rec.json", tmp_path / "cnt.txt")
    cfg = _make_config(job, tmp_path, repo=clone, agy_exe=fake_agy)

    prep = job.prepare(cfg, days=7)
    run_id = prep["run_id"]
    orig_flip_sha = prep["baseline_hashes"]["FlipCharts/watchlist.yaml"]
    orig_ga_sha = prep["baseline_hashes"]["grep_alpha/watchlists/IDB_top_50.yaml"]

    job.extract(cfg, run_id)
    fin = job.finalize(cfg, run_id)
    assert fin["candidate_hashes"]["FlipCharts/watchlist.yaml"] != orig_flip_sha
    assert fin["candidate_hashes"]["grep_alpha/watchlists/IDB_top_50.yaml"] != orig_ga_sha

    run_dir = cfg.state_dir / "runs" / run_id
    wt = Path(json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["worktree_path"])
    # Rehearse restore from runs/<run-id>/backups/ into disposable worktree and read back both SHA-256 hashes
    shutil.copy2(run_dir / "backups/watchlist.yaml", wt / "FlipCharts/watchlist.yaml")
    shutil.copy2(run_dir / "backups/IDB_top_50.yaml", wt / "grep_alpha/watchlists/IDB_top_50.yaml")
    restored_flip_sha = job.sha256_file(wt / "FlipCharts/watchlist.yaml", allowed_root=wt)
    restored_ga_sha = job.sha256_file(wt / "grep_alpha/watchlists/IDB_top_50.yaml", allowed_root=wt)
    assert restored_flip_sha == orig_flip_sha
    assert restored_ga_sha == orig_ga_sha


def test_f01_pr_readback_requires_exact_non_null_commit_identity(tmp_path):
    """F01: _verify_pr_readback MUST refuse missing, null, empty, malformed, and wrong headRefOid with zero coverage/claim release."""
    job = _load_job_module()

    for bad_mode in ("missing_oid", "null_oid", "empty_oid", "malformed_oid", "bad_oid"):
        sub = tmp_path / bad_mode
        remote, clone, _ = _init_fixture_remote_and_clone(sub)
        fake_agy = _standard_fake_agy(sub / "fake_agy.py", sub / "rec.json", sub / "cnt.txt")
        gh_state = sub / "gh_state.json"
        fake_gh = _write_fake_gh(sub / "fake_gh.py", gh_state, mode=bad_mode, remote_repo=remote)
        cfg = _make_config(job, sub, repo=clone, agy_exe=fake_agy)
        cfg.github_repo = "example/grep_alpha"
        cfg.gh_executable = fake_gh

        run_id = job.prepare(cfg, days=7)["run_id"]
        job.extract(cfg, run_id)
        job.finalize(cfg, run_id)

        cli_pub = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "update_pipeline/watchlist_job.py"),
                "--code-root", str(ROOT),
                "--data-repo", str(clone),
                "--state-dir", str(cfg.state_dir),
                "--tmp-dir", str(cfg.tmp_dir),
                "--github-repo", "example/grep_alpha",
                "--gh-executable", str(fake_gh),
                "publish", "--run-id", run_id,
            ],
            capture_output=True, text=True, timeout=30,
        )
        assert cli_pub.returncode == 2, f"{bad_mode}: expected exit 2, got {cli_pub.returncode} ({cli_pub.stdout})"
        assert json.loads(cli_pub.stdout)["error_code"] == "PR_VERIFICATION_FAILED"
        assert (cfg.state_dir / "active_claim.json").exists(), f"{bad_mode}: claim must be retained"
        assert not (cfg.state_dir / "coverage.json").exists(), f"{bad_mode}: coverage must not advance"


def test_f02_completion_persistence_interruption_and_truthful_replay(tmp_path, monkeypatch):
    """F02: Injected failures at coverage write, claim removal, and receipt write must never fabricate completion or overwrite newer runs."""
    job = _load_job_module()

    # 1. Real publication: inject failure at coverage.json write, claim unlink, and publication_receipt.json write
    for fault_target in ("coverage.json", "active_claim.json", "publication_receipt.json"):
        sub = tmp_path / f"pub_fault_{fault_target.replace('.', '_')}"
        remote, clone, _ = _init_fixture_remote_and_clone(sub)
        cnt_file = sub / "agy_cnt.txt"
        fake_agy = _standard_fake_agy(sub / "fake_agy.py", sub / "rec.json", cnt_file)
        gh_state = sub / "gh_state.json"
        fake_gh = _write_fake_gh(sub / "fake_gh.py", gh_state, remote_repo=remote)
        cfg = _make_config(job, sub, repo=clone, agy_exe=fake_agy)
        cfg.github_repo = "example/grep_alpha"
        cfg.gh_executable = fake_gh

        prep = job.prepare(cfg, days=7)
        run_id = prep["run_id"]
        job.extract(cfg, run_id)
        job.finalize(cfg, run_id)

        fired = {"hit": False}
        orig_write_json = job.atomic_write_json
        orig_unlink = Path.unlink

        def _fail_write(path: Path, payload, mode: int = 0o600):
            if not fired["hit"] and path.name == fault_target:
                fired["hit"] = True
                raise OSError(f"injected write failure on {fault_target}")
            return orig_write_json(path, payload, mode=mode)

        def _fail_unlink(self: Path, *args, **kwargs):
            if not fired["hit"] and self.name == fault_target:
                fired["hit"] = True
                raise OSError(f"injected unlink failure on {fault_target}")
            return orig_unlink(self, *args, **kwargs)

        with monkeypatch.context() as mp:
            if fault_target == "active_claim.json":
                mp.setattr(Path, "unlink", _fail_unlink)
            else:
                mp.setattr(job, "atomic_write_json", _fail_write)
            with pytest.raises((OSError, job.WatchlistJobError)):
                job.publish(cfg, run_id)

        assert fired["hit"] is True, f"Fault {fault_target} was not triggered"
        # Disk truth before retry: if coverage write failed, receipt must not falsely claim coverage_advanced=True
        if fault_target == "coverage.json":
            assert not (cfg.state_dir / "coverage.json").exists()
            assert (cfg.state_dir / "active_claim.json").exists()

        # Reenter publish cleanly -> must finish remaining bookkeeping truthfully with NO second extraction/commit/PR
        rec = job.publish(cfg, run_id)
        assert rec["status"] == "PUBLISHED"
        assert rec["coverage_advanced"] is True
        assert rec["claim_released"] is True
        assert (cfg.state_dir / "coverage.json").exists()
        cov = json.loads((cfg.state_dir / "coverage.json").read_text(encoding="utf-8"))
        assert cov["last_run_id"] == run_id
        assert cov["last_covered_until"] == prep["window_end"]
        assert not (cfg.state_dir / "active_claim.json").exists()
        assert int(cnt_file.read_text()) == 1
        assert len(json.loads(gh_state.read_text(encoding="utf-8"))["prs"]) == 1

    # 2. Old-run receipt replay MUST NOT overwrite newer coverage or delete a newer run's active claim
    sub_old = tmp_path / "old_replay_safety"
    remote_o, clone_o, _ = _init_fixture_remote_and_clone(sub_old)
    fake_agy_o = _standard_fake_agy(sub_old / "fake_agy.py", sub_old / "rec.json", sub_old / "cnt.txt")
    gh_state_o = sub_old / "gh_state.json"
    fake_gh_o = _write_fake_gh(sub_old / "fake_gh.py", gh_state_o, remote_repo=remote_o)
    t1 = datetime.datetime(2026, 11, 23, 12, 0, 0, tzinfo=datetime.timezone.utc)
    cfg_o = _make_config(job, sub_old, repo=clone_o, agy_exe=fake_agy_o, now=t1)
    cfg_o.github_repo = "example/grep_alpha"
    cfg_o.gh_executable = fake_gh_o

    r_old = job.prepare(cfg_o, days=7)["run_id"]
    job.extract(cfg_o, r_old)
    job.finalize(cfg_o, r_old)
    pub_old = job.publish(cfg_o, r_old)
    assert pub_old["status"] == "PUBLISHED"

    # Simulate a newer run holding newer coverage and active_claim.json
    t2 = datetime.datetime(2026, 11, 30, 12, 0, 0, tzinfo=datetime.timezone.utc)
    newer_cov = {"last_covered_until": t2.isoformat(), "last_run_id": "newer-run-999", "outcome": "PUBLISHED"}
    newer_claim = {"run_id": "newer-run-999", "created_at": t2.isoformat(), "boot_id": job.get_boot_id()}
    job.atomic_write_json(cfg_o.state_dir / "coverage.json", newer_cov)
    job.atomic_write_json(cfg_o.state_dir / "active_claim.json", newer_claim)

    # Replaying old run MUST NOT overwrite newer coverage or delete newer claim!
    with pytest.raises(job.WatchlistJobError) as exc_newer:
        job.publish(cfg_o, r_old)
    assert exc_newer.value.code == "NO_MATCHING_ACTIVE_CLAIM"
    assert json.loads((cfg_o.state_dir / "coverage.json").read_text(encoding="utf-8")) == newer_cov
    assert json.loads((cfg_o.state_dir / "active_claim.json").read_text(encoding="utf-8")) == newer_claim

    # 3. NO_CHANGE completion fault injection at coverage write, claim removal, and result.json write
    for nc_fault in ("coverage.json", "active_claim.json", "result.json"):
        sub_nc = tmp_path / f"nc_fault_{nc_fault.replace('.', '_')}"
        _, clone_nc, _ = _init_fixture_remote_and_clone(sub_nc)
        cfg_nc = _make_config(job, sub_nc, repo=clone_nc, videos=[])
        prep_nc = job.prepare(cfg_nc, days=7)
        r_nc = prep_nc["run_id"]

        fired_nc = {"hit": False}
        orig_wj = job.atomic_write_json
        orig_ul = Path.unlink

        def _fail_nc_wj(path: Path, payload, mode: int = 0o600):
            if not fired_nc["hit"] and path.name == nc_fault:
                fired_nc["hit"] = True
                raise OSError(f"injected NO_CHANGE write failure on {nc_fault}")
            return orig_wj(path, payload, mode=mode)

        def _fail_nc_ul(self: Path, *args, **kwargs):
            if not fired_nc["hit"] and self.name == nc_fault:
                fired_nc["hit"] = True
                raise OSError(f"injected NO_CHANGE unlink failure on {nc_fault}")
            return orig_ul(self, *args, **kwargs)

        with monkeypatch.context() as mp:
            if nc_fault == "active_claim.json":
                mp.setattr(Path, "unlink", _fail_nc_ul)
            else:
                mp.setattr(job, "atomic_write_json", _fail_nc_wj)
            with pytest.raises((OSError, job.WatchlistJobError)):
                job.finalize(cfg_nc, r_nc)
        assert fired_nc["hit"] is True

        # Reenter finalize -> finishes truthfully on disk with exact coverage & claim release
        fin_nc = job.finalize(cfg_nc, r_nc)
        assert fin_nc["status"] == "NO_CHANGE"
        assert fin_nc["coverage_advanced"] is True
        assert fin_nc["claim_released"] is True
        assert not (cfg_nc.state_dir / "active_claim.json").exists()
        cov_nc = json.loads((cfg_nc.state_dir / "coverage.json").read_text(encoding="utf-8"))
        assert cov_nc["last_run_id"] == r_nc and cov_nc["last_covered_until"] == prep_nc["window_end"]


def test_f03_git_commit_transition_interruption_recovery_and_conflict_refusal(tmp_path, monkeypatch):
    """F03: Recover exact run-owned commit after COMMITTED state write interruption; refuse conflicting branch/HEAD/staged state."""
    job = _load_job_module()

    # 1. Local git commit succeeds, then writing COMMITTED publication_state.json fails -> retry recovers SAME commit!
    sub_rec = tmp_path / "post_commit_interrupt"
    remote, clone, base_commit = _init_fixture_remote_and_clone(sub_rec)
    cnt_file = sub_rec / "agy_cnt.txt"
    fake_agy = _standard_fake_agy(sub_rec / "fake_agy.py", sub_rec / "rec.json", cnt_file)
    gh_state = sub_rec / "gh_state.json"
    fake_gh = _write_fake_gh(sub_rec / "fake_gh.py", gh_state, remote_repo=remote)
    cfg = _make_config(job, sub_rec, repo=clone, agy_exe=fake_agy)
    cfg.github_repo = "example/grep_alpha"
    cfg.gh_executable = fake_gh

    run_id = job.prepare(cfg, days=7)["run_id"]
    job.extract(cfg, run_id)
    job.finalize(cfg, run_id)

    orig_write_json = job.atomic_write_json
    fired = {"hit": False}

    def _fail_committed_state(path: Path, payload, mode: int = 0o600):
        if not fired["hit"] and path.name == "publication_state.json" and isinstance(payload, dict) and payload.get("status") == "COMMITTED":
            fired["hit"] = True
            raise OSError("simulated crash right after git commit before COMMITTED state write")
        return orig_write_json(path, payload, mode=mode)

    with monkeypatch.context() as mp:
        mp.setattr(job, "atomic_write_json", _fail_committed_state)
        with pytest.raises((OSError, job.WatchlistJobError)):
            job.publish(cfg, run_id)
    assert fired["hit"] is True

    run_dir = cfg.state_dir / "runs" / run_id
    wt = Path(json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["worktree_path"])
    committed_sha = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    assert committed_sha != base_commit

    # Same-run retry MUST recover the exact verified commit without WORKTREE_HEAD_DRIFT, second commit, or re-extraction!
    rec = job.publish(cfg, run_id)
    assert rec["status"] == "PUBLISHED"
    assert rec["commit_sha"] == committed_sha
    assert int(cnt_file.read_text()) == 1
    remote_sha = subprocess.run(
        ["git", "-C", str(remote), "rev-parse", f"refs/heads/automated/watchlist-refresh-{run_id}"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert remote_sha == committed_sha
    assert len(json.loads(gh_state.read_text(encoding="utf-8"))["prs"]) == 1

    # 2. Contrasting conflicting branch/commit with wrong commit message MUST be refused (never adopted!)
    sub_bad = tmp_path / "conflict_commit"
    remote_b, clone_b, _ = _init_fixture_remote_and_clone(sub_bad)
    fake_agy_b = _standard_fake_agy(sub_bad / "fake_agy.py", sub_bad / "rec.json", sub_bad / "cnt.txt")
    fake_gh_b = _write_fake_gh(sub_bad / "fake_gh.py", sub_bad / "gh_state.json", remote_repo=remote_b)
    cfg_b = _make_config(job, sub_bad, repo=clone_b, agy_exe=fake_agy_b)
    cfg_b.github_repo = "example/grep_alpha"
    cfg_b.gh_executable = fake_gh_b

    run_b = job.prepare(cfg_b, days=7)["run_id"]
    job.extract(cfg_b, run_b)
    job.finalize(cfg_b, run_b)
    wt_b = Path(json.loads((cfg_b.state_dir / "runs" / run_b / "run.json").read_text(encoding="utf-8"))["worktree_path"])
    # Create an unrelated branch and rogue commit manually before publish
    subprocess.run(["git", "-C", str(wt_b), "checkout", "-qb", f"automated/watchlist-refresh-{run_b}"], check=True)
    subprocess.run(["git", "-C", str(wt_b), "add", "FlipCharts/watchlist.yaml", "grep_alpha/watchlists/IDB_top_50.yaml"], check=True)
    subprocess.run(["git", "-C", str(wt_b), "commit", "-qm", "rogue unrelated commit"], check=True)
    with pytest.raises(job.WatchlistJobError) as exc_bad:
        job.publish(cfg_b, run_b)
    assert exc_bad.value.code in ("WORKTREE_HEAD_DRIFT", "COMMIT_VERIFICATION_FAILED")
    assert (cfg_b.state_dir / "active_claim.json").exists()
    assert not (cfg_b.state_dir / "coverage.json").exists()

    # 3. Actual git commit failure after branch+staging -> same-run retry recovers run-owned staging & commits once!
    sub_cf = tmp_path / "commit_fail_recover"
    remote_cf, clone_cf, _ = _init_fixture_remote_and_clone(sub_cf)
    cnt_cf = sub_cf / "agy_cnt.txt"
    fake_agy_cf = _standard_fake_agy(sub_cf / "fake_agy.py", sub_cf / "rec.json", cnt_cf)
    gh_state_cf = sub_cf / "gh_state.json"
    fake_gh_cf = _write_fake_gh(sub_cf / "fake_gh.py", gh_state_cf, remote_repo=remote_cf)
    cfg_cf = _make_config(job, sub_cf, repo=clone_cf, agy_exe=fake_agy_cf)
    cfg_cf.github_repo = "example/grep_alpha"
    cfg_cf.gh_executable = fake_gh_cf

    run_cf = job.prepare(cfg_cf, days=7)["run_id"]
    job.extract(cfg_cf, run_cf)
    job.finalize(cfg_cf, run_cf)

    orig_run_git = job._run_git
    commit_failed = {"hit": False}

    def _fail_commit_once(repo_or_wt: Path, args, *, check: bool = True):
        if not commit_failed["hit"] and "commit" in args:
            commit_failed["hit"] = True
            raise job.WatchlistJobError("GIT_COMMAND_FAILED", "simulated git commit failure")
        return orig_run_git(repo_or_wt, args, check=check)

    with monkeypatch.context() as mp:
        mp.setattr(job, "_run_git", _fail_commit_once)
        with pytest.raises(job.WatchlistJobError) as exc_cf:
            job.publish(cfg_cf, run_cf)
    assert exc_cf.value.code == "GIT_COMMAND_FAILED"
    assert commit_failed["hit"] is True

    # Retry succeeds by recovering run-owned PREPARING_COMMIT branch & staging!
    rec_cf = job.publish(cfg_cf, run_cf)
    assert rec_cf["status"] == "PUBLISHED"
    assert int(cnt_cf.read_text()) == 1
    assert len(json.loads(gh_state_cf.read_text(encoding="utf-8"))["prs"]) == 1


def test_f04_rendered_hermes_prompt_drives_empty_noop_canary_and_g4_flows(tmp_path):
    """F04: Parse and execute actual commands from rendered hermes_weekly_prompt.md across empty, no-op, canary, and G4 flows."""
    import re
    import shlex

    job = _load_job_module()
    template = ROOT / "update_pipeline/hermes_weekly_prompt.md"

    def _extract_prompt_commands(rendered: str) -> Dict[str, str]:
        cmds: Dict[str, str] = {}
        for block in re.findall(r"```text\n(.*?)\n\s*```", rendered, flags=re.DOTALL):
            line = block.strip()
            for stage in ("extract", "finalize", "publish"):
                if f" {stage} --run-id " in line:
                    cmds[stage] = line
        return cmds

    def _run_rendered_cmd(cmd_template: str, run_id: str, extra_args: List[str]) -> Tuple[int, Dict[str, Any]]:
        argv = shlex.split(cmd_template.replace("<RUN_ID>", run_id))
        # Insert extra test-boundary flags (e.g., --gh-executable) right before the subcommand
        for stage in ("extract", "finalize", "publish"):
            if stage in argv:
                idx = argv.index(stage)
                argv = argv[:idx] + extra_args + argv[idx:]
                break
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        return proc.returncode, json.loads(proc.stdout)

    # 1. Complete-empty (NO_CHANGE) under canary prompt: prompt MUST NOT contradict itself; finalize completes accounting!
    sub_e = tmp_path / "f04_empty"
    remote_e, clone_e, _ = _init_fixture_remote_and_clone(sub_e)
    marker_e = sub_e / "agy_ran.txt"
    fake_agy_e = _write_fake_agy(sub_e / "fake_agy.py", f"from pathlib import Path; Path({str(marker_e)!r}).write_text('RAN')")
    gh_state_e = sub_e / "gh_state.json"
    fake_gh_e = _write_fake_gh(sub_e / "fake_gh.py", gh_state_e, remote_repo=remote_e)
    cfg_e = _make_config(job, sub_e, repo=clone_e, agy_exe=fake_agy_e, videos=[])
    cfg_e.github_repo = "example/grep_alpha"
    cfg_e.gh_executable = fake_gh_e

    rendered_canary_e = job.render_hermes_weekly_prompt(
        template,
        ROOT,
        python_executable=Path(sys.executable),
        controller_path=ROOT / "update_pipeline/watchlist_job.py",
        code_root=ROOT,
        data_repo=clone_e,
        state_dir=cfg_e.state_dir,
        tmp_dir=cfg_e.tmp_dir,
        agy_executable=fake_agy_e,
        github_repo="example/grep_alpha",
        publish_authorized=False,
    )
    cmds_e = _extract_prompt_commands(rendered_canary_e)
    assert "extract" in cmds_e and "finalize" in cmds_e and "publish" not in cmds_e

    prep_e = job.prepare(cfg_e, days=7)
    assert prep_e["status"] == "NO_CHANGE"
    # Following rendered prompt: skip extract on NO_CHANGE, invoke rendered finalize directly!
    rc_e, fin_e = _run_rendered_cmd(cmds_e["finalize"], prep_e["run_id"], [])
    assert rc_e == 0
    assert fin_e["status"] == "NO_CHANGE"
    assert fin_e["coverage_advanced"] is True
    assert fin_e["claim_released"] is True
    assert not marker_e.exists()
    assert not (cfg_e.state_dir / "active_claim.json").exists()
    assert (cfg_e.state_dir / "coverage.json").exists()
    assert not gh_state_e.exists()

    # 2. Nonempty normal canary (publish_authorized=False): extract -> finalize; retains claim/candidates, NO coverage advance!
    sub_c = tmp_path / "f04_canary"
    remote_c, clone_c, _ = _init_fixture_remote_and_clone(sub_c)
    fake_agy_c = _standard_fake_agy(sub_c / "fake_agy.py", sub_c / "rec.json", sub_c / "cnt.txt")
    cfg_c = _make_config(job, sub_c, repo=clone_c, agy_exe=fake_agy_c)
    cfg_c.github_repo = "example/grep_alpha"

    rendered_canary_c = job.render_hermes_weekly_prompt(
        template,
        ROOT,
        python_executable=Path(sys.executable),
        controller_path=ROOT / "update_pipeline/watchlist_job.py",
        code_root=ROOT,
        data_repo=clone_c,
        state_dir=cfg_c.state_dir,
        tmp_dir=cfg_c.tmp_dir,
        agy_executable=fake_agy_c,
        github_repo="example/grep_alpha",
        publish_authorized=False,
    )
    cmds_c = _extract_prompt_commands(rendered_canary_c)
    assert "publish" not in cmds_c

    prep_c = job.prepare(cfg_c, days=7)
    rc_ce, ext_c = _run_rendered_cmd(cmds_c["extract"], prep_c["run_id"], [])
    assert rc_ce == 0 and ext_c["status"] == "COMPLETED"
    rc_cf, fin_c = _run_rendered_cmd(cmds_c["finalize"], prep_c["run_id"], [])
    assert rc_cf == 0 and fin_c["status"] == "FINALIZED" and fin_c["changed"] is True
    assert (cfg_c.state_dir / "active_claim.json").exists()
    assert not (cfg_c.state_dir / "coverage.json").exists()

    # 3. Nonempty authorized G4 (publish_authorized=True): extract -> finalize -> publish from rendered commands!
    sub_g = tmp_path / "f04_g4"
    remote_g, clone_g, _ = _init_fixture_remote_and_clone(sub_g)
    fake_agy_g = _standard_fake_agy(sub_g / "fake_agy.py", sub_g / "rec.json", sub_g / "cnt.txt")
    gh_state_g = sub_g / "gh_state.json"
    fake_gh_g = _write_fake_gh(sub_g / "fake_gh.py", gh_state_g, remote_repo=remote_g)
    cfg_g = _make_config(job, sub_g, repo=clone_g, agy_exe=fake_agy_g)
    cfg_g.github_repo = "example/grep_alpha"
    cfg_g.gh_executable = fake_gh_g

    rendered_g4 = job.render_hermes_weekly_prompt(
        template,
        ROOT,
        python_executable=Path(sys.executable),
        controller_path=ROOT / "update_pipeline/watchlist_job.py",
        code_root=ROOT,
        data_repo=clone_g,
        state_dir=cfg_g.state_dir,
        tmp_dir=cfg_g.tmp_dir,
        agy_executable=fake_agy_g,
        github_repo="example/grep_alpha",
        publish_authorized=True,
    )
    cmds_g = _extract_prompt_commands(rendered_g4)
    assert {"extract", "finalize", "publish"} <= set(cmds_g)

    prep_g = job.prepare(cfg_g, days=7)
    rc_ge, ext_g = _run_rendered_cmd(cmds_g["extract"], prep_g["run_id"], [])
    assert rc_ge == 0 and ext_g["status"] == "COMPLETED"
    rc_gf, fin_g = _run_rendered_cmd(cmds_g["finalize"], prep_g["run_id"], [])
    assert rc_gf == 0 and fin_g["status"] == "FINALIZED"
    rc_gp, pub_g = _run_rendered_cmd(cmds_g["publish"], prep_g["run_id"], ["--gh-executable", str(fake_gh_g)])
    assert rc_gp == 0 and pub_g["status"] == "PUBLISHED"
    assert pub_g["coverage_advanced"] is True and pub_g["claim_released"] is True
    assert not (cfg_g.state_dir / "active_claim.json").exists()
    assert (cfg_g.state_dir / "coverage.json").exists()

    # 4. Nonempty semantic NO_OP under G4 prompt: extract -> finalize completes accounting; NO publish invoked!
    sub_n = tmp_path / "f04_noop"
    flip_raw = "# keep\n- symbol: AAPL\n  status: trimmed\n  thesis: '2026-08-01:Strong iPhone demand breakout'\n  tags: Big_Tech\n  date: '2026-08-01'\n  added: '2026-07-23'\n"
    ga_raw = "name: ibd top 50\nupdated: '2026-08-01'\ntickers:\n- symbol: AAPL\n  status: trimmed\n  thesis: '2026-08-01:Strong iPhone demand breakout'\n  tags: Big_Tech\n  date: '2026-08-01'\n  added: '2026-07-23'\n"
    remote_n, clone_n, _ = _init_fixture_remote_and_clone(sub_n, flip_text=flip_raw, ga_text=ga_raw)
    fake_agy_n = _write_fake_agy(
        sub_n / "fake_agy_noop.py",
        """
        import json, re, sys
        from pathlib import Path
        prompt = sys.argv[sys.argv.index("--print") + 1]
        run_id = re.search(r"\\*\\*Run ID:\\*\\* `([^`]+)`", prompt).group(1)
        manifest = json.loads(Path(re.search(r"\\*\\*Manifest Path:\\*\\* `([^`]+)`", prompt).group(1)).read_text())
        vid = manifest["videos"][0]["video_id"]
        print(json.dumps({
            "status": "SUCCESS",
            "structured_output": {
                "run_id": run_id,
                "videos_reviewed": [vid],
                "tickers": [{
                    "symbol": "AAPL",
                    "tags": ["Big_Tech"],
                    "thesis": "Strong iPhone demand breakout",
                    "evidence": [{"video_id": vid, "quote": "AAPL broke out on strong iPhone demand"}],
                }],
            },
        }))
        """,
    )
    gh_state_n = sub_n / "gh_state.json"
    fake_gh_n = _write_fake_gh(sub_n / "fake_gh.py", gh_state_n, remote_repo=remote_n)
    cfg_n = _make_config(job, sub_n, repo=clone_n, agy_exe=fake_agy_n)
    cfg_n.github_repo = "example/grep_alpha"
    cfg_n.gh_executable = fake_gh_n

    rendered_g4_n = job.render_hermes_weekly_prompt(
        template,
        ROOT,
        python_executable=Path(sys.executable),
        controller_path=ROOT / "update_pipeline/watchlist_job.py",
        code_root=ROOT,
        data_repo=clone_n,
        state_dir=cfg_n.state_dir,
        tmp_dir=cfg_n.tmp_dir,
        agy_executable=fake_agy_n,
        github_repo="example/grep_alpha",
        publish_authorized=True,
    )
    cmds_n = _extract_prompt_commands(rendered_g4_n)
    prep_n = job.prepare(cfg_n, days=7)
    rc_ne, ext_n = _run_rendered_cmd(cmds_n["extract"], prep_n["run_id"], [])
    assert rc_ne == 0 and ext_n["status"] == "COMPLETED"
    rc_nf, fin_n = _run_rendered_cmd(cmds_n["finalize"], prep_n["run_id"], [])
    assert rc_nf == 0 and fin_n["status"] == "NO_OP" and fin_n["changed"] is False
    assert fin_n["coverage_advanced"] is True and fin_n["claim_released"] is True
    assert not (cfg_n.state_dir / "active_claim.json").exists()
    assert (cfg_n.state_dir / "coverage.json").exists()
    assert not gh_state_n.exists()


def test_upcoming_broadcast_deferred_and_reentered_via_real_fetch_path(tmp_path, monkeypatch):
    """Mixed batch defers positive upcoming broadcast, fails closed on ordinary errors, and re-enters after airing."""
    from types import SimpleNamespace
    from youtube_transcript_api._errors import VideoUnplayable

    job = _load_job_module()
    fetch_mod = job._load_s1_module(ROOT, "update_pipeline/scripts/fetch_transcripts.py", "fetch_transcripts")

    t1 = datetime.datetime(2026, 12, 1, 18, 0, 0, tzinfo=datetime.timezone.utc)
    completed_vid = _sample_video(t1, video_id="comp1111111")
    upcoming_vid = {
        "video_id": "ImEbI3588eM",
        "title": "Stock Market Today: Live Preview",
        "published": (t1 - datetime.timedelta(hours=2)).isoformat(),
        "link": "https://www.youtube.com/watch?v=ImEbI3588eM",
    }

    # 1. Mixed batch with real default fetch_mod.get_transcript_text (only YouTubeTranscriptApi mocked)
    class MixedApi:
        def fetch(self, video_id):
            if video_id == "ImEbI3588eM":
                raise VideoUnplayable(video_id, "This live event will begin in 119 minutes.", [])
            if video_id == "comp1111111":
                return [SimpleNamespace(text="AAPL broke out on strong demand.")]
            raise RuntimeError("unexpected")

    monkeypatch.setattr(fetch_mod, "YouTubeTranscriptApi", MixedApi)

    cfg1 = _make_config(job, tmp_path, videos=[completed_vid, upcoming_vid], now=t1)
    cfg1.fetch_caption = None  # Force real default fetch_mod.get_transcript_text!
    prep1 = job.prepare(cfg1, days=8)
    assert prep1["status"] == "PREPARED"
    assert prep1["video_count"] == 1

    run1_dir = cfg1.state_dir / "runs" / prep1["run_id"]
    manifest1 = json.loads((run1_dir / "inputs/manifest.json").read_text(encoding="utf-8"))
    assert [v["video_id"] for v in manifest1["videos"]] == ["comp1111111"]
    deferred_ev = json.loads((run1_dir / "evidence/deferred_upcoming.json").read_text(encoding="utf-8"))
    assert len(deferred_ev["deferred_videos"]) == 1
    assert deferred_ev["deferred_videos"][0]["video_id"] == "ImEbI3588eM"
    assert deferred_ev["deferred_videos"][0]["deferral_reason"] == "UPCOMING_LIVE_EVENT"
    # Durable deferred_upcoming.json is NOT mutated until terminal accounting
    assert not (cfg1.state_dir / "deferred_upcoming.json").exists()

    # Run upcoming-only batch on a fresh state dir -> NO_CHANGE -> finalize persists durable deferral
    sub2 = tmp_path / "upcoming_only"
    cfg2 = _make_config(job, sub2, videos=[upcoming_vid], now=t1)
    cfg2.fetch_caption = None
    prep2 = job.prepare(cfg2, days=8)
    assert prep2["status"] == "NO_CHANGE"
    assert prep2["video_count"] == 0
    fin2 = job.finalize(cfg2, prep2["run_id"])
    assert fin2["status"] == "NO_CHANGE"
    assert fin2["coverage_advanced"] is True
    assert fin2["claim_released"] is True
    durable_path = cfg2.state_dir / "deferred_upcoming.json"
    assert durable_path.exists()
    durable = json.loads(durable_path.read_text(encoding="utf-8"))
    assert [v["video_id"] for v in durable["videos"]] == ["ImEbI3588eM"]
    assert durable["videos"][0]["published"] == upcoming_vid["published"]

    # 2. Failed run preserves existing deferred_upcoming.json and still raises PARTIAL_CAPTION_FAILURE
    t2 = t1 + datetime.timedelta(days=5)  # Outside 1-day coverage overlap!
    class GenericFailApi:
        def fetch(self, video_id):
            raise VideoUnplayable(video_id, "Video is private", [])

    monkeypatch.setattr(fetch_mod, "YouTubeTranscriptApi", GenericFailApi)
    cfg3 = _make_config(job, sub2, repo=sub2 / "repo", videos=[], now=t2)
    cfg3.fetch_caption = None
    with pytest.raises(job.WatchlistJobError) as exc_info:
        job.prepare(cfg3)
    assert exc_info.value.code == "PARTIAL_CAPTION_FAILURE"
    assert exc_info.value.details["omitted_video_ids"] == ["ImEbI3588eM"]
    # Durable deferral preserved untouched on failed run
    assert [v["video_id"] for v in json.loads(durable_path.read_text(encoding="utf-8"))["videos"]] == ["ImEbI3588eM"]

    # 3. Re-entry from durable deferred_upcoming.json even when absent from next RSS feed and outside overlap
    class AiredApi:
        def fetch(self, video_id):
            if video_id == "ImEbI3588eM":
                return [SimpleNamespace(text="NVDA surged on AI chip demand.")]
            raise RuntimeError("unexpected")

    monkeypatch.setattr(fetch_mod, "YouTubeTranscriptApi", AiredApi)
    cfg4 = _make_config(job, sub2, repo=sub2 / "repo", videos=[], now=t2)
    cfg4.fetch_caption = None
    prep4 = job.prepare(cfg4)
    assert prep4["status"] == "PREPARED"
    assert prep4["video_count"] == 1
    manifest4 = json.loads((cfg4.state_dir / "runs" / prep4["run_id"] / "inputs/manifest.json").read_text(encoding="utf-8"))
    assert [v["video_id"] for v in manifest4["videos"]] == ["ImEbI3588eM"]
    # Original published timestamp preserved truthfully (never falsified)
    assert manifest4["videos"][0]["published"] == upcoming_vid["published"]

    # 4. Corrupt deferred_upcoming.json refuses (never silently resets)
    sub_corrupt = tmp_path / "corrupt_deferred"
    cfg_c = _make_config(job, sub_corrupt, videos=[], now=t1)
    cfg_c.state_dir.mkdir(parents=True, exist_ok=True)
    (cfg_c.state_dir / "deferred_upcoming.json").write_text('{"version": 99, "videos": "bad"}', encoding="utf-8")
    with pytest.raises(job.WatchlistJobError) as exc_c:
        job.prepare(cfg_c, days=8)
    assert exc_c.value.code == "CORRUPT_DEFERRED_UPCOMING_STATE"


def test_upcoming_durability_on_partial_failure_and_finalize_replay(tmp_path, monkeypatch):
    """Durability defects: (1) new upcoming persists on partial failure; (2) finalize replay recovers failed queue write."""
    from youtube_transcript_api._errors import VideoUnplayable

    job = _load_job_module()
    fetch_mod = job._load_s1_module(ROOT, "update_pipeline/scripts/fetch_transcripts.py", "fetch_transcripts")

    t1 = datetime.datetime(2026, 12, 1, 18, 0, 0, tzinfo=datetime.timezone.utc)
    upcoming_vid = {
        "video_id": "ImEbI3588eM",
        "title": "Stock Market Today: Live Preview",
        "published": (t1 - datetime.timedelta(hours=2)).isoformat(),
        "link": "https://www.youtube.com/watch?v=ImEbI3588eM",
    }
    bad_vid = _sample_video(t1, video_id="bad11111111")

    # Defect 1: Fresh mixed [upcoming, generic completed-caption failure] hits PARTIAL_CAPTION_FAILURE
    # but MUST durably persist the newly discovered positive-upcoming video without advancing coverage.
    class MixedFailApi:
        def fetch(self, video_id):
            if video_id == "ImEbI3588eM":
                raise VideoUnplayable(video_id, "This live event will begin in 119 minutes.", [])
            raise VideoUnplayable(video_id, "Video unavailable", [])

    monkeypatch.setattr(fetch_mod, "YouTubeTranscriptApi", MixedFailApi)
    sub1 = tmp_path / "defect1"
    cfg1 = _make_config(job, sub1, videos=[upcoming_vid, bad_vid], now=t1)
    cfg1.fetch_caption = None
    with pytest.raises(job.WatchlistJobError) as exc1:
        job.prepare(cfg1, days=8)
    assert exc1.value.code == "PARTIAL_CAPTION_FAILURE"
    assert exc1.value.details["omitted_video_ids"] == ["bad11111111"]
    assert not (cfg1.state_dir / "active_claim.json").exists()
    assert not (cfg1.state_dir / "coverage.json").exists()
    d1_path = cfg1.state_dir / "deferred_upcoming.json"
    assert d1_path.exists(), "New upcoming video must be durably persisted on partial failure"
    assert [v["video_id"] for v in json.loads(d1_path.read_text(encoding="utf-8"))["videos"]] == ["ImEbI3588eM"]

    # Defect 2: Upcoming-only prepare -> NO_CHANGE; injected OSError on deferred_upcoming.json during finalize;
    # restored normal writer + replayed finalize MUST recover and persist deferred_upcoming.json.
    class UpcomingOnlyApi:
        def fetch(self, video_id):
            if video_id == "ImEbI3588eM":
                raise VideoUnplayable(video_id, "This live event will begin in 119 minutes.", [])
            raise RuntimeError("unexpected")

    monkeypatch.setattr(fetch_mod, "YouTubeTranscriptApi", UpcomingOnlyApi)
    sub2 = tmp_path / "defect2"
    cfg2 = _make_config(job, sub2, videos=[upcoming_vid], now=t1)
    cfg2.fetch_caption = None
    prep2 = job.prepare(cfg2, days=8)
    assert prep2["status"] == "NO_CHANGE"

    real_atomic_write_json = job.atomic_write_json

    def failing_deferred_write(path, payload, mode=0o600):
        if Path(path).name == "deferred_upcoming.json":
            raise OSError("injected deferred_upcoming write failure")
        return real_atomic_write_json(path, payload, mode=mode)

    monkeypatch.setattr(job, "atomic_write_json", failing_deferred_write)
    with pytest.raises(OSError):
        job.finalize(cfg2, prep2["run_id"])
    assert (cfg2.state_dir / "coverage.json").exists()
    assert not (cfg2.state_dir / "deferred_upcoming.json").exists()

    # Restore normal writer and replay finalize -> must persist deferred_upcoming.json!
    monkeypatch.setattr(job, "atomic_write_json", real_atomic_write_json)
    fin2 = job.finalize(cfg2, prep2["run_id"])
    assert fin2["status"] == "NO_CHANGE"
    assert fin2["claim_released"] is True
    d2_path = cfg2.state_dir / "deferred_upcoming.json"
    assert d2_path.exists(), "Replayed finalize must recover missing deferred_upcoming.json"
    assert [v["video_id"] for v in json.loads(d2_path.read_text(encoding="utf-8"))["videos"]] == ["ImEbI3588eM"]

    # Newer-run queue-preservation control: older run replay must not resurrect resolved items
    newer_run = {
        "run_id": "newer-run-2",
        "window_end": (t1 + datetime.timedelta(days=2)).isoformat(),
        "deferred_videos": [],
        "resolved_deferred_video_ids": ["ImEbI3588eM"],
    }
    job._ensure_coverage_advanced(cfg2.state_dir, newer_run, outcome="NO_CHANGE")
    assert json.loads(d2_path.read_text(encoding="utf-8"))["videos"] == []
    older_run = {
        "run_id": "older-run-1",
        "window_end": t1.isoformat(),
        "deferred_videos": [{**upcoming_vid, "deferred_at": t1.isoformat(), "source_run_id": "older-run-1"}],
        "resolved_deferred_video_ids": [],
    }
    job._ensure_coverage_advanced(cfg2.state_dir, older_run, outcome="NO_CHANGE")
    assert json.loads(d2_path.read_text(encoding="utf-8"))["videos"] == []
