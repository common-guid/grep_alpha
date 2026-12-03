#!/usr/bin/env python3
"""
Watchlist Refresh Controller (prepare -> extract -> finalize -> publish; CoS-only abandon).

Stdlib + PyYAML only. Reuses S1 fetcher, validator, and merger directly without duplicating policy.
Uses short fcntl.flock serialization plus durable immutable active-run/extraction claims,
a dedicated Linux PR_SET_CHILD_SUBREAPER supervisor subprocess for bounded extraction lifecycle safety,
and deterministic two-file allowlisted Git/GitHub PR publication with read-back verification.
"""

import argparse
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field
import datetime
import errno
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

import yaml

# --- Fixed S2 Runtime Contracts ---

AGY_MODEL = "gemini-4-hydrogen-medium"
AGY_EFFORT = "medium"
AGY_MODE = "plan"
AGY_OUTPUT_FORMAT = "json"
AGY_PRINT_TIMEOUT = "15m"
AGY_SETTINGS_JSON = '{"useG1Credits":false}'
DEFAULT_WATCHDOG_TIMEOUT_SEC = 16 * 60.0  # 16m controller watchdog > 15m CLI print-timeout
DEFAULT_REAP_TIMEOUT_SEC = 5.0
DEFAULT_LOCK_TIMEOUT_SEC = 5.0

MAX_COVERAGE_GAP_DAYS = 21
COVERAGE_OVERLAP_DAYS = 1

FLIPCHARTS_REL = "FlipCharts/watchlist.yaml"
GREP_ALPHA_REL = "grep_alpha/watchlists/IDB_top_50.yaml"
ALLOWED_PUBLISH_PATHS = (FLIPCHARTS_REL, GREP_ALPHA_REL)

PROMPT_TEMPLATE_REL = "update_pipeline/antigravity_extraction_prompt.md"
HERMES_PROMPT_TEMPLATE_REL = "update_pipeline/hermes_weekly_prompt.md"
TAXONOMY_REL = "available-tags.md"
TRACKED_CODE_ASSETS = (
    "update_pipeline/watchlist_job.py",
    PROMPT_TEMPLATE_REL,
    HERMES_PROMPT_TEMPLATE_REL,
    "update_pipeline/scripts/fetch_transcripts.py",
    "update_pipeline/scripts/run_agent_extraction.py",
    "update_pipeline/scripts/merge_watchlists.py",
    TAXONOMY_REL,
)

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
CONVERSATION_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
GITHUB_PR_PATH_RE = re.compile(r"^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[0-9]+$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_NAME_RE = re.compile(r"^automated/watchlist-refresh-[A-Za-z0-9_-]{1,80}$")
REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
PUBLISH_COMMIT_PREFIX = "[Automated] Weekly Watchlist Refresh - "
HEX_HASH_RE = re.compile(r"^[0-9a-f]{40,64}$")
SAFE_ENUM_RE = re.compile(r"^[A-Z0-9_]{1,64}$")

ALLOWED_OBSERVED_MODELS = frozenset({AGY_MODEL})
ALLOWED_OBSERVED_EFFORTS = frozenset({"low", "medium", "high"})

PR_SET_CHILD_SUBREAPER = 36
PR_GET_CHILD_SUBREAPER = 37

EXTRACTION_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["run_id", "videos_reviewed", "tickers"],
    "properties": {
        "run_id": {"type": "string", "minLength": 1},
        "videos_reviewed": {
            "type": "array",
            "uniqueItems": True,
            "items": {"type": "string", "pattern": "^[A-Za-z0-9_-]{11}$"},
        },
        "tickers": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["symbol", "tags", "thesis", "evidence"],
                "properties": {
                    "symbol": {"type": "string", "pattern": "^[A-Z]+(?:[.-][A-Z]+)?$"},
                    "tags": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 5,
                        "uniqueItems": True,
                        "items": {"type": "string", "minLength": 1},
                    },
                    "thesis": {"type": "string"},
                    "evidence": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["video_id", "quote"],
                            "properties": {
                                "video_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{11}$"},
                                "quote": {"type": "string", "minLength": 1},
                            },
                        },
                    },
                },
            },
        },
    },
}

ALLOWLISTED_RECEIPT_KEYS = frozenset({
    "status",
    "error_code",
    "run_id",
    "video_count",
    "ticker_count",
    "changed",
    "changed_files",
    "window_start",
    "window_end",
    "base_commit",
    "manifest_sha256",
    "extraction_sha256",
    "formatted_yaml_sha256",
    "prompt_sha256",
    "schema_sha256",
    "baseline_hashes",
    "candidate_hashes",
    "requested_model",
    "requested_effort",
    "observed_model",
    "observed_model_status",
    "observed_effort",
    "observed_effort_status",
    "conversation_id",
    "usage",
    "duration_sec",
    "child_exit_code",
    "denied_action_count",
    "quiescent",
    "reap_exhausted",
    "reused_receipt",
    "reused_result",
    "skipped_inference",
    "claim_released",
    "pending_pr_url",
    "omitted_video_ids",
    "executable_resolved_path",
    "executable_sha256",
    "run_dir",
    "extraction_path",
    "formatted_yaml_path",
    "result_path",
    "disposition_path",
    "published",
    "skipped_publication",
    "coverage_advanced",
    "branch_name",
    "commit_sha",
    "pr_number",
    "pr_url",
    "pr_state",
    "github_repo",
    "publication_receipt_path",
})


def _sanitize_github_pr_url(value: Any) -> Optional[str]:
    """Allow ONLY clean https://github.com/<owner>/<repo>/pull/<number> URLs with no query/fragment/creds."""
    if not isinstance(value, str):
        return None
    parts = urlsplit(value.strip())
    if (
        parts.scheme != "https"
        or parts.netloc != "github.com"
        or parts.username is not None
        or parts.password is not None
        or parts.query != ""
        or parts.fragment != ""
        or not GITHUB_PR_PATH_RE.fullmatch(parts.path)
    ):
        return None
    return f"https://github.com{parts.path}"


def _classify_observed_telemetry(envelope: Dict[str, Any]) -> Tuple[Optional[str], str, Optional[str], str]:
    """
    Strictly classify child-reported model/effort into fixed allowlisted values and static status enums.
    Never copies arbitrary or untrusted strings into receipts and never guesses from requested constants.
    """
    raw_model = envelope.get("model")
    if raw_model is None:
        obs_model, obs_model_status = None, "ABSENT"
    elif isinstance(raw_model, str) and raw_model in ALLOWED_OBSERVED_MODELS:
        obs_model, obs_model_status = raw_model, "MATCHED"
    else:
        obs_model, obs_model_status = None, "UNRECOGNIZED_OR_MISMATCH"

    raw_effort = envelope.get("effort")
    if raw_effort is None:
        obs_effort, obs_effort_status = None, "ABSENT"
    elif isinstance(raw_effort, str) and raw_effort in ALLOWED_OBSERVED_EFFORTS:
        obs_effort = raw_effort
        obs_effort_status = "MATCHED" if raw_effort == AGY_EFFORT else "MISMATCH"
    else:
        obs_effort, obs_effort_status = None, "UNRECOGNIZED"

    return obs_model, obs_model_status, obs_effort, obs_effort_status


class WatchlistJobError(RuntimeError):
    """Structured error carrying only safe redacted code/metadata."""

    def __init__(self, code: str, message: str = "", details: Optional[Dict[str, Any]] = None):
        self.code = code
        self.safe_message = message or code
        self.details = sanitize_receipt({"status": "ERROR", "error_code": code, **(details or {})})
        super().__init__(f"{code}: {self.safe_message}")


def sanitize_receipt(data: Dict[str, Any]) -> Dict[str, Any]:
    """Return a compact allowlisted receipt dictionary with zero untrusted string or secret leakage."""
    out: Dict[str, Any] = {}
    for key in ALLOWLISTED_RECEIPT_KEYS:
        if key not in data:
            continue
        val = data[key]
        if key == "usage":
            if isinstance(val, dict):
                out[key] = {
                    k: v
                    for k, v in val.items()
                    if k in ("input_tokens", "output_tokens", "total_tokens")
                    and isinstance(v, int)
                    and not isinstance(v, bool)
                    and v >= 0
                }
        elif key in ("baseline_hashes", "candidate_hashes"):
            if isinstance(val, dict):
                out[key] = {
                    str(k): str(v)
                    for k, v in val.items()
                    if k in ALLOWED_PUBLISH_PATHS and isinstance(v, str) and HEX_HASH_RE.fullmatch(v)
                }
        elif key == "changed_files":
            if isinstance(val, list):
                out[key] = [str(item) for item in val if item in ALLOWED_PUBLISH_PATHS]
        elif key == "omitted_video_ids":
            if isinstance(val, list):
                out[key] = [str(item) for item in val if isinstance(item, str) and VIDEO_ID_RE.fullmatch(item)]
        elif key == "conversation_id":
            out[key] = val if isinstance(val, str) and CONVERSATION_ID_RE.fullmatch(val) else None
        elif key == "observed_model":
            out[key] = val if isinstance(val, str) and val in ALLOWED_OBSERVED_MODELS else None
        elif key == "observed_effort":
            out[key] = val if isinstance(val, str) and val in ALLOWED_OBSERVED_EFFORTS else None
        elif key in ("pending_pr_url", "pr_url"):
            out[key] = _sanitize_github_pr_url(val)
        elif key in ("status", "error_code", "observed_model_status", "observed_effort_status", "pr_state"):
            out[key] = val if isinstance(val, str) and SAFE_ENUM_RE.fullmatch(val) else None
        elif key == "requested_model":
            out[key] = AGY_MODEL if val == AGY_MODEL else None
        elif key == "requested_effort":
            out[key] = AGY_EFFORT if val == AGY_EFFORT else None
        elif key == "branch_name":
            out[key] = val if isinstance(val, str) and BRANCH_NAME_RE.fullmatch(val) else None
        elif key == "github_repo":
            out[key] = val if isinstance(val, str) and GITHUB_REPO_RE.fullmatch(val) else None
        elif key in (
            "base_commit",
            "commit_sha",
            "manifest_sha256",
            "extraction_sha256",
            "formatted_yaml_sha256",
            "prompt_sha256",
            "schema_sha256",
            "executable_sha256",
        ):
            out[key] = val if isinstance(val, str) and HEX_HASH_RE.fullmatch(val) else None
        elif key == "run_id":
            out[key] = val if isinstance(val, str) and RUN_ID_RE.fullmatch(val) else None
        elif key in ("video_count", "ticker_count", "child_exit_code", "denied_action_count", "pr_number"):
            out[key] = val if (val is None or (isinstance(val, int) and not isinstance(val, bool))) else None
        elif key == "duration_sec":
            out[key] = float(val) if (isinstance(val, (int, float)) and not isinstance(val, bool)) else None
        elif key in (
            "changed",
            "quiescent",
            "reap_exhausted",
            "reused_receipt",
            "reused_result",
            "skipped_inference",
            "claim_released",
            "published",
            "skipped_publication",
            "coverage_advanced",
        ):
            out[key] = bool(val)
        else:
            out[key] = val
    return out


# --- S1 Module Reuse ---

_MODULE_CACHE: Dict[Tuple[str, str, str], Any] = {}


def _load_s1_module(
    code_root: Path,
    rel_path: str,
    name: str,
    *,
    expected_sha256: Optional[str] = None,
) -> Any:
    raw_path = code_root / rel_path
    full = check_safe_path(raw_path, code_root, must_exist=True)
    digest = sha256_file(raw_path, allowed_root=code_root)
    if expected_sha256 is not None and digest != expected_sha256:
        raise WatchlistJobError("CODE_OR_ASSET_DRIFT", f"Code drift detected before importing {rel_path}")
    key = (str(full), name, digest)
    cached = _MODULE_CACHE.get(key)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(f"_watchlist_s1_{name}", full)
    if spec is None or spec.loader is None:
        raise WatchlistJobError("S1_MODULE_LOAD_FAILED", f"Cannot load {rel_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _MODULE_CACHE[key] = mod
    return mod


# --- Path Safety, Hashing & Atomic Private I/O ---


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _reject_symlink_chain(path: Path, root: Optional[Path] = None) -> None:
    """Reject if path or any component between root and path is a symlink."""
    if path.is_symlink():
        raise WatchlistJobError("SYMLINK_REJECTED", f"Symlink rejected: {path.name}")
    if root is not None:
        root_resolved = root.resolve()
        # Walk raw lexical components under root
        cur = path
        checked = 0
        while checked < 128:
            if cur.is_symlink():
                raise WatchlistJobError("SYMLINK_REJECTED", f"Symlink component rejected: {cur.name}")
            if cur == root or cur.resolve() == root_resolved:
                break
            if cur.parent == cur:
                break
            cur = cur.parent
            checked += 1


def check_safe_path(path: Path, allowed_root: Path, *, must_exist: bool = True) -> Path:
    """Ensure path stays strictly within allowed_root with no symlinks or .. escapes."""
    if not isinstance(path, Path):
        path = Path(path)
    if not path.is_absolute():
        raise WatchlistJobError("RELATIVE_PATH_REJECTED", "Expected absolute path")
    if ".." in path.parts:
        raise WatchlistJobError("PATH_ESCAPE", "Parent traversal rejected")
    root_resolved = allowed_root.resolve()
    _reject_symlink_chain(path, root_resolved)
    resolved = path.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise WatchlistJobError("PATH_ESCAPE", "Path escapes allowed root")
    if must_exist:
        if not path.exists() or not path.is_file():
            raise WatchlistJobError("MISSING_REQUIRED_FILE", f"Missing file: {path.name}")
        _reject_symlink_chain(path, root_resolved)
    return resolved


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, allowed_root: Optional[Path] = None) -> str:
    if allowed_root is not None:
        check_safe_path(path, allowed_root, must_exist=True)
    else:
        if path.is_symlink():
            raise WatchlistJobError("SYMLINK_REJECTED", f"Symlink rejected: {path.name}")
        if not path.is_file():
            raise WatchlistJobError("MISSING_REQUIRED_FILE", f"Missing file: {path.name}")
    return sha256_bytes(path.read_bytes())


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, mode)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: Any, mode: int = 0o600) -> None:
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(path, raw, mode=mode)


def read_json_safe(path: Path, allowed_root: Path, error_code: str = "CORRUPT_JSON") -> Dict[str, Any]:
    check_safe_path(path, allowed_root, must_exist=True)
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise WatchlistJobError(error_code, f"Unreadable JSON: {path.name}") from exc
    if not isinstance(obj, dict):
        raise WatchlistJobError(error_code, f"Expected JSON object: {path.name}")
    return obj


def compute_code_identities(code_root: Path) -> Dict[str, str]:
    identities: Dict[str, str] = {}
    for rel in TRACKED_CODE_ASSETS:
        full = code_root / rel
        identities[rel] = sha256_file(full, allowed_root=code_root)
    return identities


def canonical_schema_json() -> str:
    return json.dumps(EXTRACTION_JSON_SCHEMA, sort_keys=True, separators=(",", ":"))


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise WatchlistJobError("INVALID_RUN_ID", "Run ID must match [A-Za-z0-9_-]{1,80}")
    return run_id


def verify_executable(executable: Optional[Path]) -> Tuple[Path, Path, str]:
    """
    Verify executable path (intentionally allowing valid symlink launchers),
    resolve target identity, and return (launcher_path, resolved_path, sha256_digest).
    """
    if executable is None:
        raise WatchlistJobError("MISSING_AGY_EXECUTABLE", "AGY executable path is required")
    exe = Path(executable)
    if not exe.is_absolute():
        raise WatchlistJobError("INVALID_AGY_EXECUTABLE", "AGY executable must be an absolute path")
    if not exe.exists() or not exe.is_file() or not os.access(exe, os.X_OK):
        raise WatchlistJobError("INVALID_AGY_EXECUTABLE", "AGY executable is missing or not executable")
    try:
        resolved = exe.resolve(strict=True)
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise WatchlistJobError("INVALID_AGY_EXECUTABLE", "Resolved AGY executable is not an executable file")
        digest = sha256_bytes(resolved.read_bytes())
    except WatchlistJobError:
        raise
    except OSError as exc:
        raise WatchlistJobError("INVALID_AGY_EXECUTABLE", "Cannot verify AGY executable identity") from exc
    return exe, resolved, digest


# --- Short Admission Lock (fcntl.flock) ---


@contextmanager
def state_lock(state_dir: Path, timeout_sec: float = DEFAULT_LOCK_TIMEOUT_SEC):
    """Short cross-process exclusive flock serializing state/claim/admission transitions."""
    ensure_private_dir(state_dir)
    lock_path = state_dir / "state.lock"
    if lock_path.is_symlink():
        raise WatchlistJobError("SYMLINK_REJECTED", "state.lock must not be a symlink")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        deadline = time.monotonic() + max(0.0, timeout_sec)
        acquired = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WatchlistJobError("LOCK_CONTENDED", "State lock is held by another process")
                time.sleep(0.01)
        yield lock_path
    finally:
        if "acquired" in locals() and acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


# --- Linux Kernel Identity & Subreaper Primitives ---


@dataclass(frozen=True)
class ProcStat:
    status: str  # "ALIVE", "ZOMBIE", "ABSENT", "UNREADABLE"
    state: Optional[str] = None
    ppid: Optional[int] = None
    pgid: Optional[int] = None
    start_time: Optional[int] = None
    error: Optional[str] = None


def enable_child_subreaper() -> bool:
    """Enable Linux PR_SET_CHILD_SUBREAPER and verify via PR_GET_CHILD_SUBREAPER."""
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        res = libc.prctl(ctypes.c_int(PR_SET_CHILD_SUBREAPER), ctypes.c_ulong(1), 0, 0, 0)
        if res != 0:
            return False
        flag = ctypes.c_int(0)
        res_get = libc.prctl(
            ctypes.c_int(PR_GET_CHILD_SUBREAPER),
            ctypes.byref(flag),
            0,
            0,
            0,
        )
        return res_get == 0 and flag.value == 1
    except Exception:
        return False


def get_boot_id(proc_root: Path = Path("/proc")) -> str:
    boot_path = proc_root / "sys" / "kernel" / "random" / "boot_id"
    try:
        val = boot_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise WatchlistJobError("UNREADABLE_BOOT_ID", "Cannot read kernel boot_id") from exc
    if not val:
        raise WatchlistJobError("UNREADABLE_BOOT_ID", "Empty kernel boot_id")
    return val


def read_proc_stat(pid: int, proc_root: Path = Path("/proc")) -> ProcStat:
    """
    Read /proc/<pid>/stat and strictly distinguish ABSENT from UNREADABLE/ALIVE/ZOMBIE.
    Never treats PermissionError or unreadable kernel state as ABSENT.
    """
    if not isinstance(pid, int) or pid <= 0:
        return ProcStat(status="UNREADABLE", error="invalid_pid")
    stat_path = proc_root / str(pid) / "stat"
    try:
        content = stat_path.read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        # Double-check kernel existence via kill(pid, 0) to guard against hidepid or race
        try:
            os.kill(pid, 0)
            return ProcStat(status="UNREADABLE", error="stat_missing_but_pid_exists")
        except ProcessLookupError:
            return ProcStat(status="ABSENT")
        except PermissionError:
            return ProcStat(status="UNREADABLE", error="kill_eperm")
        except OSError as exc:
            return ProcStat(status="UNREADABLE", error=f"kill_oserror_{exc.errno}")
    except PermissionError:
        return ProcStat(status="UNREADABLE", error="stat_eperm")
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ESRCH):
            try:
                os.kill(pid, 0)
                return ProcStat(status="UNREADABLE", error="stat_esrch_but_pid_exists")
            except ProcessLookupError:
                return ProcStat(status="ABSENT")
            except OSError:
                return ProcStat(status="UNREADABLE", error="kill_check_failed")
        return ProcStat(status="UNREADABLE", error=f"stat_oserror_{exc.errno}")

    rparen = content.rfind(")")
    if rparen == -1:
        return ProcStat(status="UNREADABLE", error="stat_parse_no_rparen")
    parts = content[rparen + 1 :].strip().split()
    if len(parts) <= 19:
        return ProcStat(status="UNREADABLE", error="stat_parse_short")
    try:
        state = parts[0]
        ppid = int(parts[1])
        pgid = int(parts[2])
        start_time = int(parts[19])
    except ValueError:
        return ProcStat(status="UNREADABLE", error="stat_parse_int")

    if state == "Z":
        return ProcStat(status="ZOMBIE", state=state, ppid=ppid, pgid=pgid, start_time=start_time)
    if state in ("X", "x"):
        return ProcStat(status="ABSENT", state=state, ppid=ppid, pgid=pgid, start_time=start_time)
    return ProcStat(status="ALIVE", state=state, ppid=ppid, pgid=pgid, start_time=start_time)


def inspect_recorded_process(
    pid: Any,
    expected_start_time: Any,
    expected_boot_id: Any,
    proc_root: Path = Path("/proc"),
) -> str:
    """
    Verify recorded process identity against live kernel state.
    Returns one of: ABSENT, ALIVE, ZOMBIE, UNREADABLE, PID_MISMATCH, BOOT_ID_MISMATCH,
    INVALID_PID, MISSING_START_IDENTITY.
    """
    try:
        current_boot = get_boot_id(proc_root)
    except WatchlistJobError:
        return "UNREADABLE"
    if not isinstance(expected_boot_id, str) or not expected_boot_id or expected_boot_id != current_boot:
        return "BOOT_ID_MISMATCH"
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return "INVALID_PID"
    if not isinstance(expected_start_time, int) or isinstance(expected_start_time, bool):
        return "MISSING_START_IDENTITY"
    ps = read_proc_stat(pid, proc_root=proc_root)
    if ps.status == "ABSENT":
        return "ABSENT"
    if ps.status == "UNREADABLE":
        return "UNREADABLE"
    if ps.start_time != expected_start_time:
        return "PID_MISMATCH"
    return ps.status


def _direct_children_via_task_files(pid: int, proc_root: Path) -> Tuple[Optional[List[int]], bool]:
    """
    Read direct child PIDs of `pid` from /proc/<pid>/task/*/children (scoped strictly to `pid`).
    Returns (children_list_or_None_if_unsupported, ok).
    """
    task_dir = proc_root / str(pid) / "task"
    try:
        tids = list(task_dir.iterdir())
    except FileNotFoundError:
        return ([], True)
    except OSError:
        return (None, False)

    found: Set[int] = set()
    saw_children_file = False
    for tid_entry in tids:
        children_file = tid_entry / "children"
        try:
            text = children_file.read_text(encoding="utf-8")
            saw_children_file = True
        except FileNotFoundError:
            continue
        except OSError:
            return (None, False)
        for token in text.split():
            if token.isdigit():
                cpid = int(token)
                if cpid > 1 and cpid != pid:
                    found.add(cpid)
    if not saw_children_file and tids:
        return (None, True)  # CONFIG_PROC_CHILDREN unavailable
    return (sorted(found), True)


def _direct_children_via_same_uid_ppid(root_pid: int, proc_root: Path) -> Tuple[Dict[int, List[int]], bool]:
    """Fallback ONLY when CONFIG_PROC_CHILDREN is absent: same-UID ppid tree."""
    my_uid = os.getuid()
    tree: Dict[int, List[int]] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return ({}, False)
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid <= 1 or pid == root_pid:
            continue
        try:
            if entry.stat().st_uid != my_uid:
                continue
        except OSError:
            continue
        ps = read_proc_stat(pid, proc_root=proc_root)
        if ps.status in ("ALIVE", "ZOMBIE") and ps.ppid is not None:
            tree.setdefault(ps.ppid, []).append(pid)
    return (tree, True)


def list_owned_descendants(
    root_pid: int,
    proc_root: Path = Path("/proc"),
) -> Tuple[List[Tuple[int, int, str]], bool]:
    """
    Walk owned descendants strictly starting from root_pid.
    Returns (list of (pid, start_time, state), observation_ok).
    """
    children_test, ok = _direct_children_via_task_files(root_pid, proc_root)
    if not ok:
        return ([], False)

    use_task_files = children_test is not None
    fallback_tree: Dict[int, List[int]] = {}
    if not use_task_files:
        fallback_tree, fb_ok = _direct_children_via_same_uid_ppid(root_pid, proc_root)
        if not fb_ok:
            return ([], False)

    visited: Set[int] = {root_pid}
    queue: List[int] = [root_pid]
    result: List[Tuple[int, int, str]] = []

    while queue:
        cur = queue.pop(0)
        if use_task_files:
            kids, k_ok = _direct_children_via_task_files(cur, proc_root)
            if not k_ok:
                return (result, False)
            kid_list = kids or []
        else:
            kid_list = fallback_tree.get(cur, [])

        for kpid in kid_list:
            if kpid in visited or kpid <= 1:
                continue
            visited.add(kpid)
            ps = read_proc_stat(kpid, proc_root=proc_root)
            if ps.status == "ABSENT":
                continue
            if ps.status == "UNREADABLE" or ps.start_time is None:
                return (result, False)
            # Verify ppid belongs to our visited ancestry tree
            if ps.ppid not in visited:
                continue
            result.append((kpid, ps.start_time, ps.status))
            queue.append(kpid)

    return (result, True)


def safe_signal_pid(
    pid: int,
    expected_start_time: int,
    sig: int,
    proc_root: Path = Path("/proc"),
) -> bool:
    """Signal `pid` ONLY after verifying its live start_time matches expected_start_time."""
    if pid <= 1 or pid == os.getpid():
        return False
    ps = read_proc_stat(pid, proc_root=proc_root)
    if ps.status != "ALIVE" or ps.start_time != expected_start_time:
        return False
    try:
        os.kill(pid, sig)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


# --- Command Building & Prompt Rendering ---


def build_agy_command(executable: Path, schema_json: str, rendered_prompt: str) -> List[str]:
    """Build exact fixed cold-conversation AGY argv list (shell=False)."""
    exe, _, _ = verify_executable(executable)
    return [
        str(exe),
        "--model",
        AGY_MODEL,
        "--effort",
        AGY_EFFORT,
        "--mode",
        AGY_MODE,
        "--output-format",
        AGY_OUTPUT_FORMAT,
        "--json-schema",
        schema_json,
        "--print-timeout",
        AGY_PRINT_TIMEOUT,
        "--settings",
        AGY_SETTINGS_JSON,
        "--print",
        rendered_prompt,
    ]


def render_extraction_prompt(
    template_path: Path,
    code_root: Path,
    *,
    run_id: str,
    manifest_path: Path,
    taxonomy_path: Path,
    videos: Sequence[Dict[str, Any]],
    schema_json: str,
) -> str:
    """Render versioned prompt template strictly from helper-owned trusted paths and values."""
    check_safe_path(template_path, code_root, must_exist=True)
    template = template_path.read_text(encoding="utf-8")
    required_placeholders = (
        "{{RUN_ID}}",
        "{{MANIFEST_PATH}}",
        "{{TAXONOMY_PATH}}",
        "{{TRANSCRIPT_PATHS}}",
        "{{SCHEMA_JSON}}",
    )
    for ph in required_placeholders:
        if ph not in template:
            raise WatchlistJobError("INVALID_PROMPT_TEMPLATE", f"Missing placeholder {ph}")

    lines = [f"- `{v['video_id']}`: `{v['transcript_path']}`" for v in videos]
    rendered = template
    rendered = rendered.replace("{{RUN_ID}}", run_id)
    rendered = rendered.replace("{{MANIFEST_PATH}}", str(manifest_path))
    rendered = rendered.replace("{{TAXONOMY_PATH}}", str(taxonomy_path))
    rendered = rendered.replace("{{TRANSCRIPT_PATHS}}", "\n".join(lines))
    rendered = rendered.replace("{{SCHEMA_JSON}}", schema_json)
    return rendered


def render_hermes_weekly_prompt(
    template_path: Path,
    template_root: Path,
    *,
    python_executable: Path,
    controller_path: Path,
    code_root: Path,
    data_repo: Path,
    state_dir: Path,
    tmp_dir: Path,
    agy_executable: Path,
    github_repo: str,
    publish_authorized: bool = False,
) -> str:
    """Render versioned Hermes coordinator prompt with strictly validated absolute runtime paths."""
    check_safe_path(template_path, template_root, must_exist=True)
    if not isinstance(publish_authorized, bool):
        raise WatchlistJobError("INVALID_PUBLISH_MODE", "publish_authorized must be a boolean")
    if not isinstance(github_repo, str) or not GITHUB_REPO_RE.fullmatch(github_repo):
        raise WatchlistJobError("INVALID_GITHUB_REPO", "github_repo must match owner/repo")

    path_map = {
        "{{PYTHON_EXECUTABLE}}": Path(python_executable),
        "{{CONTROLLER_PATH}}": Path(controller_path),
        "{{CODE_ROOT}}": Path(code_root),
        "{{DATA_REPO}}": Path(data_repo),
        "{{STATE_DIR}}": Path(state_dir),
        "{{TMP_DIR}}": Path(tmp_dir),
        "{{AGY_EXECUTABLE}}": Path(agy_executable),
    }
    for placeholder, p in path_map.items():
        if not p.is_absolute():
            raise WatchlistJobError("RELATIVE_PATH_REJECTED", f"Expected absolute path for {placeholder}")
        if ".." in p.parts:
            raise WatchlistJobError("PATH_ESCAPE", f"Parent traversal rejected for {placeholder}")

    template = template_path.read_text(encoding="utf-8")
    required_placeholders = (
        *path_map.keys(),
        "{{GITHUB_REPO}}",
        "{{PUBLISH_POLICY_BLOCK}}",
        "{{PUBLISH_STEP_INSTRUCTION}}",
    )
    for ph in required_placeholders:
        if ph not in template:
            raise WatchlistJobError("INVALID_PROMPT_TEMPLATE", f"Missing placeholder {ph}")

    if publish_authorized:
        policy_block = "AUTHORIZED (G3/G4 data-only PR via fixed `publish` command; no direct push to `master`, no force-push, no merge)"
        publish_step = (
            "Only when `finalize` returned `status == \"FINALIZED\"` and `changed == true`, invoke:\n"
            "   ```text\n"
            f"   {path_map['{{PYTHON_EXECUTABLE}}']} -B {path_map['{{CONTROLLER_PATH}}']} "
            f"--code-root {path_map['{{CODE_ROOT}}']} --data-repo {path_map['{{DATA_REPO}}']} "
            f"--state-dir {path_map['{{STATE_DIR}}']} --tmp-dir {path_map['{{TMP_DIR}}']} "
            f"--github-repo {github_repo} publish --run-id \"<RUN_ID>\"\n"
            "   ```\n"
            "   - Accept only the verified compact publication receipt (`pr_url`, `coverage_advanced == true`, `claim_released == true`). If `publish` exits non-zero, report the sanitized `error_code` and stop without retrying extraction or forcing Git state."
        )
    else:
        policy_block = "DISABLED (G2 canary mode — DO NOT invoke `publish`)"
        publish_step = (
            "Publication is DISABLED for this canary run. DO NOT invoke `publish`, push branches, or create pull requests. "
            "Stop after step 3 (`finalize`), retaining the staged candidate files and active run identity for later conditional publication."
        )

    rendered = template
    for ph, p in path_map.items():
        rendered = rendered.replace(ph, str(p))
    rendered = rendered.replace("{{GITHUB_REPO}}", github_repo)
    rendered = rendered.replace("{{PUBLISH_POLICY_BLOCK}}", policy_block)
    rendered = rendered.replace("{{PUBLISH_STEP_INSTRUCTION}}", publish_step)
    return rendered


# --- Configuration & External Boundaries ---


def _resolve_gh_executable(gh_executable: Optional[Path]) -> Path:
    if gh_executable is not None:
        exe, _, _ = verify_executable(gh_executable)
        return exe
    gh_path = shutil.which("gh")
    if not gh_path:
        raise WatchlistJobError("GH_UNAVAILABLE", "gh CLI is unavailable")
    exe, _, _ = verify_executable(Path(gh_path))
    return exe


def default_check_pending_pr(
    data_repo: Path,
    *,
    gh_executable: Optional[Path] = None,
    github_repo: Optional[str] = None,
    state_dir: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """
    Narrow external boundary checking for open or closed-without-merge automated refresh PRs via `gh`.
    Tests inject a mock boundary or fake gh executable; offline tests never invoke live gh/network.
    """
    gh_exe = _resolve_gh_executable(gh_executable)
    cmd = [str(gh_exe), "pr", "list"]
    if github_repo:
        if not GITHUB_REPO_RE.fullmatch(github_repo):
            raise WatchlistJobError("INVALID_GITHUB_REPO", "github_repo must match owner/repo")
        cmd.extend(["--repo", github_repo])
    cmd.extend(["--state", "all", "--json", "number,url,state,headRefName,mergedAt"])
    proc = subprocess.run(
        cmd,
        cwd=str(data_repo),
        capture_output=True,
        text=True,
        timeout=30,
        shell=False,
    )
    if proc.returncode != 0:
        raise WatchlistJobError("PENDING_PR_CHECK_FAILED", "Pending PR check command failed")
    try:
        prs = json.loads(proc.stdout or "[]")
    except Exception as exc:
        raise WatchlistJobError("PENDING_PR_CHECK_FAILED", "Invalid pending PR JSON") from exc
    if not isinstance(prs, list):
        raise WatchlistJobError("PENDING_PR_CHECK_FAILED", "Unexpected pending PR payload")

    # 1. Any open automated refresh PR blocks new generation
    for pr in prs:
        if (
            isinstance(pr, dict)
            and str(pr.get("headRefName", "")).startswith("automated/watchlist-refresh-")
            and str(pr.get("state", "OPEN")).upper() == "OPEN"
        ):
            return {
                "number": pr.get("number"),
                "url": pr.get("url"),
                "head_ref": pr.get("headRefName"),
                "state": "OPEN",
            }

    # 2. Check if the last recorded published PR was closed without merge (requires CoS disposition)
    if state_dir is not None:
        cov_path = state_dir / "coverage.json"
        if cov_path.exists():
            cov = read_json_safe(cov_path, state_dir, error_code="CORRUPT_COVERAGE_STATE")
            last_branch = cov.get("last_branch_name")
            if isinstance(last_branch, str) and last_branch.startswith("automated/watchlist-refresh-"):
                for pr in prs:
                    if (
                        isinstance(pr, dict)
                        and pr.get("headRefName") == last_branch
                        and str(pr.get("state", "")).upper() == "CLOSED"
                        and not pr.get("mergedAt")
                    ):
                        return {
                            "number": pr.get("number"),
                            "url": pr.get("url"),
                            "head_ref": pr.get("headRefName"),
                            "state": "CLOSED",
                        }
    return None


@dataclass
class JobConfig:
    code_root: Path
    data_repo: Path
    state_dir: Path
    tmp_dir: Path
    base_ref: str = "master"
    remote_name: str = "origin"
    github_repo: Optional[str] = None
    gh_executable: Optional[Path] = None
    agy_executable: Optional[Path] = None
    watchdog_timeout_sec: float = DEFAULT_WATCHDOG_TIMEOUT_SEC
    reap_timeout_sec: float = DEFAULT_REAP_TIMEOUT_SEC
    lock_timeout_sec: float = DEFAULT_LOCK_TIMEOUT_SEC
    expected_ancestor_commit: Optional[str] = None
    allowed_untracked: Set[str] = field(default_factory=set)
    proc_root: Path = field(default_factory=lambda: Path("/proc"))
    check_pending_pr: Optional[Callable[[Path], Optional[Dict[str, Any]]]] = None
    discover_videos: Optional[Callable[[int], Any]] = None
    fetch_caption: Optional[Callable[[str], Tuple[str, str]]] = None
    now_fn: Callable[[], datetime.datetime] = field(
        default_factory=lambda: (lambda: datetime.datetime.now(datetime.timezone.utc))
    )
    write_candidate_fn: Optional[Callable[[Path, Path], None]] = None

    def __post_init__(self) -> None:
        self.code_root = Path(self.code_root)
        self.data_repo = Path(self.data_repo)
        self.state_dir = Path(self.state_dir)
        self.tmp_dir = Path(self.tmp_dir)
        if self.agy_executable is not None:
            self.agy_executable = Path(self.agy_executable)
        if self.gh_executable is not None:
            self.gh_executable = Path(self.gh_executable)
        self.proc_root = Path(self.proc_root)


# --- Git Helpers (Local Worktree Only; No Push/Commit/Stage in S2) ---


def _run_git(repo_or_worktree: Path, args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo_or_worktree), *args],
        capture_output=True,
        text=True,
        timeout=30,
        shell=False,
    )
    if check and proc.returncode != 0:
        raise WatchlistJobError("GIT_COMMAND_FAILED", f"git {' '.join(args[:2])} failed")
    return proc


def _parse_porcelain_paths(output: str) -> List[str]:
    paths: List[str] = []
    for line in output.splitlines():
        if not line:
            continue
        # Porcelain v1: XY <path> or XY <old> -> <new>
        entry = line[3:]
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1]
        entry = entry.strip().strip('"')
        if entry:
            paths.append(entry)
    return paths


# --- Coverage Window Helpers ---


def _parse_utc_iso(value: str) -> datetime.datetime:
    if not isinstance(value, str) or not value.strip():
        raise WatchlistJobError("INVALID_TIMESTAMP", "Missing ISO timestamp")
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise WatchlistJobError("INVALID_TIMESTAMP", "Malformed ISO timestamp") from exc
    if dt.tzinfo is None:
        raise WatchlistJobError("INVALID_TIMESTAMP", "Timestamp missing timezone")
    return dt.astimezone(datetime.timezone.utc)


def _resolve_coverage_window(
    state_dir: Path,
    days: Optional[int],
    now: datetime.datetime,
) -> Tuple[datetime.datetime, datetime.datetime, int, bool]:
    """
    Determine (window_start, window_end, effective_days, is_first_window).
    - First run (no coverage.json): requires explicit --days in [1, 21].
    - Subsequent runs: derives window from last_covered_until with overlap; blocks >21-day gap.
    """
    cov_path = state_dir / "coverage.json"
    if not cov_path.exists():
        if days is None:
            raise WatchlistJobError("UNKNOWN_COVERAGE_HISTORY", "First run requires explicit --days window")
        if not isinstance(days, int) or days < 1 or days > MAX_COVERAGE_GAP_DAYS:
            raise WatchlistJobError("INVALID_WINDOW_DAYS", f"--days must be between 1 and {MAX_COVERAGE_GAP_DAYS}")
        window_start = now - datetime.timedelta(days=days)
        return window_start, now, days, True

    cov_data = read_json_safe(cov_path, state_dir, error_code="CORRUPT_COVERAGE_STATE")
    last_until_raw = cov_data.get("last_covered_until")
    if not isinstance(last_until_raw, str):
        raise WatchlistJobError("CORRUPT_COVERAGE_STATE", "coverage.json missing last_covered_until")
    last_until = _parse_utc_iso(last_until_raw)
    gap_days = (now - last_until).total_seconds() / 86400.0
    if gap_days < 0:
        raise WatchlistJobError("INVALID_COVERAGE_STATE", "last_covered_until is in the future")
    if gap_days > MAX_COVERAGE_GAP_DAYS:
        raise WatchlistJobError(
            "COVERAGE_GAP_EXCEEDS_LIMIT",
            f"Coverage gap exceeds {MAX_COVERAGE_GAP_DAYS} days; supply dated historical inputs",
        )
    window_start = last_until - datetime.timedelta(days=COVERAGE_OVERLAP_DAYS)
    effective_days = max(1, math.ceil((now - window_start).total_seconds() / 86400.0))
    if effective_days > MAX_COVERAGE_GAP_DAYS + COVERAGE_OVERLAP_DAYS:
        raise WatchlistJobError("COVERAGE_GAP_EXCEEDS_LIMIT", "Effective overlap window exceeds maximum")
    return window_start, now, effective_days, False


# --- Stage 1: prepare ---


def prepare(config: JobConfig, *, days: Optional[int] = None) -> Dict[str, Any]:
    """
    Stage 1: Acquire exclusive run claim, check pending PR & coverage window,
    create pristine isolated Git data worktree, back up original YAMLs,
    discover dated videos, fetch full captions, and persist immutable manifest & run metadata.
    """
    ensure_private_dir(config.state_dir)
    ensure_private_dir(config.state_dir / "runs")
    ensure_private_dir(config.tmp_dir)

    # 1. Validate code, prompt template, and taxonomy integrity before touching state
    code_ids = compute_code_identities(config.code_root)
    schema_json = canonical_schema_json()
    schema_sha256 = sha256_bytes(schema_json.encode("utf-8"))

    # Load S1 modules from trusted code_root verified against computed code_ids
    fetch_mod = _load_s1_module(
        config.code_root,
        "update_pipeline/scripts/fetch_transcripts.py",
        "fetch_transcripts",
        expected_sha256=code_ids["update_pipeline/scripts/fetch_transcripts.py"],
    )
    merge_mod = _load_s1_module(
        config.code_root,
        "update_pipeline/scripts/merge_watchlists.py",
        "merge_watchlists",
        expected_sha256=code_ids["update_pipeline/scripts/merge_watchlists.py"],
    )

    now = config.now_fn().astimezone(datetime.timezone.utc)
    boot_id = get_boot_id(config.proc_root)
    owner_pid = os.getpid()
    owner_stat = read_proc_stat(owner_pid, config.proc_root)
    if owner_stat.status != "ALIVE" or owner_stat.start_time is None:
        raise WatchlistJobError("UNREADABLE_OWNER_IDENTITY", "Cannot read controller start identity")

    claim_path = config.state_dir / "active_claim.json"

    # 2. Under short state_lock: check active claim, coverage window, and persist immutable claim
    with state_lock(config.state_dir, timeout_sec=config.lock_timeout_sec):
        if claim_path.exists():
            try:
                existing_claim = read_json_safe(claim_path, config.state_dir, error_code="CORRUPT_ACTIVE_CLAIM")
                held_id = existing_claim.get("run_id")
            except WatchlistJobError:
                held_id = None
            raise WatchlistJobError(
                "ACTIVE_RUN_EXISTS",
                "Another run claim is already active",
                {"run_id": held_id},
            )

        window_start, window_end, effective_days, is_first_window = _resolve_coverage_window(
            config.state_dir, days, now
        )

        run_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"
        run_dir = ensure_private_dir(config.state_dir / "runs" / run_id)
        inputs_dir = ensure_private_dir(run_dir / "inputs")
        evidence_dir = ensure_private_dir(run_dir / "evidence")
        backups_dir = ensure_private_dir(run_dir / "backups")

        claim_payload = {
            "run_id": run_id,
            "created_at": now.isoformat(),
            "boot_id": boot_id,
            "owner_pid": owner_pid,
            "owner_start_time": owner_stat.start_time,
        }
        atomic_write_json(claim_path, claim_payload, mode=0o600)
        atomic_write_json(
            run_dir / "run.json",
            {
                "run_id": run_id,
                "status": "PREPARING",
                "created_at": now.isoformat(),
                "window_start": window_start.isoformat(),
                "window_end": window_end.isoformat(),
                "effective_days": effective_days,
                "is_first_window": is_first_window,
            },
            mode=0o600,
        )

    def _abort_prepare(status_code: str, error_code: str, extra: Optional[Dict[str, Any]] = None) -> None:
        """Cleanly record prepare-stage block/failure and release claim (zero child ever launched)."""
        fail_doc = {
            "run_id": run_id,
            "status": status_code,
            "error_code": error_code,
            "created_at": now.isoformat(),
            "failed_at": config.now_fn().astimezone(datetime.timezone.utc).isoformat(),
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            **(extra or {}),
        }
        with state_lock(config.state_dir, timeout_sec=config.lock_timeout_sec):
            atomic_write_json(run_dir / "run.json", fail_doc, mode=0o600)
            if claim_path.exists():
                cur_claim = read_json_safe(claim_path, config.state_dir, error_code="CORRUPT_ACTIVE_CLAIM")
                if cur_claim.get("run_id") == run_id:
                    claim_path.unlink()

    worktree_path: Optional[Path] = None
    try:
        # 3. Check pending or closed-without-merge refresh PR via narrow boundary
        if config.check_pending_pr is not None:
            pending_pr = config.check_pending_pr(config.data_repo)
        else:
            pending_pr = default_check_pending_pr(
                config.data_repo,
                gh_executable=config.gh_executable,
                github_repo=config.github_repo,
                state_dir=config.state_dir,
            )
        if pending_pr is not None:
            pr_url = str(pending_pr.get("url") or "")
            pr_state = str(pending_pr.get("state") or "OPEN").upper()
            if pr_state == "CLOSED":
                _abort_prepare("BLOCKED_CLOSED_UNMERGED_PR", "PR_CLOSED_WITHOUT_MERGE", {"pending_pr_url": pr_url})
                raise WatchlistJobError(
                    "PR_CLOSED_WITHOUT_MERGE",
                    "Previous automated watchlist refresh PR was closed without merge; CoS disposition required",
                    {"run_id": run_id, "pending_pr_url": pr_url},
                )
            _abort_prepare("BLOCKED_PENDING_PR", "PENDING_REFRESH_PR", {"pending_pr_url": pr_url})
            raise WatchlistJobError(
                "PENDING_REFRESH_PR",
                "An automated watchlist refresh PR is already open",
                {"run_id": run_id, "pending_pr_url": pr_url},
            )

        # 4. Resolve data baseline commit & verify ancestor if configured
        base_commit = _run_git(config.data_repo, ["rev-parse", "--verify", f"{config.base_ref}^{{commit}}"]).stdout.strip()
        if config.expected_ancestor_commit:
            anc = _run_git(
                config.data_repo,
                ["merge-base", "--is-ancestor", config.expected_ancestor_commit, base_commit],
                check=False,
            )
            if anc.returncode != 0:
                _abort_prepare("BLOCKED_BASE_ANCESTRY", "BASE_COMMIT_NOT_DESCENDANT")
                raise WatchlistJobError("BASE_COMMIT_NOT_DESCENDANT", "Base commit does not contain released revision")

        # 5. Create pristine isolated Git data worktree
        worktree_path = config.tmp_dir / f"worktree-{run_id}"
        _run_git(config.data_repo, ["worktree", "add", "--detach", str(worktree_path), base_commit])

        # Verify both YAML baselines exist, are non-symlinks, and parse validly via S1 merger rules
        baseline_hashes: Dict[str, str] = {}
        flip_wt = worktree_path / FLIPCHARTS_REL
        ga_wt = worktree_path / GREP_ALPHA_REL
        check_safe_path(flip_wt, worktree_path, must_exist=True)
        check_safe_path(ga_wt, worktree_path, must_exist=True)

        flip_existing = merge_mod.load_yaml(str(flip_wt))
        ga_existing = merge_mod.load_yaml(str(ga_wt))
        # Validate structure via S1 no-op merge check
        merge_mod.merge_flipcharts_watchlist(flip_existing, {"tickers": []})
        merge_mod.merge_grep_alpha_watchlist(ga_existing, {"tickers": []})

        baseline_hashes[FLIPCHARTS_REL] = sha256_file(flip_wt, allowed_root=worktree_path)
        baseline_hashes[GREP_ALPHA_REL] = sha256_file(ga_wt, allowed_root=worktree_path)

        # Store immutable backups outside the worktree
        atomic_write_bytes(backups_dir / "watchlist.yaml", flip_wt.read_bytes(), mode=0o600)
        atomic_write_bytes(backups_dir / "IDB_top_50.yaml", ga_wt.read_bytes(), mode=0o600)

        # 6. Dated video discovery via S1 metadata boundary (mandatory history proof on all runs)
        discover_fn = config.discover_videos or fetch_mod.fetch_ibd_recent_videos_with_metadata
        raw_discovery = discover_fn(effective_days)
        if not isinstance(raw_discovery, dict):
            raise WatchlistJobError(
                "MISSING_FEED_HISTORY",
                "Discovery must supply feed history metadata; bare video lists cannot prove completeness",
            )
        raw_videos = raw_discovery.get("videos")
        if not isinstance(raw_videos, list):
            raise WatchlistJobError("DISCOVERY_INVALID", "Discovery dict missing videos list")
        feed_entry_count = raw_discovery.get("feed_entry_count")
        oldest_feed_published = raw_discovery.get("oldest_feed_published")
        newest_feed_published = raw_discovery.get("newest_feed_published")
        if (
            not isinstance(feed_entry_count, int)
            or isinstance(feed_entry_count, bool)
            or feed_entry_count <= 0
            or not isinstance(oldest_feed_published, str)
            or not oldest_feed_published.strip()
        ):
            raise WatchlistJobError(
                "MISSING_FEED_HISTORY",
                "Feed returned zero entries or lacked oldest_feed_published; cannot prove window completeness",
            )

        oldest_dt = _parse_utc_iso(oldest_feed_published)
        if oldest_dt > window_start:
            raise WatchlistJobError(
                "MISSING_FEED_HISTORY",
                "Feed history does not reach back to required coverage window",
            )
        newest_iso = _parse_utc_iso(newest_feed_published).isoformat() if isinstance(newest_feed_published, str) and newest_feed_published.strip() else None

        discovery_metadata = {
            "feed_entry_count": feed_entry_count,
            "oldest_feed_published": oldest_dt.isoformat(),
            "newest_feed_published": newest_iso,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "history_covers_window": True,
        }
        atomic_write_json(evidence_dir / "discovery_metadata.json", discovery_metadata, mode=0o600)

        # Load & validate any durable deferred upcoming broadcasts (refuse corrupt state immediately)
        deferred_upcoming = _load_deferred_upcoming(config.state_dir)
        deferred_source_ids: Set[str] = set(deferred_upcoming.keys())

        # Validate every discovered entry strictly (dated, unique 11-char video_id, within window)
        validated_videos: List[Dict[str, Any]] = []
        seen_vids: Set[str] = set()
        for entry in raw_videos:
            if not isinstance(entry, dict):
                raise WatchlistJobError("DISCOVERY_INVALID", "Invalid video metadata entry")
            vid = entry.get("video_id")
            title = entry.get("title")
            published = entry.get("published")
            link = entry.get("link", f"https://www.youtube.com/watch?v={vid}")
            if not isinstance(vid, str) or not VIDEO_ID_RE.fullmatch(vid) or vid in seen_vids:
                raise WatchlistJobError("DISCOVERY_INVALID", "Invalid or duplicate video_id")
            if not isinstance(title, str) or not title.strip():
                raise WatchlistJobError("DISCOVERY_INVALID", "Missing video title")
            pub_dt = _parse_utc_iso(published)
            if pub_dt < window_start:
                continue
            seen_vids.add(vid)
            validated_videos.append(
                {
                    "video_id": vid,
                    "title": title,
                    "published": pub_dt.isoformat(),
                    "link": str(link),
                }
            )

        # Re-enter any durably deferred upcoming broadcasts absent from current feed/window
        for vid, d_entry in deferred_upcoming.items():
            if vid not in seen_vids:
                seen_vids.add(vid)
                validated_videos.append(
                    {
                        "video_id": vid,
                        "title": d_entry["title"],
                        "published": d_entry["published"],
                        "link": d_entry["link"],
                    }
                )

        # 7. Fetch captions for all eligible videos; positively upcoming broadcasts are deferred,
        # while all ordinary/unknown caption failures still block cleanly.
        caption_fn = config.fetch_caption or fetch_mod.get_transcript_text
        manifest_videos: List[Dict[str, Any]] = []
        deferred_this_run: List[Dict[str, Any]] = []
        omitted: List[str] = []
        for vid_entry in validated_videos:
            vid = vid_entry["video_id"]
            try:
                text, method = caption_fn(vid)
            except Exception as exc:
                if getattr(exc, "is_upcoming_broadcast", False) is True:
                    deferred_this_run.append(
                        {
                            "video_id": vid,
                            "title": vid_entry["title"],
                            "published": vid_entry["published"],
                            "link": vid_entry["link"],
                            "deferral_reason": "UPCOMING_LIVE_EVENT",
                            "failure_category": "VideoUnplayable.upcoming_live_event",
                            "deferred_at": now.isoformat(),
                            "source_run_id": run_id,
                        }
                    )
                    continue
                omitted.append(vid)
                continue
            if not isinstance(text, str) or not text.strip():
                omitted.append(vid)
                continue
            t_path = inputs_dir / f"{run_id}-{vid}.txt"
            t_bytes = text.encode("utf-8")
            atomic_write_bytes(t_path, t_bytes, mode=0o600)
            manifest_videos.append(
                {
                    **vid_entry,
                    "caption_method": str(method),
                    "transcript_path": str(t_path.resolve()),
                    "transcript_sha256": sha256_bytes(t_bytes),
                }
            )

        if omitted:
            if deferred_this_run:
                atomic_write_json(
                    evidence_dir / "deferred_upcoming.json",
                    {
                        "run_id": run_id,
                        "deferred_videos": deferred_this_run,
                        "resolved_deferred_video_ids": [],
                    },
                    mode=0o600,
                )
                with state_lock(config.state_dir, timeout_sec=config.lock_timeout_sec):
                    _update_deferred_upcoming(
                        config.state_dir,
                        {"deferred_videos": deferred_this_run, "resolved_deferred_video_ids": []},
                    )
            raise WatchlistJobError(
                "PARTIAL_CAPTION_FAILURE",
                "One or more eligible videos lacked captions",
                {"run_id": run_id, "omitted_video_ids": omitted},
            )

        resolved_deferred_ids = sorted(
            v["video_id"] for v in manifest_videos if v["video_id"] in deferred_source_ids
        )
        atomic_write_json(
            evidence_dir / "deferred_upcoming.json",
            {
                "run_id": run_id,
                "deferred_videos": deferred_this_run,
                "resolved_deferred_video_ids": resolved_deferred_ids,
            },
            mode=0o600,
        )

        # 8. Write explicit fresh manifest (even when empty!)
        manifest_path = inputs_dir / "manifest.json"
        manifest_obj = {
            "run_id": run_id,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "videos": manifest_videos,
        }
        atomic_write_json(manifest_path, manifest_obj, mode=0o600)
        manifest_sha256 = sha256_file(manifest_path, allowed_root=inputs_dir)

        empty_discovery = len(manifest_videos) == 0
        run_status = "NO_CHANGE" if empty_discovery else "PREPARED"

        run_doc = {
            "run_id": run_id,
            "status": run_status,
            "empty_discovery": empty_discovery,
            "created_at": now.isoformat(),
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "effective_days": effective_days,
            "is_first_window": is_first_window,
            "base_ref": config.base_ref,
            "base_commit": base_commit,
            "worktree_path": str(worktree_path.resolve()),
            "evidence_dir": str(evidence_dir.resolve()),
            "backups_dir": str(backups_dir.resolve()),
            "inputs_dir": str(inputs_dir.resolve()),
            "manifest_path": str(manifest_path.resolve()),
            "manifest_sha256": manifest_sha256,
            "video_count": len(manifest_videos),
            "baseline_hashes": baseline_hashes,
            "code_identities": code_ids,
            "schema_sha256": schema_sha256,
            "discovery_metadata": discovery_metadata,
            "deferred_videos": deferred_this_run,
            "resolved_deferred_video_ids": resolved_deferred_ids,
        }

        with state_lock(config.state_dir, timeout_sec=config.lock_timeout_sec):
            atomic_write_json(run_dir / "run.json", run_doc, mode=0o600)

        return sanitize_receipt(
            {
                "status": run_status,
                "run_id": run_id,
                "video_count": len(manifest_videos),
                "window_start": window_start.isoformat(),
                "window_end": window_end.isoformat(),
                "base_commit": base_commit,
                "manifest_sha256": manifest_sha256,
                "baseline_hashes": baseline_hashes,
                "run_dir": str(run_dir.resolve()),
            }
        )
    except WatchlistJobError as exc:
        if worktree_path is not None and worktree_path.exists():
            _run_git(config.data_repo, ["worktree", "remove", "--force", str(worktree_path)], check=False)
        if exc.code not in ("PENDING_REFRESH_PR", "PR_CLOSED_WITHOUT_MERGE", "BASE_COMMIT_NOT_DESCENDANT"):
            _abort_prepare("PREPARE_FAILED", exc.code, {"omitted_video_ids": exc.details.get("omitted_video_ids", [])})
        raise
    except Exception as exc:
        if worktree_path is not None and worktree_path.exists():
            _run_git(config.data_repo, ["worktree", "remove", "--force", str(worktree_path)], check=False)
        _abort_prepare("PREPARE_FAILED", "PREPARE_UNEXPECTED_ERROR")
        raise WatchlistJobError("PREPARE_UNEXPECTED_ERROR", "Prepare stage failed", {"run_id": run_id}) from exc


# --- Identity & Input Revalidation Helper ---


def _load_and_verify_run_inputs(config: JobConfig, run_id: str) -> Tuple[Path, Dict[str, Any], Dict[str, Any]]:
    """
    Validate run_id, run.json, code/asset/taxonomy hashes, manifest hash, and all transcript hashes.
    Rejects symlinks, path escapes, and any code/asset/input drift.
    """
    validate_run_id(run_id)
    run_dir = config.state_dir / "runs" / run_id
    if not run_dir.exists() or run_dir.is_symlink():
        raise WatchlistJobError("RUN_NOT_FOUND", "Run directory missing or invalid", {"run_id": run_id})
    check_safe_path(run_dir / "run.json", run_dir, must_exist=True)
    run_data = read_json_safe(run_dir / "run.json", run_dir, error_code="CORRUPT_RUN_RECORD")
    if run_data.get("run_id") != run_id:
        raise WatchlistJobError("RUN_ID_MISMATCH", "run.json run_id mismatch", {"run_id": run_id})

    # Revalidate code/prompt/taxonomy identities
    current_code = compute_code_identities(config.code_root)
    if current_code != run_data.get("code_identities"):
        raise WatchlistJobError("CODE_OR_ASSET_DRIFT", "Code, prompt template, or taxonomy changed since prepare", {"run_id": run_id})

    if canonical_schema_json() and sha256_bytes(canonical_schema_json().encode("utf-8")) != run_data.get("schema_sha256"):
        raise WatchlistJobError("SCHEMA_DRIFT", "Extraction JSON schema changed since prepare", {"run_id": run_id})

    inputs_dir = Path(run_data["inputs_dir"])
    check_safe_path(inputs_dir / "manifest.json", run_dir, must_exist=True)
    manifest_path = Path(run_data["manifest_path"])
    check_safe_path(manifest_path, inputs_dir, must_exist=True)
    if sha256_file(manifest_path, allowed_root=inputs_dir) != run_data.get("manifest_sha256"):
        raise WatchlistJobError("MANIFEST_HASH_MISMATCH", "Manifest changed since prepare", {"run_id": run_id})

    manifest = read_json_safe(manifest_path, inputs_dir, error_code="CORRUPT_MANIFEST")
    if manifest.get("run_id") != run_id:
        raise WatchlistJobError("MANIFEST_RUN_ID_MISMATCH", "Manifest run_id mismatch", {"run_id": run_id})
    videos = manifest.get("videos")
    if not isinstance(videos, list):
        raise WatchlistJobError("CORRUPT_MANIFEST", "Manifest videos invalid", {"run_id": run_id})
    for v in videos:
        if not isinstance(v, dict) or not isinstance(v.get("transcript_path"), str):
            raise WatchlistJobError("CORRUPT_MANIFEST", "Invalid manifest video record", {"run_id": run_id})
        t_path = Path(v["transcript_path"])
        check_safe_path(t_path, inputs_dir, must_exist=True)
        if sha256_file(t_path, allowed_root=inputs_dir) != v.get("transcript_sha256"):
            raise WatchlistJobError("TRANSCRIPT_HASH_MISMATCH", "Transcript content changed since prepare", {"run_id": run_id})

    return run_dir, run_data, manifest


def _verify_backups(run_dir: Path, run_data: Dict[str, Any], run_id: str) -> None:
    """Verify original YAML backups exist outside the worktree and match baseline_hashes."""
    backups_dir = Path(run_data["backups_dir"])
    baseline_hashes = run_data.get("baseline_hashes")
    if not isinstance(baseline_hashes, dict):
        raise WatchlistJobError("CORRUPT_RUN_RECORD", "run.json missing baseline_hashes", {"run_id": run_id})
    if sha256_file(backups_dir / "watchlist.yaml", allowed_root=run_dir) != baseline_hashes.get(FLIPCHARTS_REL):
        raise WatchlistJobError("BACKUP_HASH_MISMATCH", "FlipCharts backup hash mismatch", {"run_id": run_id})
    if sha256_file(backups_dir / "IDB_top_50.yaml", allowed_root=run_dir) != baseline_hashes.get(GREP_ALPHA_REL):
        raise WatchlistJobError("BACKUP_HASH_MISMATCH", "IDB_top_50 backup hash mismatch", {"run_id": run_id})


def _verify_completed_extraction_bundle(
    config: JobConfig,
    run_dir: Path,
    run_data: Dict[str, Any],
    manifest: Dict[str, Any],
    extractor_mod: Any,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """
    Shared validator for completed extraction artifacts reused across extract re-entry,
    initial finalize, and finalize re-entry.
    Verifies extraction_state, extraction_receipt, rendered_prompt, extraction.json,
    extracted_tickers.yaml, all cross-file hash bindings, and S1 semantic validation
    without mutating files or depending on today's date for hash equality.
    Returns (ext_state, receipt, payload, formatted_from_s1).
    """
    run_id = run_data["run_id"]
    tags_path = (config.code_root / TAXONOMY_REL).resolve()
    ext_state_path = run_dir / "extraction_state.json"
    receipt_path = run_dir / "extraction_receipt.json"
    extraction_path = run_dir / "extraction.json"
    formatted_yaml_path = run_dir / "extracted_tickers.yaml"
    evidence_dir = Path(run_data["evidence_dir"])
    rendered_prompt_path = evidence_dir / "rendered_prompt.md"

    if not ext_state_path.exists() or not receipt_path.exists() or not extraction_path.exists():
        raise WatchlistJobError("EXTRACTION_NOT_COMPLETED", "Valid extraction artifacts are missing", {"run_id": run_id})

    ext_state = read_json_safe(ext_state_path, run_dir, error_code="CORRUPT_EXTRACTION_STATE")
    if (
        ext_state.get("run_id") != run_id
        or ext_state.get("status") != "COMPLETED"
        or ext_state.get("quiescent") is not True
        or ext_state.get("reap_exhausted") is not True
    ):
        raise WatchlistJobError("EXTRACTION_NOT_COMPLETED", "Extraction has not completed quiescently", {"run_id": run_id})

    receipt = read_json_safe(receipt_path, run_dir, error_code="CORRUPT_EXTRACTION_RECEIPT")
    if receipt.get("run_id") != run_id or receipt.get("status") != "COMPLETED":
        raise WatchlistJobError("CORRUPT_EXTRACTION_RECEIPT", "Stored extraction receipt invalid", {"run_id": run_id})

    # Verify immutable cross-file bindings between run.json, extraction_state.json, and extraction_receipt.json
    if (
        receipt.get("manifest_sha256") != run_data.get("manifest_sha256")
        or ext_state.get("manifest_sha256") != run_data.get("manifest_sha256")
        or receipt.get("schema_sha256") != run_data.get("schema_sha256")
        or ext_state.get("schema_sha256") != run_data.get("schema_sha256")
        or not isinstance(ext_state.get("prompt_sha256"), str)
        or receipt.get("prompt_sha256") != ext_state.get("prompt_sha256")
        or not isinstance(ext_state.get("extraction_sha256"), str)
        or receipt.get("extraction_sha256") != ext_state.get("extraction_sha256")
        or not isinstance(ext_state.get("formatted_yaml_sha256"), str)
        or receipt.get("formatted_yaml_sha256") != ext_state.get("formatted_yaml_sha256")
    ):
        raise WatchlistJobError(
            "EXTRACTION_RECEIPT_BINDING_MISMATCH",
            "Extraction receipt bindings do not match trusted run/state records",
            {"run_id": run_id},
        )

    # Verify rendered prompt hash on disk
    check_safe_path(rendered_prompt_path, evidence_dir, must_exist=True)
    if sha256_file(rendered_prompt_path, allowed_root=evidence_dir) != ext_state["prompt_sha256"]:
        raise WatchlistJobError("PROMPT_HASH_MISMATCH", "Rendered prompt modified since extraction", {"run_id": run_id})

    # Verify extraction.json hash and S1 validation
    check_safe_path(extraction_path, run_dir, must_exist=True)
    if sha256_file(extraction_path, allowed_root=run_dir) != ext_state["extraction_sha256"]:
        raise WatchlistJobError("EXTRACTION_HASH_MISMATCH", "Stored extraction.json hash mismatch", {"run_id": run_id})

    payload = read_json_safe(extraction_path, run_dir, error_code="CORRUPT_EXTRACTION_ARTIFACT")
    try:
        formatted = extractor_mod.validate_and_format_watchlist(payload, manifest, tags_path)
    except Exception as exc:
        raise WatchlistJobError("EXTRACTION_REVALIDATION_FAILED", "Stored extraction failed S1 validation", {"run_id": run_id}) from exc

    # Verify extracted_tickers.yaml hash and structural consistency with validated payload (date-independent)
    check_safe_path(formatted_yaml_path, run_dir, must_exist=True)
    if sha256_file(formatted_yaml_path, allowed_root=run_dir) != ext_state["formatted_yaml_sha256"]:
        raise WatchlistJobError("FORMATTED_YAML_HASH_MISMATCH", "Stored extracted_tickers.yaml hash mismatch", {"run_id": run_id})
    try:
        stored_yaml = yaml.safe_load(formatted_yaml_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise WatchlistJobError("CORRUPT_FORMATTED_YAML", "Stored extracted_tickers.yaml is invalid YAML", {"run_id": run_id}) from exc
    if not isinstance(stored_yaml, dict) or not isinstance(stored_yaml.get("tickers"), list):
        raise WatchlistJobError("CORRUPT_FORMATTED_YAML", "Stored extracted_tickers.yaml has invalid shape", {"run_id": run_id})
    stored_sig = [(t.get("symbol"), t.get("tags"), t.get("thesis")) for t in stored_yaml["tickers"] if isinstance(t, dict)]
    expected_sig = [(t["symbol"], t["tags"], t["thesis"]) for t in formatted["tickers"]]
    if stored_sig != expected_sig:
        raise WatchlistJobError("FORMATTED_YAML_MISMATCH", "Stored extracted_tickers.yaml does not match extraction.json", {"run_id": run_id})

    return ext_state, receipt, payload, formatted


# --- Dedicated Subreaper Supervisor Subprocess ---


def _run_supervisor_from_spec(spec_path: Path) -> int:
    """
    Dedicated supervisor subprocess entrypoint.
    Enables PR_SET_CHILD_SUBREAPER, verifies active claim under state_lock before spawning,
    monitors direct child and adopted descendants, enforces timeout and SIGTERM cancellation,
    terminates and reaps owned descendants with start-time identity checks, and records
    truthful terminal lifecycle state (never turns reap deadline into quiescent=True).
    """
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    state_dir = Path(spec["state_dir"])
    run_id = spec["run_id"]
    evidence_dir = Path(spec["evidence_dir"])
    cmd = list(spec["cmd"])
    timeout_sec = float(spec["timeout_sec"])
    reap_timeout_sec = float(spec["reap_timeout_sec"])
    lock_timeout_sec = float(spec["lock_timeout_sec"])
    proc_root = Path(spec.get("proc_root", "/proc"))
    child_env = dict(spec["child_env"])

    run_dir = state_dir / "runs" / run_id
    ext_state_path = run_dir / "extraction_state.json"
    claim_path = state_dir / "active_claim.json"

    cancel_requested = False

    def _on_cancel(signum: int, _frame: Any) -> None:
        nonlocal cancel_requested
        cancel_requested = True

    signal.signal(signal.SIGTERM, _on_cancel)
    signal.signal(signal.SIGINT, _on_cancel)

    # 1. Enable and verify PR_SET_CHILD_SUBREAPER before spawning any child
    subreaper_ok = enable_child_subreaper()
    boot_id = get_boot_id(proc_root)
    sup_pid = os.getpid()
    sup_stat = read_proc_stat(sup_pid, proc_root=proc_root)
    sup_st = sup_stat.start_time

    def _update_ext_state(updates: Dict[str, Any]) -> None:
        with state_lock(state_dir, timeout_sec=lock_timeout_sec):
            cur = read_json_safe(ext_state_path, run_dir, error_code="CORRUPT_EXTRACTION_STATE")
            cur.update(updates)
            atomic_write_json(ext_state_path, cur, mode=0o600)

    if not subreaper_ok or sup_st is None:
        _update_ext_state(
            {
                "status": "FAILED_PRIMITIVE",
                "subreaper_enabled": False,
                "supervisor_pid": sup_pid,
                "supervisor_start_time": sup_st,
                "supervisor_pgid": os.getpgrp(),
                "boot_id": boot_id,
                "quiescent": False,
                "reap_exhausted": False,
                "completed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
        )
        return 2

    # 2. Verify active claim matches run_id under state_lock before spawning child
    with state_lock(state_dir, timeout_sec=lock_timeout_sec):
        if not claim_path.exists():
            return 3
        cur_claim = read_json_safe(claim_path, state_dir, error_code="CORRUPT_ACTIVE_CLAIM")
        if cur_claim.get("run_id") != run_id:
            return 3
        cur_ext = read_json_safe(ext_state_path, run_dir, error_code="CORRUPT_EXTRACTION_STATE")
        if cur_ext.get("status") != "LAUNCHING":
            return 3
        cur_ext.update(
            {
                "status": "RUNNING",
                "subreaper_enabled": True,
                "supervisor_pid": sup_pid,
                "supervisor_start_time": sup_st,
                "supervisor_pgid": os.getpgrp(),
                "boot_id": boot_id,
                "children": [],
                "quiescent": False,
                "reap_exhausted": False,
            }
        )
        atomic_write_json(ext_state_path, cur_ext, mode=0o600)

    # 3. Spawn child in dedicated process group inside isolated evidence directory
    stdout_path = evidence_dir / "agy_stdout.raw"
    stderr_path = evidence_dir / "agy_stderr.raw"
    started_mono = time.monotonic()

    stdout_fd = os.open(str(stdout_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    stderr_fd = os.open(str(stderr_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    os.fchmod(stdout_fd, 0o600)
    os.fchmod(stderr_fd, 0o600)

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(evidence_dir),
            stdin=subprocess.DEVNULL,
            stdout=stdout_fd,
            stderr=stderr_fd,
            env=child_env,
            shell=False,
            process_group=0,
        )
    finally:
        os.close(stdout_fd)
        os.close(stderr_fd)

    child_pid = proc.pid
    child_stat = read_proc_stat(child_pid, proc_root=proc_root)
    child_start_time = child_stat.start_time

    # Record direct child identity immediately
    with state_lock(state_dir, timeout_sec=lock_timeout_sec):
        cur_ext = read_json_safe(ext_state_path, run_dir, error_code="CORRUPT_EXTRACTION_STATE")
        cur_ext["children"] = [
            {
                "pid": child_pid,
                "pgid": child_pid,
                "start_time": child_start_time,
                "role": "direct_child",
            }
        ]
        atomic_write_json(ext_state_path, cur_ext, mode=0o600)

    # 4. Monitor direct child AND all adopted descendants until ChildProcessError, timeout, or cancel
    deadline = started_mono + timeout_sec
    timed_out = False
    direct_exited = False
    direct_exit_code: Optional[int] = None
    direct_signal: Optional[int] = None
    reaped: Dict[int, Dict[str, Any]] = {}
    tracked_identities: Dict[int, int] = {}
    if child_start_time is not None:
        tracked_identities[child_pid] = child_start_time
    reap_exhausted = False

    def _record_wait(wpid: int, wstatus: int) -> None:
        nonlocal direct_exited, direct_exit_code, direct_signal
        reaped[wpid] = {
            "pid": wpid,
            "wait_status": wstatus,
            "start_time": tracked_identities.get(wpid),
        }
        if wpid == child_pid:
            direct_exited = True
            if os.WIFEXITED(wstatus):
                direct_exit_code = os.WEXITSTATUS(wstatus)
                proc.returncode = direct_exit_code
            elif os.WIFSIGNALED(wstatus):
                direct_signal = os.WTERMSIG(wstatus)
                proc.returncode = -direct_signal
            else:
                proc.returncode = 0

    while True:
        # Track any adopted/nested descendant start identities before they exit
        desc_list, _ = list_owned_descendants(sup_pid, proc_root=proc_root)
        for dpid, dst, _ in desc_list:
            tracked_identities.setdefault(dpid, dst)

        if cancel_requested:
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break

        try:
            wpid, wstatus = os.waitpid(-1, os.WNOHANG)
            if wpid > 0:
                _record_wait(wpid, wstatus)
                continue
            # wpid == 0: still have live direct or adopted children
            time.sleep(0.02)
        except ChildProcessError:
            # Kernel confirms zero remaining direct or adopted descendants!
            reap_exhausted = True
            break

    # 5. On timeout or cancellation: terminate and reap ALL owned descendants (direct + adopted/escaped)
    if timed_out or cancel_requested:
        reap_deadline = time.monotonic() + reap_timeout_sec
        grace_deadline = min(reap_deadline, time.monotonic() + min(0.25, reap_timeout_sec / 3.0))

        # Phase A: SIGTERM to owned descendants and dedicated direct child group
        desc_term, _ = list_owned_descendants(sup_pid, proc_root=proc_root)
        for dpid, dst, _ in desc_term:
            tracked_identities.setdefault(dpid, dst)
        # Signal dedicated process group if direct child identity still matches
        if child_start_time is not None:
            cs = read_proc_stat(child_pid, proc_root=proc_root)
            if cs.status == "ALIVE" and cs.start_time == child_start_time:
                try:
                    os.killpg(child_pid, signal.SIGTERM)
                except OSError:
                    pass
        for dpid, dst, _ in reversed(desc_term):
            safe_signal_pid(dpid, dst, signal.SIGTERM, proc_root=proc_root)

        while time.monotonic() < grace_deadline:
            try:
                wpid, wstatus = os.waitpid(-1, os.WNOHANG)
                if wpid > 0:
                    _record_wait(wpid, wstatus)
                    continue
                time.sleep(0.02)
            except ChildProcessError:
                reap_exhausted = True
                break

        # Phase B: Escalate to SIGKILL in a bounded loop until kernel raises ChildProcessError
        while not reap_exhausted and time.monotonic() < reap_deadline:
            desc_kill, _ = list_owned_descendants(sup_pid, proc_root=proc_root)
            for dpid, dst, _ in desc_kill:
                tracked_identities.setdefault(dpid, dst)
            if child_start_time is not None:
                cs = read_proc_stat(child_pid, proc_root=proc_root)
                if cs.status == "ALIVE" and cs.start_time == child_start_time:
                    try:
                        os.killpg(child_pid, signal.SIGKILL)
                    except OSError:
                        pass
            for dpid, dst, _ in reversed(desc_kill):
                safe_signal_pid(dpid, dst, signal.SIGKILL, proc_root=proc_root)

            # Drain all reaped children
            while True:
                try:
                    wpid, wstatus = os.waitpid(-1, os.WNOHANG)
                    if wpid > 0:
                        _record_wait(wpid, wstatus)
                        continue
                    break
                except ChildProcessError:
                    reap_exhausted = True
                    break
            if not reap_exhausted:
                time.sleep(0.02)
    else:
        # Normal completion path: double-check reap exhaustion
        if not reap_exhausted:
            reap_deadline = time.monotonic() + reap_timeout_sec
            while time.monotonic() < reap_deadline:
                try:
                    wpid, wstatus = os.waitpid(-1, os.WNOHANG)
                    if wpid > 0:
                        _record_wait(wpid, wstatus)
                        continue
                    time.sleep(0.02)
                except ChildProcessError:
                    reap_exhausted = True
                    break

    # 6. Truthful final observation: NEVER turn a deadline expiry or unreadable /proc into quiescent=True
    remaining_desc, obs_ok = list_owned_descendants(sup_pid, proc_root=proc_root)
    remaining_records = [{"pid": p, "start_time": st, "state": s} for p, st, s in remaining_desc]
    quiescent = bool(subreaper_ok and reap_exhausted and obs_ok and len(remaining_records) == 0 and direct_exited)

    if not quiescent:
        final_status = "UNCERTAIN"
    elif cancel_requested:
        final_status = "CANCELLED"
    elif timed_out:
        final_status = "TIMED_OUT"
    else:
        final_status = "CHILD_EXITED"

    # Ensure every tracked descendant is recorded in children list for kernel verification on abandon
    recorded_children = [
        {
            "pid": pid,
            "pgid": child_pid if pid == child_pid else None,
            "start_time": st,
            "role": "direct_child" if pid == child_pid else "descendant",
        }
        for pid, st in sorted(tracked_identities.items())
    ]

    duration_sec = round(time.monotonic() - started_mono, 4)
    _update_ext_state(
        {
            "status": final_status,
            "quiescent": quiescent,
            "reap_exhausted": reap_exhausted,
            "observation_ok": obs_ok,
            "remaining_descendants": remaining_records,
            "children": recorded_children,
            "reaped_children": sorted(reaped.values(), key=lambda item: item["pid"]),
            "direct_exit_code": direct_exit_code,
            "direct_signal": direct_signal,
            "duration_sec": duration_sec,
            "completed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
    )

    return 0 if final_status == "CHILD_EXITED" else 1


# --- Stage 2: extract ---


def _classify_child_failure(exit_code: Optional[int], stderr_text: str, stdout_text: str) -> str:
    """Classify failure into a safe static enum code without ever exposing raw text/secrets."""
    combined = (stderr_text + "\n" + stdout_text).lower()
    if any(tok in combined for tok in ("quota", "rate limit", "limit exceeded", "429", "credits")):
        return "AGY_QUOTA_OR_CREDITS_FAILURE"
    if any(tok in combined for tok in ("auth", "unauthenticated", "login", "unauthorized", "401", "403")):
        return "AGY_AUTH_FAILURE"
    if any(tok in combined for tok in ("denied", "permission")):
        return "AGY_PERMISSION_DENIED"
    return "AGY_CHILD_NONZERO_EXIT"


def extract(config: JobConfig, run_id: str) -> Dict[str, Any]:
    """
    Stage 2: Under short flock + persistent claim, admit exactly one AGY extraction child
    (or revalidate and reuse immutable completed receipt), run dedicated subreaper supervisor,
    validate envelope + S1 structured output/quotes/taxonomy, and return compact redacted receipt.
    """
    validate_run_id(run_id)
    claim_path = config.state_dir / "active_claim.json"
    tags_path = (config.code_root / TAXONOMY_REL).resolve()
    template_path = (config.code_root / PROMPT_TEMPLATE_REL).resolve()
    schema_json = canonical_schema_json()
    schema_sha256 = sha256_bytes(schema_json.encode("utf-8"))

    boot_id = get_boot_id(config.proc_root)
    ctrl_pid = os.getpid()
    ctrl_stat = read_proc_stat(ctrl_pid, config.proc_root)
    if ctrl_stat.status != "ALIVE" or ctrl_stat.start_time is None:
        raise WatchlistJobError("UNREADABLE_CONTROLLER_IDENTITY", "Cannot read controller start identity")

    # 1. Under short state_lock: validate claim, run/asset/input integrity BEFORE importing any S1 module
    with state_lock(config.state_dir, timeout_sec=config.lock_timeout_sec):
        if not claim_path.exists():
            raise WatchlistJobError("NO_MATCHING_ACTIVE_CLAIM", "No active run claim exists", {"run_id": run_id})
        claim = read_json_safe(claim_path, config.state_dir, error_code="CORRUPT_ACTIVE_CLAIM")
        if claim.get("run_id") != run_id:
            raise WatchlistJobError("NO_MATCHING_ACTIVE_CLAIM", "Active claim belongs to a different run", {"run_id": run_id})

        run_dir, run_data, manifest = _load_and_verify_run_inputs(config, run_id)
        evidence_dir = Path(run_data["evidence_dir"])
        _reject_symlink_chain(evidence_dir, run_dir)
        if not evidence_dir.resolve().is_relative_to(run_dir.resolve()):
            raise WatchlistJobError("PATH_ESCAPE", "Evidence directory escapes run directory", {"run_id": run_id})
        ensure_private_dir(evidence_dir)

        # Explicit complete-empty discovery -> NO_CHANGE without inference
        if run_data.get("status") == "NO_CHANGE" and run_data.get("empty_discovery") is True:
            return sanitize_receipt(
                {
                    "status": "NO_CHANGE",
                    "run_id": run_id,
                    "video_count": 0,
                    "ticker_count": 0,
                    "skipped_inference": True,
                    "manifest_sha256": run_data["manifest_sha256"],
                }
            )

        if run_data.get("status") != "PREPARED":
            raise WatchlistJobError("RUN_NOT_PREPARED", "Run is not in PREPARED state", {"run_id": run_id})

        # Code identities already verified by _load_and_verify_run_inputs; now safely load verified S1 validator
        extractor_mod = _load_s1_module(
            config.code_root,
            "update_pipeline/scripts/run_agent_extraction.py",
            "run_agent_extraction",
            expected_sha256=run_data["code_identities"]["update_pipeline/scripts/run_agent_extraction.py"],
        )

        ext_state_path = run_dir / "extraction_state.json"
        receipt_path = run_dir / "extraction_receipt.json"
        extraction_path = run_dir / "extraction.json"

        # Check existing extraction state: immutable success re-entry vs refusal
        if ext_state_path.exists():
            ext_state = read_json_safe(ext_state_path, run_dir, error_code="CORRUPT_EXTRACTION_STATE")
            if ext_state.get("run_id") != run_id:
                raise WatchlistJobError("CORRUPT_EXTRACTION_STATE", "Extraction state run_id mismatch", {"run_id": run_id})
            if ext_state.get("status") == "COMPLETED":
                _, receipt, _, _ = _verify_completed_extraction_bundle(
                    config, run_dir, run_data, manifest, extractor_mod
                )
                reused = dict(receipt)
                reused["reused_receipt"] = True
                return sanitize_receipt(reused)
            raise WatchlistJobError(
                "EXTRACTION_ALREADY_ATTEMPTED",
                "Extraction already active, interrupted, or failed; manual CoS disposition required",
                {"run_id": run_id},
            )

        # Verify AGY executable (preserving valid symlink launcher while recording resolved target + SHA-256)
        agy_exe, agy_resolved, agy_sha256 = verify_executable(config.agy_executable)
        rendered_prompt = render_extraction_prompt(
            template_path,
            config.code_root,
            run_id=run_id,
            manifest_path=Path(run_data["manifest_path"]),
            taxonomy_path=tags_path,
            videos=manifest["videos"],
            schema_json=schema_json,
        )
        prompt_bytes = rendered_prompt.encode("utf-8")
        prompt_sha256 = sha256_bytes(prompt_bytes)
        atomic_write_bytes(evidence_dir / "rendered_prompt.md", prompt_bytes, mode=0o600)

        cmd = build_agy_command(agy_exe, schema_json, rendered_prompt)

        # Persist launch intent BEFORE releasing state_lock (closes all spawn race/gap windows)
        atomic_write_json(
            ext_state_path,
            {
                "run_id": run_id,
                "status": "LAUNCHING",
                "boot_id": boot_id,
                "controller_pid": ctrl_pid,
                "controller_start_time": ctrl_stat.start_time,
                "requested_model": AGY_MODEL,
                "requested_effort": AGY_EFFORT,
                "executable": str(agy_exe),
                "executable_resolved_path": str(agy_resolved),
                "executable_sha256": agy_sha256,
                "manifest_sha256": run_data["manifest_sha256"],
                "prompt_sha256": prompt_sha256,
                "schema_sha256": schema_sha256,
                "started_at": config.now_fn().astimezone(datetime.timezone.utc).isoformat(),
                "quiescent": False,
                "reap_exhausted": False,
            },
            mode=0o600,
        )

    # 2. Prepare minimal sanitized child environment (no GEMINI_API_KEY, no credential dumping)
    child_env: Dict[str, str] = {}
    for env_key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TERM", "PYTHONPATH"):
        if env_key in os.environ:
            child_env[env_key] = os.environ[env_key]

    spec_path = evidence_dir / "supervisor_spec.json"
    atomic_write_json(
        spec_path,
        {
            "state_dir": str(config.state_dir.resolve()),
            "run_id": run_id,
            "evidence_dir": str(evidence_dir.resolve()),
            "cmd": cmd,
            "executable_resolved_path": str(agy_resolved),
            "executable_sha256": agy_sha256,
            "timeout_sec": float(config.watchdog_timeout_sec),
            "reap_timeout_sec": float(config.reap_timeout_sec),
            "lock_timeout_sec": float(config.lock_timeout_sec),
            "proc_root": str(config.proc_root),
            "child_env": child_env,
        },
        mode=0o600,
    )

    # 3. Launch dedicated supervisor subprocess (foreground-controlled, forwards SIGTERM)
    sup_cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "_supervise", "--spec", str(spec_path)]
    sup_proc = subprocess.Popen(sup_cmd, cwd=str(evidence_dir), shell=False)
    sup_start_time = read_proc_stat(sup_proc.pid, config.proc_root).start_time

    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _forward_sigterm(signum: int, _frame: Any) -> None:
        if sup_start_time is not None:
            safe_signal_pid(sup_proc.pid, sup_start_time, signal.SIGTERM, proc_root=config.proc_root)

    try:
        signal.signal(signal.SIGTERM, _forward_sigterm)
        sup_wait_budget = config.watchdog_timeout_sec + config.reap_timeout_sec + 10.0
        try:
            sup_rc = sup_proc.wait(timeout=sup_wait_budget)
        except subprocess.TimeoutExpired:
            # Supervisor itself hung past total budget; do NOT fabricate quiescence
            if sup_start_time is not None:
                safe_signal_pid(sup_proc.pid, sup_start_time, signal.SIGTERM, proc_root=config.proc_root)
            try:
                sup_proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            raise WatchlistJobError("SUPERVISOR_WAIT_EXPIRED", "Supervisor exceeded bounded wait", {"run_id": run_id})
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)

    # 4. Read back supervisor terminal state
    ext_state = read_json_safe(ext_state_path, run_dir, error_code="CORRUPT_EXTRACTION_STATE")
    sup_status = ext_state.get("status")
    quiescent = bool(ext_state.get("quiescent"))
    reap_exhausted = bool(ext_state.get("reap_exhausted"))

    def _record_failed_extraction(error_code: str, new_status: Optional[str] = None) -> None:
        with state_lock(config.state_dir, timeout_sec=config.lock_timeout_sec):
            cur = read_json_safe(ext_state_path, run_dir, error_code="CORRUPT_EXTRACTION_STATE")
            if new_status is not None:
                cur["status"] = new_status
            cur["error_code"] = error_code
            atomic_write_json(ext_state_path, cur, mode=0o600)
            failed_receipt = sanitize_receipt(
                {
                    "status": "FAILED",
                    "error_code": error_code,
                    "run_id": run_id,
                    "requested_model": AGY_MODEL,
                    "requested_effort": AGY_EFFORT,
                    "prompt_sha256": prompt_sha256,
                    "schema_sha256": schema_sha256,
                    "manifest_sha256": run_data["manifest_sha256"],
                    "child_exit_code": cur.get("direct_exit_code"),
                    "duration_sec": cur.get("duration_sec"),
                    "quiescent": bool(cur.get("quiescent")),
                    "reap_exhausted": bool(cur.get("reap_exhausted")),
                }
            )
            atomic_write_json(receipt_path, failed_receipt, mode=0o600)

    if sup_status in ("TIMED_OUT", "CANCELLED", "FAILED_PRIMITIVE", "UNCERTAIN") or not quiescent or sup_rc != 0:
        code_map = {
            "TIMED_OUT": "EXTRACTION_TIMED_OUT",
            "CANCELLED": "EXTRACTION_CANCELLED",
            "FAILED_PRIMITIVE": "SUPERVISOR_PRIMITIVE_FAILED",
            "UNCERTAIN": "EXTRACTION_UNCERTAIN",
        }
        err_code = code_map.get(str(sup_status), "SUPERVISOR_FAILED")
        _record_failed_extraction(err_code)
        raise WatchlistJobError(
            err_code,
            "Extraction did not complete cleanly; claim retained",
            {
                "run_id": run_id,
                "quiescent": quiescent,
                "reap_exhausted": reap_exhausted,
                "duration_sec": ext_state.get("duration_sec"),
            },
        )

    # 5. Inspect restricted raw stdout/stderr and validate AGY envelope + structured_output
    stdout_path = evidence_dir / "agy_stdout.raw"
    stderr_path = evidence_dir / "agy_stderr.raw"
    raw_stdout = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.exists() else ""
    raw_stderr = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""

    child_exit_code = ext_state.get("direct_exit_code")
    child_signal = ext_state.get("direct_signal")
    if child_exit_code != 0 or child_signal is not None:
        err_code = _classify_child_failure(child_exit_code, raw_stderr, raw_stdout)
        _record_failed_extraction(err_code, new_status="FAILED_CHILD")
        raise WatchlistJobError(
            err_code,
            "AGY child exited non-zero; raw output restricted to evidence directory",
            {"run_id": run_id, "child_exit_code": child_exit_code, "quiescent": quiescent},
        )

    # Strict JSON envelope parse (no prose/markdown salvage!)
    try:
        envelope = json.loads(raw_stdout)
    except Exception:
        _record_failed_extraction("MALFORMED_ENVELOPE_JSON", new_status="INVALID_OUTPUT")
        raise WatchlistJobError("MALFORMED_ENVELOPE_JSON", "AGY stdout is not valid JSON envelope", {"run_id": run_id})

    if not isinstance(envelope, dict):
        _record_failed_extraction("MALFORMED_ENVELOPE_TYPE", new_status="INVALID_OUTPUT")
        raise WatchlistJobError("MALFORMED_ENVELOPE_TYPE", "AGY envelope must be a JSON object", {"run_id": run_id})

    env_status = envelope.get("status")
    if env_status != "SUCCESS":
        err_code = "ENVELOPE_STATUS_NOT_SUCCESS"
        if isinstance(env_status, str):
            upper = env_status.upper()
            if "DENIED" in upper:
                err_code = "AGY_PERMISSION_DENIED"
            elif "QUOTA" in upper or "CREDIT" in upper:
                err_code = "AGY_QUOTA_OR_CREDITS_FAILURE"
            elif "AUTH" in upper:
                err_code = "AGY_AUTH_FAILURE"
        _record_failed_extraction(err_code, new_status="INVALID_OUTPUT")
        raise WatchlistJobError(err_code, "AGY envelope status was not SUCCESS", {"run_id": run_id})

    # Explicit exit-0 soft-denial rejection (e.g., denied_actions non-empty or malformed)
    if "denied_actions" in envelope:
        denied_actions = envelope.get("denied_actions")
        if denied_actions is not None:
            if not isinstance(denied_actions, list):
                _record_failed_extraction("AGY_MALFORMED_DENIED_ACTIONS", new_status="INVALID_OUTPUT")
                raise WatchlistJobError(
                    "AGY_MALFORMED_DENIED_ACTIONS",
                    "AGY envelope contained malformed denied_actions field; claim retained",
                    {"run_id": run_id},
                )
            if len(denied_actions) > 0:
                _record_failed_extraction("AGY_SOFT_DENIAL", new_status="INVALID_OUTPUT")
                raise WatchlistJobError(
                    "AGY_SOFT_DENIAL",
                    "AGY envelope reported denied_actions despite exit 0 / SUCCESS; claim retained",
                    {"run_id": run_id, "denied_action_count": len(denied_actions)},
                )

    structured_output = envelope.get("structured_output")
    if not isinstance(structured_output, dict):
        # Explicitly NEVER fall back to envelope["response"] prose
        _record_failed_extraction("MISSING_STRUCTURED_OUTPUT", new_status="INVALID_OUTPUT")
        raise WatchlistJobError(
            "MISSING_STRUCTURED_OUTPUT",
            "AGY envelope missing structured_output dict; prose salvage forbidden",
            {"run_id": run_id},
        )

    # Reuse S1 deterministic validator (enforces exact keys, run_id, videos_reviewed, quotes, symbols, taxonomy)
    try:
        formatted_yaml_data = extractor_mod.validate_and_format_watchlist(structured_output, manifest, tags_path)
    except Exception:
        _record_failed_extraction("EXTRACTION_VALIDATION_FAILED", new_status="INVALID_OUTPUT")
        raise WatchlistJobError(
            "EXTRACTION_VALIDATION_FAILED",
            "Structured output failed S1 schema/quote/taxonomy/coverage validation",
            {"run_id": run_id},
        )

    # 6. Atomically save validated extraction.json and merger-input extracted_tickers.yaml (0600)
    atomic_write_json(extraction_path, structured_output, mode=0o600)
    extraction_sha256 = sha256_file(extraction_path, allowed_root=run_dir)

    formatted_yaml_path = run_dir / "extracted_tickers.yaml"
    formatted_yaml_bytes = yaml.safe_dump(formatted_yaml_data, sort_keys=False).encode("utf-8")
    atomic_write_bytes(formatted_yaml_path, formatted_yaml_bytes, mode=0o600)
    formatted_yaml_sha256 = sha256_bytes(formatted_yaml_bytes)

    # Strictly classify child-reported telemetry using fixed allowlists (never copy arbitrary strings)
    observed_model, observed_model_status, observed_effort, observed_effort_status = _classify_observed_telemetry(envelope)
    conversation_id = envelope.get("conversation_id")
    usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}

    compact_receipt = sanitize_receipt(
        {
            "status": "COMPLETED",
            "run_id": run_id,
            "video_count": len(manifest["videos"]),
            "ticker_count": len(structured_output["tickers"]),
            "extraction_path": str(extraction_path.resolve()),
            "extraction_sha256": extraction_sha256,
            "formatted_yaml_path": str(formatted_yaml_path.resolve()),
            "formatted_yaml_sha256": formatted_yaml_sha256,
            "manifest_sha256": run_data["manifest_sha256"],
            "prompt_sha256": prompt_sha256,
            "schema_sha256": schema_sha256,
            "executable_resolved_path": str(agy_resolved),
            "executable_sha256": agy_sha256,
            "requested_model": AGY_MODEL,
            "requested_effort": AGY_EFFORT,
            "observed_model": observed_model,
            "observed_model_status": observed_model_status,
            "observed_effort": observed_effort,
            "observed_effort_status": observed_effort_status,
            "conversation_id": conversation_id,
            "usage": usage,
            "duration_sec": ext_state.get("duration_sec"),
            "child_exit_code": child_exit_code,
            "quiescent": quiescent,
            "reap_exhausted": reap_exhausted,
            "reused_receipt": False,
        }
    )

    with state_lock(config.state_dir, timeout_sec=config.lock_timeout_sec):
        cur = read_json_safe(ext_state_path, run_dir, error_code="CORRUPT_EXTRACTION_STATE")
        cur["status"] = "COMPLETED"
        cur["extraction_sha256"] = extraction_sha256
        cur["formatted_yaml_sha256"] = formatted_yaml_sha256
        atomic_write_json(ext_state_path, cur, mode=0o600)
        atomic_write_json(receipt_path, compact_receipt, mode=0o600)

    return compact_receipt


# --- Stage 3: finalize ---


def _default_write_candidate(staged_file: Path, target_file: Path) -> None:
    """Atomically write staged candidate bytes to target_file in worktree without leaving temp files."""
    fd, tmp_name = tempfile.mkstemp(prefix=".cand-", suffix=".tmp", dir=str(target_file.parent))
    try:
        with os.fdopen(fd, "wb") as out_fh:
            out_fh.write(staged_file.read_bytes())
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp_name, target_file)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _check_worktree_allowlist(worktree: Path, allowed_paths: Set[str]) -> List[str]:
    porcelain = _run_git(worktree, ["status", "--porcelain", "--untracked-files=all"]).stdout
    changed = _parse_porcelain_paths(porcelain)
    disallowed = [p for p in changed if p not in allowed_paths]
    if disallowed:
        raise WatchlistJobError("UNEXPECTED_WORKTREE_ARTIFACTS", "Worktree contains unauthorized files")
    return changed


def finalize(config: JobConfig, run_id: str) -> Dict[str, Any]:
    """
    Stage 3: Revalidate extraction & identities, run S1 real merger in isolated data worktree,
    stage & verify both candidate YAMLs, preserve manual fields & no-op bytes, check allowlist,
    and persist immutable result.json. Complete-empty (NO_CHANGE) and semantic no-op (NO_OP)
    runs finish coverage/claim bookkeeping atomically here with zero publication side effects.
    """
    validate_run_id(run_id)
    claim_path = config.state_dir / "active_claim.json"
    tags_path = (config.code_root / TAXONOMY_REL).resolve()

    with state_lock(config.state_dir, timeout_sec=config.lock_timeout_sec):
        # Verify code/asset/input identities strictly BEFORE importing any S1 module
        run_dir, run_data, manifest = _load_and_verify_run_inputs(config, run_id)
        finalize_state_path = run_dir / "finalize_state.json"
        result_path = run_dir / "result.json"

        if claim_path.exists():
            claim = read_json_safe(claim_path, config.state_dir, error_code="CORRUPT_ACTIVE_CLAIM")
            if claim.get("run_id") != run_id:
                raise WatchlistJobError("NO_MATCHING_ACTIVE_CLAIM", "Active claim belongs to a different run", {"run_id": run_id})
        else:
            # Allow idempotent reentry ONLY for terminal NO_CHANGE / NO_OP runs whose claim was already released
            if not finalize_state_path.exists():
                raise WatchlistJobError("NO_MATCHING_ACTIVE_CLAIM", "No active run claim exists", {"run_id": run_id})
            peek_fin = read_json_safe(finalize_state_path, run_dir, error_code="CORRUPT_FINALIZE_STATE")
            if peek_fin.get("run_id") != run_id or peek_fin.get("status") not in ("NO_CHANGE", "NO_OP"):
                raise WatchlistJobError("NO_MATCHING_ACTIVE_CLAIM", "No active run claim exists", {"run_id": run_id})

        extractor_mod = _load_s1_module(
            config.code_root,
            "update_pipeline/scripts/run_agent_extraction.py",
            "run_agent_extraction",
            expected_sha256=run_data["code_identities"]["update_pipeline/scripts/run_agent_extraction.py"],
        )
        merge_mod = _load_s1_module(
            config.code_root,
            "update_pipeline/scripts/merge_watchlists.py",
            "merge_watchlists",
            expected_sha256=run_data["code_identities"]["update_pipeline/scripts/merge_watchlists.py"],
        )
        worktree = Path(run_data["worktree_path"])
        if not worktree.exists() or worktree.is_symlink():
            raise WatchlistJobError("WORKTREE_MISSING", "Isolated worktree missing or invalid", {"run_id": run_id})

        # Verify worktree HEAD matches base_commit
        wt_head = _run_git(worktree, ["rev-parse", "HEAD"]).stdout.strip()
        if wt_head != run_data.get("base_commit"):
            raise WatchlistJobError("WORKTREE_HEAD_DRIFT", "Worktree HEAD does not match prepared base_commit", {"run_id": run_id})

        flip_wt = worktree / FLIPCHARTS_REL
        ga_wt = worktree / GREP_ALPHA_REL
        check_safe_path(flip_wt, worktree, must_exist=True)
        check_safe_path(ga_wt, worktree, must_exist=True)

        allowed_after = set(ALLOWED_PUBLISH_PATHS) | set(config.allowed_untracked)
        baseline_hashes = run_data["baseline_hashes"]

        # Always verify backups exist outside worktree and match baseline hashes (initial AND re-entry!)
        _verify_backups(run_dir, run_data, run_id)

        # Re-entry check: refuse interrupted partial pair; fully revalidate backups/extraction/receipt/prompt/candidates
        if finalize_state_path.exists():
            fin_state = read_json_safe(finalize_state_path, run_dir, error_code="CORRUPT_FINALIZE_STATE")
            if fin_state.get("run_id") != run_id:
                raise WatchlistJobError("CORRUPT_FINALIZE_STATE", "finalize_state.json run_id mismatch", {"run_id": run_id})
            if fin_state.get("status") == "WRITING":
                raise WatchlistJobError(
                    "INTERRUPTED_FINALIZATION",
                    "Previous finalize was interrupted mid-write; partial pair cannot succeed on re-entry",
                    {"run_id": run_id},
                )
            fin_status = fin_state.get("status")
            if fin_status in ("FINALIZED", "NO_CHANGE", "NO_OP"):
                cur_hashes = {
                    FLIPCHARTS_REL: sha256_file(flip_wt, allowed_root=worktree),
                    GREP_ALPHA_REL: sha256_file(ga_wt, allowed_root=worktree),
                }
                if cur_hashes != fin_state.get("candidate_hashes"):
                    raise WatchlistJobError(
                        "CANDIDATE_HASH_MISMATCH",
                        "Worktree candidate YAML hashes do not match stored finalization result",
                        {"run_id": run_id},
                    )
                ext_state_re: Optional[Dict[str, Any]] = None
                payload_re: Optional[Dict[str, Any]] = None
                if fin_status in ("FINALIZED", "NO_OP"):
                    ext_state_re, receipt_re, payload_re, _ = _verify_completed_extraction_bundle(
                        config, run_dir, run_data, manifest, extractor_mod
                    )
                    if (
                        fin_state.get("extraction_sha256") != ext_state_re["extraction_sha256"]
                        or fin_state.get("formatted_yaml_sha256") != ext_state_re["formatted_yaml_sha256"]
                        or receipt_re.get("extraction_sha256") != ext_state_re["extraction_sha256"]
                    ):
                        raise WatchlistJobError(
                            "RESULT_BINDING_MISMATCH",
                            "Stored finalization state does not match verified extraction bindings",
                            {"run_id": run_id},
                        )

                # Confirm candidate YAMLs remain parseable without rewriting anything
                merge_mod.merge_flipcharts_watchlist(merge_mod.load_yaml(str(flip_wt)), {"tickers": []})
                merge_mod.merge_grep_alpha_watchlist(merge_mod.load_yaml(str(ga_wt)), {"tickers": []})
                _check_worktree_allowlist(worktree, allowed_after if fin_status == "FINALIZED" else set(config.allowed_untracked))

                if fin_status in ("NO_CHANGE", "NO_OP"):
                    if cur_hashes != baseline_hashes:
                        raise WatchlistJobError("CANDIDATE_HASH_MISMATCH", "NO_CHANGE/NO_OP candidates differ from baseline", {"run_id": run_id})
                    # Replay-safe completion: ensure coverage advanced & claim released BEFORE returning True
                    _ensure_coverage_advanced(config.state_dir, run_data, outcome=fin_status)
                    _ensure_claim_released(claim_path, config.state_dir, run_id)
                    had_result = result_path.exists()
                    if had_result:
                        stored = read_json_safe(result_path, run_dir, error_code="CORRUPT_RESULT_RECORD")
                        if (
                            stored.get("run_id") != run_id
                            or stored.get("status") != fin_status
                            or stored.get("base_commit") != run_data.get("base_commit")
                            or stored.get("manifest_sha256") != run_data.get("manifest_sha256")
                            or stored.get("baseline_hashes") != baseline_hashes
                            or stored.get("candidate_hashes") != cur_hashes
                        ):
                            raise WatchlistJobError("RESULT_BINDING_MISMATCH", "Stored result bindings mismatch", {"run_id": run_id})
                        if fin_status == "NO_OP" and ext_state_re is not None:
                            if (
                                stored.get("extraction_sha256") != ext_state_re["extraction_sha256"]
                                or stored.get("formatted_yaml_sha256") != ext_state_re["formatted_yaml_sha256"]
                                or stored.get("prompt_sha256") != ext_state_re["prompt_sha256"]
                            ):
                                raise WatchlistJobError("RESULT_BINDING_MISMATCH", "Stored NO_OP result extraction bindings mismatch", {"run_id": run_id})
                        reused = dict(stored)
                        reused["coverage_advanced"] = True
                        reused["claim_released"] = True
                        reused["skipped_publication"] = True
                        reused["reused_result"] = True
                        return sanitize_receipt(reused)
                    rebuilt: Dict[str, Any] = {
                        "status": fin_status,
                        "run_id": run_id,
                        "changed": False,
                        "changed_files": [],
                        "video_count": 0 if fin_status == "NO_CHANGE" else len(manifest["videos"]),
                        "ticker_count": 0 if fin_status == "NO_CHANGE" else len((payload_re or {}).get("tickers", [])),
                        "base_commit": run_data["base_commit"],
                        "baseline_hashes": baseline_hashes,
                        "candidate_hashes": cur_hashes,
                        "manifest_sha256": run_data["manifest_sha256"],
                        "result_path": str(result_path.resolve()),
                        "skipped_publication": True,
                        "coverage_advanced": True,
                        "claim_released": True,
                        "reused_result": False,
                    }
                    if fin_status == "NO_OP" and ext_state_re is not None:
                        rebuilt["prompt_sha256"] = ext_state_re["prompt_sha256"]
                        rebuilt["extraction_sha256"] = ext_state_re["extraction_sha256"]
                        rebuilt["formatted_yaml_sha256"] = ext_state_re["formatted_yaml_sha256"]
                    rebuilt_clean = sanitize_receipt(rebuilt)
                    atomic_write_json(result_path, rebuilt_clean, mode=0o600)
                    return rebuilt_clean

                # FINALIZED reentry
                stored = read_json_safe(result_path, run_dir, error_code="CORRUPT_RESULT_RECORD")
                if stored.get("run_id") != run_id or stored.get("status") != fin_status:
                    raise WatchlistJobError("CORRUPT_RESULT_RECORD", "Stored result run_id/status mismatch", {"run_id": run_id})
                if (
                    stored.get("base_commit") != run_data.get("base_commit")
                    or stored.get("manifest_sha256") != run_data.get("manifest_sha256")
                    or stored.get("baseline_hashes") != baseline_hashes
                    or stored.get("candidate_hashes") != cur_hashes
                ):
                    raise WatchlistJobError("RESULT_BINDING_MISMATCH", "Stored result baseline/manifest bindings mismatch", {"run_id": run_id})
                if ext_state_re is not None and (
                    stored.get("extraction_sha256") != ext_state_re["extraction_sha256"]
                    or stored.get("formatted_yaml_sha256") != ext_state_re["formatted_yaml_sha256"]
                    or stored.get("prompt_sha256") != ext_state_re["prompt_sha256"]
                ):
                    raise WatchlistJobError(
                        "RESULT_BINDING_MISMATCH",
                        "Stored finalization result does not match verified extraction bindings",
                        {"run_id": run_id},
                    )
                reused = dict(stored)
                reused["reused_result"] = True
                return sanitize_receipt(reused)
            raise WatchlistJobError("INVALID_FINALIZE_STATE", "Finalize is in an unexpected state", {"run_id": run_id})

        # Verify worktree is pristine before merge (only explicitly trusted untracked allowed)
        _check_worktree_allowlist(worktree, set(config.allowed_untracked))
        if sha256_file(flip_wt, allowed_root=worktree) != baseline_hashes[FLIPCHARTS_REL]:
            raise WatchlistJobError("BASELINE_DRIFT", "Worktree FlipCharts YAML drifted before finalize", {"run_id": run_id})
        if sha256_file(ga_wt, allowed_root=worktree) != baseline_hashes[GREP_ALPHA_REL]:
            raise WatchlistJobError("BASELINE_DRIFT", "Worktree IDB_top_50 YAML drifted before finalize", {"run_id": run_id})

        # Handle explicit empty-discovery NO_CHANGE run: complete bookkeeping replay-safely here (no inference, no publish)
        if run_data.get("status") == "NO_CHANGE" and run_data.get("empty_discovery") is True:
            atomic_write_json(
                finalize_state_path,
                {
                    "run_id": run_id,
                    "status": "NO_CHANGE",
                    "candidate_hashes": dict(baseline_hashes),
                    "completed_at": config.now_fn().astimezone(datetime.timezone.utc).isoformat(),
                },
                mode=0o600,
            )
            _ensure_coverage_advanced(config.state_dir, run_data, outcome="NO_CHANGE")
            _ensure_claim_released(claim_path, config.state_dir, run_id)
            no_change_result = sanitize_receipt(
                {
                    "status": "NO_CHANGE",
                    "run_id": run_id,
                    "changed": False,
                    "changed_files": [],
                    "video_count": 0,
                    "ticker_count": 0,
                    "base_commit": run_data["base_commit"],
                    "baseline_hashes": baseline_hashes,
                    "candidate_hashes": dict(baseline_hashes),
                    "manifest_sha256": run_data["manifest_sha256"],
                    "result_path": str(result_path.resolve()),
                    "skipped_publication": True,
                    "coverage_advanced": True,
                    "claim_released": True,
                    "reused_result": False,
                }
            )
            atomic_write_json(result_path, no_change_result, mode=0o600)
            return no_change_result

        # Nonempty run: verify extraction completed and revalidate full bundle via shared validator
        ext_state, receipt, payload, formatted = _verify_completed_extraction_bundle(
            config, run_dir, run_data, manifest, extractor_mod
        )

        # Run S1 real merger functions
        flip_existing = merge_mod.load_yaml(str(flip_wt))
        ga_existing = merge_mod.load_yaml(str(ga_wt))
        flip_merged = merge_mod.merge_flipcharts_watchlist(flip_existing, formatted)
        ga_merged = merge_mod.merge_grep_alpha_watchlist(ga_existing, formatted)

        # Preserve exact bytes on semantic no-op and complete bookkeeping replay-safely here (zero publish side effects)
        if flip_merged == flip_existing and ga_merged == ga_existing:
            atomic_write_json(
                finalize_state_path,
                {
                    "run_id": run_id,
                    "status": "NO_OP",
                    "candidate_hashes": dict(baseline_hashes),
                    "extraction_sha256": ext_state["extraction_sha256"],
                    "formatted_yaml_sha256": ext_state["formatted_yaml_sha256"],
                    "prompt_sha256": ext_state["prompt_sha256"],
                    "completed_at": config.now_fn().astimezone(datetime.timezone.utc).isoformat(),
                },
                mode=0o600,
            )
            _ensure_coverage_advanced(config.state_dir, run_data, outcome="NO_OP")
            _ensure_claim_released(claim_path, config.state_dir, run_id)
            noop_result = sanitize_receipt(
                {
                    "status": "NO_OP",
                    "run_id": run_id,
                    "changed": False,
                    "changed_files": [],
                    "video_count": len(manifest["videos"]),
                    "ticker_count": len(payload["tickers"]),
                    "base_commit": run_data["base_commit"],
                    "baseline_hashes": baseline_hashes,
                    "candidate_hashes": dict(baseline_hashes),
                    "manifest_sha256": run_data["manifest_sha256"],
                    "prompt_sha256": ext_state["prompt_sha256"],
                    "extraction_sha256": ext_state["extraction_sha256"],
                    "formatted_yaml_sha256": ext_state["formatted_yaml_sha256"],
                    "result_path": str(result_path.resolve()),
                    "skipped_publication": True,
                    "coverage_advanced": True,
                    "claim_released": True,
                    "reused_result": False,
                }
            )
            atomic_write_json(result_path, noop_result, mode=0o600)
            return noop_result

        # Stage both candidate YAML documents outside the worktree and verify read-back first
        candidates_dir = ensure_private_dir(run_dir / "candidates")
        staged_pairs: List[Tuple[str, Path, Path, Any]] = []
        for rel, target_path, merged_data, existing_data in (
            (FLIPCHARTS_REL, flip_wt, flip_merged, flip_existing),
            (GREP_ALPHA_REL, ga_wt, ga_merged, ga_existing),
        ):
            if merged_data == existing_data:
                continue
            staged_path = candidates_dir / Path(rel).name
            dumped = yaml.safe_dump(merged_data, sort_keys=False).encode("utf-8")
            atomic_write_bytes(staged_path, dumped, mode=0o600)
            if merge_mod.load_yaml(str(staged_path)) != merged_data:
                raise WatchlistJobError("CANDIDATE_READBACK_FAILED", f"Staged YAML failed read-back: {rel}", {"run_id": run_id})
            staged_pairs.append((rel, staged_path, target_path, merged_data))

        # Mark WRITING durably BEFORE replacing the worktree pair (detects partial-pair interruption!)
        atomic_write_json(
            finalize_state_path,
            {
                "run_id": run_id,
                "status": "WRITING",
                "started_at": config.now_fn().astimezone(datetime.timezone.utc).isoformat(),
                "expected_files": [rel for rel, _, _, _ in staged_pairs],
                "written_files": [],
            },
            mode=0o600,
        )

        writer = config.write_candidate_fn or _default_write_candidate
        written_rels: List[str] = []
        for rel, staged_path, target_path, merged_data in staged_pairs:
            try:
                writer(staged_path, target_path)
            except Exception as exc:
                atomic_write_json(
                    finalize_state_path,
                    {
                        "run_id": run_id,
                        "status": "WRITING",
                        "interrupted": True,
                        "written_files": written_rels,
                        "failed_file": rel,
                    },
                    mode=0o600,
                )
                raise WatchlistJobError(
                    "FINALIZE_WRITE_INTERRUPTED",
                    "Candidate YAML write interrupted; partial pair cannot succeed",
                    {"run_id": run_id},
                ) from exc
            if merge_mod.load_yaml(str(target_path)) != merged_data:
                raise WatchlistJobError("CANDIDATE_READBACK_FAILED", f"Written YAML failed read-back: {rel}", {"run_id": run_id})
            written_rels.append(rel)

        # Verify worktree diff allowlist (only the two watchlists may differ, zero extra artifacts)
        changed_files = _check_worktree_allowlist(worktree, allowed_after)
        diff_names = [
            line.strip()
            for line in _run_git(worktree, ["diff", "--name-only"]).stdout.splitlines()
            if line.strip()
        ]
        if not set(diff_names).issubset(set(ALLOWED_PUBLISH_PATHS)):
            raise WatchlistJobError("UNEXPECTED_WORKTREE_ARTIFACTS", "Unauthorized files modified in worktree", {"run_id": run_id})

        candidate_hashes = {
            FLIPCHARTS_REL: sha256_file(flip_wt, allowed_root=worktree),
            GREP_ALPHA_REL: sha256_file(ga_wt, allowed_root=worktree),
        }

        final_result = sanitize_receipt(
            {
                "status": "FINALIZED",
                "run_id": run_id,
                "changed": True,
                "changed_files": sorted(set(diff_names) | set(written_rels)),
                "video_count": len(manifest["videos"]),
                "ticker_count": len(payload["tickers"]),
                "base_commit": run_data["base_commit"],
                "baseline_hashes": baseline_hashes,
                "candidate_hashes": candidate_hashes,
                "manifest_sha256": run_data["manifest_sha256"],
                "prompt_sha256": ext_state["prompt_sha256"],
                "extraction_sha256": ext_state["extraction_sha256"],
                "formatted_yaml_sha256": ext_state["formatted_yaml_sha256"],
                "result_path": str(result_path.resolve()),
                "reused_result": False,
            }
        )
        atomic_write_json(result_path, final_result, mode=0o600)
        atomic_write_json(
            finalize_state_path,
            {
                "run_id": run_id,
                "status": "FINALIZED",
                "completed_at": config.now_fn().astimezone(datetime.timezone.utc).isoformat(),
                "candidate_hashes": candidate_hashes,
                "extraction_sha256": ext_state["extraction_sha256"],
                "formatted_yaml_sha256": ext_state["formatted_yaml_sha256"],
                "prompt_sha256": ext_state["prompt_sha256"],
                "written_files": written_rels,
            },
            mode=0o600,
        )
        return final_result


# --- Stage 4: publish (Deterministic S3 Two-File Allowlisted Publisher) ---


def _resolve_base_branch(base_ref: str, remote_name: str) -> str:
    if base_ref in ("master", f"{remote_name}/master"):
        return "master"
    raise WatchlistJobError("INVALID_BASE_BRANCH", "Publication base branch must be master")


def _run_gh(
    gh_exe: Path,
    args: Sequence[str],
    *,
    cwd: Path,
    evidence_dir: Path,
    label: str,
    run_id: str,
    error_code: str,
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [str(gh_exe), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=30,
        shell=False,
    )
    if proc.returncode != 0:
        raw_path = evidence_dir / f"{label}_err.raw"
        combined = f"EXIT={proc.returncode}\n---STDOUT---\n{proc.stdout}\n---STDERR---\n{proc.stderr}\n"
        atomic_write_bytes(raw_path, combined.encode("utf-8", errors="replace"), mode=0o600)
        raise WatchlistJobError(error_code, f"GitHub CLI {label} failed; raw output restricted", {"run_id": run_id})
    return proc


def _verify_pr_readback(
    gh_exe: Path,
    github_repo: str,
    pr_ref: str,
    *,
    branch_name: str,
    commit_sha: str,
    expected_files: Sequence[str],
    cwd: Path,
    evidence_dir: Path,
    run_id: str,
) -> Tuple[int, str, str, List[str]]:
    proc = _run_gh(
        gh_exe,
        [
            "pr",
            "view",
            str(pr_ref),
            "--repo",
            github_repo,
            "--json",
            "number,url,state,baseRefName,headRefName,headRefOid,files,mergedAt",
        ],
        cwd=cwd,
        evidence_dir=evidence_dir,
        label="gh_pr_view",
        run_id=run_id,
        error_code="PR_VERIFICATION_FAILED",
    )
    try:
        pr = json.loads(proc.stdout)
    except Exception as exc:
        raise WatchlistJobError("PR_VERIFICATION_FAILED", "Invalid PR view JSON", {"run_id": run_id}) from exc
    if not isinstance(pr, dict):
        raise WatchlistJobError("PR_VERIFICATION_FAILED", "PR view payload must be an object", {"run_id": run_id})

    pr_state = str(pr.get("state") or "").upper()
    merged_at = pr.get("mergedAt")
    clean_url = _sanitize_github_pr_url(pr.get("url"))
    if pr_state == "CLOSED" and not merged_at:
        raise WatchlistJobError(
            "PR_CLOSED_WITHOUT_MERGE",
            "PR was closed without merge; CoS disposition required",
            {"run_id": run_id, "pending_pr_url": clean_url},
        )
    if pr_state not in ("OPEN", "MERGED") and not merged_at:
        raise WatchlistJobError("PR_VERIFICATION_FAILED", "Unexpected PR state", {"run_id": run_id})
    if merged_at:
        pr_state = "MERGED"

    if pr.get("baseRefName") != "master":
        raise WatchlistJobError("PR_VERIFICATION_FAILED", "PR base branch is not master", {"run_id": run_id})
    if pr.get("headRefName") != branch_name:
        raise WatchlistJobError("PR_VERIFICATION_FAILED", "PR head branch mismatch", {"run_id": run_id})
    head_oid = pr.get("headRefOid")
    if not isinstance(head_oid, str) or not HEX_HASH_RE.fullmatch(head_oid) or head_oid != commit_sha:
        raise WatchlistJobError(
            "PR_VERIFICATION_FAILED",
            "PR head commit SHA missing, malformed, or mismatch",
            {"run_id": run_id},
        )
    if clean_url is None:
        raise WatchlistJobError("PR_VERIFICATION_FAILED", "PR URL failed sanitization", {"run_id": run_id})
    pr_number = pr.get("number")
    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        raise WatchlistJobError("PR_VERIFICATION_FAILED", "Invalid PR number", {"run_id": run_id})

    raw_files = pr.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise WatchlistJobError("PR_VERIFICATION_FAILED", "PR file list missing or empty", {"run_id": run_id})
    pr_files: List[str] = []
    for item in raw_files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise WatchlistJobError("PR_VERIFICATION_FAILED", "Malformed PR file entry", {"run_id": run_id})
        pr_files.append(item["path"])
    if not set(pr_files).issubset(set(ALLOWED_PUBLISH_PATHS)) or set(pr_files) != set(expected_files):
        raise WatchlistJobError("PR_VERIFICATION_FAILED", "PR files do not match allowlisted commit", {"run_id": run_id})

    return pr_number, clean_url, pr_state, sorted(pr_files)


def _load_deferred_upcoming(state_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Load and strictly validate durable deferred upcoming broadcasts; refuse corrupt state."""
    path = state_dir / "deferred_upcoming.json"
    if not path.exists():
        return {}
    raw = read_json_safe(path, state_dir, error_code="CORRUPT_DEFERRED_UPCOMING_STATE")
    if raw.get("version") != 1 or not isinstance(raw.get("videos"), list):
        raise WatchlistJobError(
            "CORRUPT_DEFERRED_UPCOMING_STATE",
            "deferred_upcoming.json has invalid version or shape",
        )
    out: Dict[str, Dict[str, Any]] = {}
    for item in raw["videos"]:
        if not isinstance(item, dict):
            raise WatchlistJobError("CORRUPT_DEFERRED_UPCOMING_STATE", "Invalid deferred entry")
        vid = item.get("video_id")
        title = item.get("title")
        published = item.get("published")
        link = item.get("link")
        reason = item.get("deferral_reason")
        if (
            not isinstance(vid, str)
            or not VIDEO_ID_RE.fullmatch(vid)
            or vid in out
            or not isinstance(title, str)
            or not title.strip()
            or not isinstance(published, str)
            or not isinstance(link, str)
            or reason != "UPCOMING_LIVE_EVENT"
        ):
            raise WatchlistJobError("CORRUPT_DEFERRED_UPCOMING_STATE", "Malformed deferred video record")
        try:
            pub_iso = _parse_utc_iso(published).isoformat()
        except Exception as exc:
            raise WatchlistJobError("CORRUPT_DEFERRED_UPCOMING_STATE", "Invalid deferred published timestamp") from exc
        out[vid] = {**item, "published": pub_iso}
    return out


def _update_deferred_upcoming(state_dir: Path, run_data: Dict[str, Any]) -> None:
    """Atomically remove resolved deferred videos and upsert newly deferred upcoming videos."""
    deferred_new = run_data.get("deferred_videos") or []
    resolved_ids = set(run_data.get("resolved_deferred_video_ids") or [])
    if not deferred_new and not resolved_ids:
        return
    current = _load_deferred_upcoming(state_dir)
    for vid in resolved_ids:
        current.pop(vid, None)
    for item in deferred_new:
        vid = item["video_id"]
        prev = current.get(vid)
        current[vid] = {
            "video_id": vid,
            "title": item["title"],
            "published": item["published"],
            "link": item["link"],
            "deferral_reason": "UPCOMING_LIVE_EVENT",
            "first_deferred_at": prev["first_deferred_at"] if prev and "first_deferred_at" in prev else item["deferred_at"],
            "last_deferred_at": item["deferred_at"],
            "source_run_id": item["source_run_id"],
        }
    atomic_write_json(
        state_dir / "deferred_upcoming.json",
        {"version": 1, "videos": [current[k] for k in sorted(current.keys())]},
        mode=0o600,
    )
    verified = _load_deferred_upcoming(state_dir)
    for item in deferred_new:
        if item["video_id"] not in verified:
            raise WatchlistJobError("DEFERRED_STATE_WRITE_UNVERIFIED", "Deferred upcoming read-back mismatch")
    for vid in resolved_ids:
        if vid in verified and not any(item["video_id"] == vid for item in deferred_new):
            raise WatchlistJobError("DEFERRED_STATE_WRITE_UNVERIFIED", "Resolved deferred video still present")


def _advance_coverage(
    state_dir: Path,
    run_data: Dict[str, Any],
    *,
    outcome: str,
    branch_name: Optional[str] = None,
    pr_number: Optional[int] = None,
    pr_url: Optional[str] = None,
    commit_sha: Optional[str] = None,
) -> None:
    cov_payload: Dict[str, Any] = {
        "last_covered_until": run_data["window_end"],
        "last_run_id": run_data["run_id"],
        "outcome": outcome,
    }
    if branch_name is not None:
        cov_payload["last_branch_name"] = branch_name
    if pr_number is not None:
        cov_payload["last_pr_number"] = pr_number
    if pr_url is not None:
        cov_payload["last_pr_url"] = pr_url
    if commit_sha is not None:
        cov_payload["last_commit_sha"] = commit_sha
    atomic_write_json(state_dir / "coverage.json", cov_payload, mode=0o600)


def _ensure_coverage_advanced(
    state_dir: Path,
    run_data: Dict[str, Any],
    *,
    outcome: str,
    branch_name: Optional[str] = None,
    pr_number: Optional[int] = None,
    pr_url: Optional[str] = None,
    commit_sha: Optional[str] = None,
) -> bool:
    """
    Replay-safe coverage persistence under state_lock:
    - Never overwrites a newer run's coverage window.
    - Reads back disk state to confirm coverage is at or beyond this run's window_end.
    """
    run_id = run_data["run_id"]
    target_end = run_data["window_end"]
    target_dt = _parse_utc_iso(target_end)
    cov_path = state_dir / "coverage.json"

    if cov_path.exists():
        cov = read_json_safe(cov_path, state_dir, error_code="CORRUPT_COVERAGE_STATE")
        cur_end = cov.get("last_covered_until")
        cur_run = cov.get("last_run_id")
        if isinstance(cur_end, str):
            cur_dt = _parse_utc_iso(cur_end)
            if cur_run == run_id and cur_end == target_end:
                _update_deferred_upcoming(state_dir, run_data)
                return True
            if cur_run is not None and cur_run != run_id and cur_dt >= target_dt:
                # A newer or equal run already owns coverage; never regress or overwrite it
                return True

    _advance_coverage(
        state_dir,
        run_data,
        outcome=outcome,
        branch_name=branch_name,
        pr_number=pr_number,
        pr_url=pr_url,
        commit_sha=commit_sha,
    )
    verified = read_json_safe(cov_path, state_dir, error_code="CORRUPT_COVERAGE_STATE")
    if verified.get("last_run_id") != run_id or verified.get("last_covered_until") != target_end:
        raise WatchlistJobError("COVERAGE_WRITE_UNVERIFIED", "Coverage read-back mismatch", {"run_id": run_id})
    _update_deferred_upcoming(state_dir, run_data)
    return True


def _ensure_claim_released(claim_path: Path, state_dir: Path, run_id: str) -> bool:
    """
    Replay-safe claim release under state_lock:
    - Only unlinks active_claim.json when it belongs to this exact run_id.
    - Refuses with NO_MATCHING_ACTIVE_CLAIM if a different/newer run holds the claim.
    """
    if claim_path.exists():
        claim = read_json_safe(claim_path, state_dir, error_code="CORRUPT_ACTIVE_CLAIM")
        if claim.get("run_id") != run_id:
            raise WatchlistJobError(
                "NO_MATCHING_ACTIVE_CLAIM",
                "Active claim belongs to a different run; refusing to release",
                {"run_id": run_id},
            )
        claim_path.unlink()
        if claim_path.exists():
            raise WatchlistJobError("CLAIM_RELEASE_FAILED", "Active claim still present after unlink", {"run_id": run_id})
    return True


def _verify_stored_publication_receipt(
    config: JobConfig,
    run_dir: Path,
    run_data: Dict[str, Any],
    manifest: Dict[str, Any],
    pub_receipt_path: Path,
    extractor_mod: Any,
    claim_path: Path,
) -> Dict[str, Any]:
    run_id = run_data["run_id"]
    stored = read_json_safe(pub_receipt_path, run_dir, error_code="CORRUPT_PUBLICATION_RECEIPT")
    pub_status = stored.get("status")
    if stored.get("run_id") != run_id or pub_status not in ("PUBLISHED", "NO_CHANGE", "NO_OP"):
        raise WatchlistJobError("CORRUPT_PUBLICATION_RECEIPT", "Stored publication receipt invalid", {"run_id": run_id})

    fin_state = read_json_safe(run_dir / "finalize_state.json", run_dir, error_code="CORRUPT_FINALIZE_STATE")
    result_doc = read_json_safe(run_dir / "result.json", run_dir, error_code="CORRUPT_RESULT_RECORD")
    if (
        result_doc.get("run_id") != run_id
        or result_doc.get("base_commit") != run_data.get("base_commit")
        or result_doc.get("manifest_sha256") != run_data.get("manifest_sha256")
        or stored.get("base_commit") != run_data.get("base_commit")
        or stored.get("candidate_hashes") != result_doc.get("candidate_hashes")
        or stored.get("candidate_hashes") != fin_state.get("candidate_hashes")
    ):
        raise WatchlistJobError("PUBLICATION_BINDING_MISMATCH", "Stored publication receipt bindings mismatch", {"run_id": run_id})

    if pub_status in ("PUBLISHED", "NO_OP"):
        ext_state, _, _, _ = _verify_completed_extraction_bundle(config, run_dir, run_data, manifest, extractor_mod)
        if result_doc.get("extraction_sha256") != ext_state["extraction_sha256"]:
            raise WatchlistJobError("PUBLICATION_BINDING_MISMATCH", "Stored publication extraction binding mismatch", {"run_id": run_id})

    pub_state: Optional[Dict[str, Any]] = None
    if pub_status == "PUBLISHED":
        pub_state = read_json_safe(run_dir / "publication_state.json", run_dir, error_code="CORRUPT_PUBLICATION_STATE")
        if (
            pub_state.get("status") != "PUBLISHED"
            or pub_state.get("run_id") != run_id
            or pub_state.get("commit_sha") != stored.get("commit_sha")
            or pub_state.get("branch_name") != stored.get("branch_name")
            or pub_state.get("pr_url") != stored.get("pr_url")
            or not _sanitize_github_pr_url(stored.get("pr_url"))
        ):
            raise WatchlistJobError("PUBLICATION_BINDING_MISMATCH", "Stored publication state/receipt mismatch", {"run_id": run_id})

    # Never blindly trust stored booleans: verify and finish this run's coverage & claim truthfully on disk
    _ensure_coverage_advanced(
        config.state_dir,
        run_data,
        outcome=pub_status,
        branch_name=pub_state.get("branch_name") if pub_state else None,
        pr_number=pub_state.get("pr_number") if pub_state else None,
        pr_url=pub_state.get("pr_url") if pub_state else None,
        commit_sha=pub_state.get("commit_sha") if pub_state else None,
    )
    _ensure_claim_released(claim_path, config.state_dir, run_id)

    reused = dict(stored)
    reused["coverage_advanced"] = True
    reused["claim_released"] = True
    reused["reused_receipt"] = True
    return sanitize_receipt(reused)


def _complete_published_bookkeeping(
    config: JobConfig,
    run_data: Dict[str, Any],
    result_doc: Dict[str, Any],
    pub_state: Dict[str, Any],
    pub_receipt_path: Path,
    claim_path: Path,
    *,
    reused_receipt: bool = False,
) -> Dict[str, Any]:
    """
    Replay-safe terminal bookkeeping for a verified PUBLISHED run under state_lock:
    1. Ensure coverage.json advanced (without overwriting any newer run).
    2. Ensure matching active_claim.json unlinked (never unlinking another run's claim).
    3. Persist publication_receipt.json LAST only after disk truth is verified.
    """
    run_id = run_data["run_id"]
    _ensure_coverage_advanced(
        config.state_dir,
        run_data,
        outcome="PUBLISHED",
        branch_name=pub_state["branch_name"],
        pr_number=pub_state["pr_number"],
        pr_url=pub_state["pr_url"],
        commit_sha=pub_state["commit_sha"],
    )
    _ensure_claim_released(claim_path, config.state_dir, run_id)
    receipt = sanitize_receipt(
        {
            "status": "PUBLISHED",
            "run_id": run_id,
            "published": True,
            "skipped_publication": False,
            "changed": True,
            "changed_files": pub_state["verified_files"],
            "video_count": result_doc.get("video_count", 0),
            "ticker_count": result_doc.get("ticker_count", 0),
            "base_commit": pub_state["base_commit"],
            "commit_sha": pub_state["commit_sha"],
            "branch_name": pub_state["branch_name"],
            "github_repo": pub_state["github_repo"],
            "pr_number": pub_state["pr_number"],
            "pr_url": pub_state["pr_url"],
            "pr_state": pub_state.get("pr_state", "OPEN"),
            "baseline_hashes": run_data["baseline_hashes"],
            "candidate_hashes": pub_state["candidate_hashes"],
            "coverage_advanced": True,
            "claim_released": True,
            "reused_receipt": reused_receipt,
            "publication_receipt_path": str(pub_receipt_path.resolve()),
        }
    )
    atomic_write_json(pub_receipt_path, receipt, mode=0o600)
    return receipt


def _verify_staged_blobs_match(worktree: Path, staged_paths: Sequence[str], expected_hashes: Dict[str, str], run_id: str) -> None:
    """Verify every staged index blob matches the expected candidate SHA-256."""
    for rel in staged_paths:
        proc = subprocess.run(
            ["git", "-C", str(worktree), "show", f":{rel}"],
            capture_output=True,
            timeout=30,
            shell=False,
        )
        if proc.returncode != 0 or sha256_bytes(proc.stdout) != expected_hashes.get(rel):
            raise WatchlistJobError(
                "DIRTY_STAGED_WORKTREE",
                "Staged index content does not match verified run candidate",
                {"run_id": run_id},
            )


def publish(config: JobConfig, run_id: str) -> Dict[str, Any]:
    """
    Stage 4: Deterministic two-file allowlisted publisher with candidate/base/hash verification,
    remote base drift check, fixed branch and commit template, remote head & PR read-back,
    same-run recovery, coverage advancement, and atomic claim release.
    """
    validate_run_id(run_id)
    claim_path = config.state_dir / "active_claim.json"

    with state_lock(config.state_dir, timeout_sec=config.lock_timeout_sec):
        run_dir, run_data, manifest = _load_and_verify_run_inputs(config, run_id)
        _verify_backups(run_dir, run_data, run_id)

        extractor_mod = _load_s1_module(
            config.code_root,
            "update_pipeline/scripts/run_agent_extraction.py",
            "run_agent_extraction",
            expected_sha256=run_data["code_identities"]["update_pipeline/scripts/run_agent_extraction.py"],
        )
        merge_mod = _load_s1_module(
            config.code_root,
            "update_pipeline/scripts/merge_watchlists.py",
            "merge_watchlists",
            expected_sha256=run_data["code_identities"]["update_pipeline/scripts/merge_watchlists.py"],
        )

        pub_receipt_path = run_dir / "publication_receipt.json"
        pub_state_path = run_dir / "publication_state.json"
        finalize_state_path = run_dir / "finalize_state.json"
        result_path = run_dir / "result.json"

        # 1. Check claim vs completed-publication / terminal-no-op same-run reentry
        if claim_path.exists():
            claim = read_json_safe(claim_path, config.state_dir, error_code="CORRUPT_ACTIVE_CLAIM")
            if claim.get("run_id") != run_id:
                raise WatchlistJobError("NO_MATCHING_ACTIVE_CLAIM", "Active claim belongs to a different run", {"run_id": run_id})
        else:
            if pub_receipt_path.exists():
                return _verify_stored_publication_receipt(
                    config, run_dir, run_data, manifest, pub_receipt_path, extractor_mod, claim_path
                )
            # Allow replay if PUBLISHED state was durably saved (e.g. crashed before publication_receipt.json)
            # or if finalize already completed a terminal NO_CHANGE / NO_OP run.
            has_published_state = False
            if pub_state_path.exists():
                peek_pub = read_json_safe(pub_state_path, run_dir, error_code="CORRUPT_PUBLICATION_STATE")
                has_published_state = peek_pub.get("run_id") == run_id and peek_pub.get("status") == "PUBLISHED"
            has_terminal_noop = False
            if finalize_state_path.exists():
                peek_fin = read_json_safe(finalize_state_path, run_dir, error_code="CORRUPT_FINALIZE_STATE")
                has_terminal_noop = peek_fin.get("run_id") == run_id and peek_fin.get("status") in ("NO_CHANGE", "NO_OP")
            if not has_published_state and not has_terminal_noop:
                raise WatchlistJobError("NO_MATCHING_ACTIVE_CLAIM", "No active run claim exists", {"run_id": run_id})

        if pub_receipt_path.exists():
            return _verify_stored_publication_receipt(
                config, run_dir, run_data, manifest, pub_receipt_path, extractor_mod, claim_path
            )

        # 2. Verify finalize completed cleanly and bindings match
        if not finalize_state_path.exists() or not result_path.exists():
            raise WatchlistJobError("FINALIZE_NOT_COMPLETED", "Finalize must complete before publish", {"run_id": run_id})

        fin_state = read_json_safe(finalize_state_path, run_dir, error_code="CORRUPT_FINALIZE_STATE")
        if fin_state.get("run_id") != run_id:
            raise WatchlistJobError("CORRUPT_FINALIZE_STATE", "finalize_state.json run_id mismatch", {"run_id": run_id})
        if fin_state.get("status") == "WRITING":
            raise WatchlistJobError("INTERRUPTED_FINALIZATION", "Interrupted finalize cannot publish", {"run_id": run_id})
        fin_status = fin_state.get("status")
        if fin_status not in ("FINALIZED", "NO_CHANGE", "NO_OP"):
            raise WatchlistJobError("FINALIZE_NOT_COMPLETED", "Unexpected finalize status", {"run_id": run_id})

        result_doc = read_json_safe(result_path, run_dir, error_code="CORRUPT_RESULT_RECORD")
        baseline_hashes = run_data["baseline_hashes"]
        if (
            result_doc.get("run_id") != run_id
            or result_doc.get("status") != fin_status
            or result_doc.get("base_commit") != run_data.get("base_commit")
            or result_doc.get("manifest_sha256") != run_data.get("manifest_sha256")
            or result_doc.get("baseline_hashes") != baseline_hashes
            or result_doc.get("candidate_hashes") != fin_state.get("candidate_hashes")
        ):
            raise WatchlistJobError("RESULT_BINDING_MISMATCH", "Stored finalization result bindings mismatch", {"run_id": run_id})

        if fin_status in ("FINALIZED", "NO_OP"):
            ext_state, _, _, _ = _verify_completed_extraction_bundle(config, run_dir, run_data, manifest, extractor_mod)
            if (
                result_doc.get("extraction_sha256") != ext_state["extraction_sha256"]
                or fin_state.get("extraction_sha256") != ext_state["extraction_sha256"]
            ):
                raise WatchlistJobError("RESULT_BINDING_MISMATCH", "Finalize extraction hash mismatch", {"run_id": run_id})

        # 3. Verify worktree, candidate hashes, and YAML parseability
        worktree = Path(run_data["worktree_path"])
        if not worktree.exists() or worktree.is_symlink():
            raise WatchlistJobError("WORKTREE_MISSING", "Isolated worktree missing or invalid", {"run_id": run_id})
        flip_wt = worktree / FLIPCHARTS_REL
        ga_wt = worktree / GREP_ALPHA_REL
        check_safe_path(flip_wt, worktree, must_exist=True)
        check_safe_path(ga_wt, worktree, must_exist=True)

        cur_hashes = {
            FLIPCHARTS_REL: sha256_file(flip_wt, allowed_root=worktree),
            GREP_ALPHA_REL: sha256_file(ga_wt, allowed_root=worktree),
        }
        if cur_hashes != result_doc.get("candidate_hashes"):
            raise WatchlistJobError("CANDIDATE_HASH_MISMATCH", "Worktree candidates tampered since finalize", {"run_id": run_id})
        merge_mod.merge_flipcharts_watchlist(merge_mod.load_yaml(str(flip_wt)), {"tickers": []})
        merge_mod.merge_grep_alpha_watchlist(merge_mod.load_yaml(str(ga_wt)), {"tickers": []})

        evidence_dir = Path(run_data["evidence_dir"])
        ensure_private_dir(evidence_dir)

        # 4. Handle NO_CHANGE / NO_OP cleanly: zero commits, zero push, zero PR; replay-safe coverage -> claim -> receipt
        if fin_status in ("NO_CHANGE", "NO_OP"):
            if cur_hashes != baseline_hashes:
                raise WatchlistJobError("CANDIDATE_HASH_MISMATCH", "NO_CHANGE/NO_OP candidates differ from baseline", {"run_id": run_id})
            _check_worktree_allowlist(worktree, set(config.allowed_untracked))
            staged_now = [p for p in _run_git(worktree, ["diff", "--cached", "--name-only"]).stdout.splitlines() if p.strip()]
            if staged_now:
                raise WatchlistJobError("DIRTY_STAGED_WORKTREE", "Unexpected staged changes in NO_CHANGE/NO_OP worktree", {"run_id": run_id})
            _ensure_coverage_advanced(config.state_dir, run_data, outcome=fin_status)
            _ensure_claim_released(claim_path, config.state_dir, run_id)
            receipt = sanitize_receipt(
                {
                    "status": fin_status,
                    "run_id": run_id,
                    "published": False,
                    "skipped_publication": True,
                    "changed": False,
                    "changed_files": [],
                    "video_count": result_doc.get("video_count", 0),
                    "ticker_count": result_doc.get("ticker_count", 0),
                    "base_commit": run_data["base_commit"],
                    "baseline_hashes": baseline_hashes,
                    "candidate_hashes": cur_hashes,
                    "coverage_advanced": True,
                    "claim_released": True,
                    "reused_receipt": False,
                    "publication_receipt_path": str(pub_receipt_path.resolve()),
                }
            )
            atomic_write_json(pub_receipt_path, receipt, mode=0o600)
            return receipt

        # 4b. Replay-safe completion if publication_state.json is already PUBLISHED (e.g. crashed at coverage/claim/receipt)
        if pub_state_path.exists():
            existing_pub_state = read_json_safe(pub_state_path, run_dir, error_code="CORRUPT_PUBLICATION_STATE")
            if existing_pub_state.get("status") == "PUBLISHED":
                if (
                    existing_pub_state.get("run_id") != run_id
                    or existing_pub_state.get("base_commit") != run_data.get("base_commit")
                    or existing_pub_state.get("candidate_hashes") != cur_hashes
                    or not _sanitize_github_pr_url(existing_pub_state.get("pr_url"))
                ):
                    raise WatchlistJobError("PUBLICATION_STATE_MISMATCH", "Stored PUBLISHED state mismatch", {"run_id": run_id})
                return _complete_published_bookkeeping(
                    config, run_data, result_doc, existing_pub_state, pub_receipt_path, claim_path, reused_receipt=False
                )

        # 5. Validate explicit GitHub repository, remote name, base branch, branch name, and gh executable
        if not config.github_repo:
            raise WatchlistJobError("MISSING_GITHUB_REPO", "Explicit --github-repo owner/repo is required for publication", {"run_id": run_id})
        if not isinstance(config.github_repo, str) or not GITHUB_REPO_RE.fullmatch(config.github_repo):
            raise WatchlistJobError("INVALID_GITHUB_REPO", "github_repo must match owner/repo", {"run_id": run_id})
        if not isinstance(config.remote_name, str) or not REMOTE_NAME_RE.fullmatch(config.remote_name):
            raise WatchlistJobError("INVALID_REMOTE_NAME", "Invalid git remote name", {"run_id": run_id})
        base_branch = _resolve_base_branch(run_data.get("base_ref", config.base_ref), config.remote_name)
        branch_name = f"automated/watchlist-refresh-{run_id}"
        if branch_name == base_branch or not BRANCH_NAME_RE.fullmatch(branch_name):
            raise WatchlistJobError("INVALID_BRANCH_NAME", "Invalid publication branch name", {"run_id": run_id})

        gh_exe = _resolve_gh_executable(config.gh_executable)
        base_commit = run_data["base_commit"]
        expected_changed_files = sorted(result_doc.get("changed_files") or [])
        if not expected_changed_files or not set(expected_changed_files).issubset(set(ALLOWED_PUBLISH_PATHS)):
            raise WatchlistJobError("INVALID_CHANGED_FILES", "Finalized changed_files invalid or empty", {"run_id": run_id})

        commit_date = _parse_utc_iso(run_data["window_end"]).strftime("%Y-%m-%d")
        commit_message = f"{PUBLISH_COMMIT_PREFIX}{commit_date}"

        # 6. Re-fetch remote master and verify zero remote base drift before committing/pushing/PRing
        _run_git(worktree, ["fetch", "--quiet", config.remote_name, f"refs/heads/{base_branch}"])
        remote_master_sha = _run_git(worktree, ["rev-parse", "--verify", "FETCH_HEAD^{commit}"]).stdout.strip()
        if remote_master_sha != base_commit:
            raise WatchlistJobError(
                "REMOTE_BASE_DRIFT",
                "Remote master moved since prepare; refusing to rebase or force-push",
                {"run_id": run_id, "base_commit": base_commit},
            )

        # 7. Create or resume deterministic local commit (never force-checkout, never stage extras)
        pub_state: Optional[Dict[str, Any]] = None
        if pub_state_path.exists():
            pub_state = read_json_safe(pub_state_path, run_dir, error_code="CORRUPT_PUBLICATION_STATE")
            if (
                pub_state.get("run_id") != run_id
                or pub_state.get("branch_name") != branch_name
                or pub_state.get("base_commit") != base_commit
                or pub_state.get("candidate_hashes") != cur_hashes
                or pub_state.get("github_repo") != config.github_repo
            ):
                raise WatchlistJobError("PUBLICATION_STATE_MISMATCH", "Stored publication_state.json mismatch", {"run_id": run_id})

        if pub_state is not None and pub_state.get("status") in ("COMMITTED", "PUSHED", "PR_VERIFICATION_FAILED"):
            commit_sha = str(pub_state.get("commit_sha") or "")
            if not HEX_HASH_RE.fullmatch(commit_sha):
                raise WatchlistJobError("CORRUPT_PUBLICATION_STATE", "Invalid stored commit_sha", {"run_id": run_id})
            wt_head = _run_git(worktree, ["rev-parse", "HEAD"]).stdout.strip()
            if wt_head != commit_sha:
                raise WatchlistJobError("WORKTREE_HEAD_DRIFT", "Worktree HEAD does not match stored commit_sha", {"run_id": run_id})
            wt_parent = _run_git(worktree, ["rev-parse", "HEAD^"]).stdout.strip()
            if wt_parent != base_commit:
                raise WatchlistJobError("WORKTREE_HEAD_DRIFT", "Committed parent does not match base_commit", {"run_id": run_id})
            _check_worktree_allowlist(worktree, set(config.allowed_untracked))
            committed_files = sorted(
                p.strip()
                for p in _run_git(worktree, ["diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha]).stdout.splitlines()
                if p.strip()
            )
            if set(committed_files) != set(expected_changed_files) or not set(committed_files).issubset(set(ALLOWED_PUBLISH_PATHS)):
                raise WatchlistJobError("UNEXPECTED_COMMITTED_FILES", "Committed files do not match allowlist", {"run_id": run_id})
        elif pub_state is not None and pub_state.get("status") == "PREPARING_COMMIT":
            # F03: Recover strictly verified run-owned Git transition (post-commit or mid-stage/branch interruption)
            if (
                pub_state.get("commit_message") != commit_message
                or sorted(pub_state.get("changed_files") or []) != expected_changed_files
            ):
                raise WatchlistJobError("PUBLICATION_STATE_MISMATCH", "PREPARING_COMMIT bindings mismatch", {"run_id": run_id})
            cur_branch_proc = _run_git(worktree, ["symbolic-ref", "--short", "-q", "HEAD"], check=False)
            cur_branch = cur_branch_proc.stdout.strip() if cur_branch_proc.returncode == 0 else ""
            wt_head = _run_git(worktree, ["rev-parse", "HEAD"]).stdout.strip()

            if wt_head != base_commit:
                # Commit already happened before COMMITTED state write succeeded -> verify every invariant before adopting!
                if cur_branch != branch_name:
                    raise WatchlistJobError("WORKTREE_HEAD_DRIFT", "Worktree branch does not match run-owned branch", {"run_id": run_id})
                if _run_git(worktree, ["rev-parse", "HEAD^"]).stdout.strip() != base_commit:
                    raise WatchlistJobError("WORKTREE_HEAD_DRIFT", "Committed parent does not match base_commit", {"run_id": run_id})
                actual_msg = _run_git(worktree, ["log", "-1", "--format=%s", wt_head]).stdout.strip()
                if actual_msg != commit_message:
                    raise WatchlistJobError("COMMIT_VERIFICATION_FAILED", "Committed message does not match run template", {"run_id": run_id})
                _check_worktree_allowlist(worktree, set(config.allowed_untracked))
                committed_files = sorted(
                    p.strip()
                    for p in _run_git(worktree, ["diff-tree", "--no-commit-id", "--name-only", "-r", wt_head]).stdout.splitlines()
                    if p.strip()
                )
                if committed_files != expected_changed_files or not set(committed_files).issubset(set(ALLOWED_PUBLISH_PATHS)):
                    raise WatchlistJobError("UNEXPECTED_COMMITTED_FILES", "Committed files do not match allowlist", {"run_id": run_id})
                commit_sha = wt_head
            else:
                # Interrupted before commit completed: verify branch & run-owned staging only, then finish commit
                if cur_branch not in ("", branch_name):
                    raise WatchlistJobError("WORKTREE_HEAD_DRIFT", "Worktree is on an unrelated branch", {"run_id": run_id})
                allowed_after = set(ALLOWED_PUBLISH_PATHS) | set(config.allowed_untracked)
                _check_worktree_allowlist(worktree, allowed_after)
                staged_now = sorted(
                    p.strip() for p in _run_git(worktree, ["diff", "--cached", "--name-only"]).stdout.splitlines() if p.strip()
                )
                if not set(staged_now).issubset(set(expected_changed_files)):
                    raise WatchlistJobError("DIRTY_STAGED_WORKTREE", "Worktree contains unrelated staged files", {"run_id": run_id})
                if staged_now:
                    _verify_staged_blobs_match(worktree, staged_now, cur_hashes, run_id)
                if cur_branch == "":
                    branch_ref = _run_git(worktree, ["rev-parse", "--verify", f"refs/heads/{branch_name}"], check=False)
                    if branch_ref.returncode == 0:
                        if branch_ref.stdout.strip() != base_commit:
                            raise WatchlistJobError("WORKTREE_HEAD_DRIFT", "Existing branch does not point to base_commit", {"run_id": run_id})
                        _run_git(worktree, ["checkout", branch_name])
                    else:
                        _run_git(worktree, ["checkout", "-b", branch_name])
                _run_git(worktree, ["add", "--", *expected_changed_files])
                staged_after = sorted(
                    p.strip() for p in _run_git(worktree, ["diff", "--cached", "--name-only"]).stdout.splitlines() if p.strip()
                )
                if staged_after != expected_changed_files or not set(staged_after).issubset(set(ALLOWED_PUBLISH_PATHS)):
                    raise WatchlistJobError("UNEXPECTED_STAGED_FILES", "Staged files do not match allowlist", {"run_id": run_id})
                _verify_staged_blobs_match(worktree, staged_after, cur_hashes, run_id)
                commit_args = ["commit", "-m", commit_message]
                has_name = _run_git(worktree, ["config", "--get", "user.name"], check=False).returncode == 0
                has_email = _run_git(worktree, ["config", "--get", "user.email"], check=False).returncode == 0
                if not has_name or not has_email:
                    commit_args = [
                        "-c", "user.name=Watchlist Automation",
                        "-c", "user.email=watchlist-automation@localhost",
                        *commit_args,
                    ]
                _run_git(worktree, commit_args)
                commit_sha = _run_git(worktree, ["rev-parse", "HEAD"]).stdout.strip()
                if _run_git(worktree, ["rev-parse", "HEAD^"]).stdout.strip() != base_commit:
                    raise WatchlistJobError("COMMIT_VERIFICATION_FAILED", "Commit parent does not match base_commit", {"run_id": run_id})
                committed_files = sorted(
                    p.strip()
                    for p in _run_git(worktree, ["diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha]).stdout.splitlines()
                    if p.strip()
                )
                if committed_files != expected_changed_files:
                    raise WatchlistJobError("COMMIT_VERIFICATION_FAILED", "Committed file set mismatch", {"run_id": run_id})

            pub_state.update(
                {
                    "status": "COMMITTED",
                    "commit_sha": commit_sha,
                    "changed_files": committed_files,
                    "updated_at": config.now_fn().astimezone(datetime.timezone.utc).isoformat(),
                }
            )
            atomic_write_json(pub_state_path, pub_state, mode=0o600)
        else:
            # Fresh publication from pristine finalized worktree
            wt_head = _run_git(worktree, ["rev-parse", "HEAD"]).stdout.strip()
            if wt_head != base_commit:
                raise WatchlistJobError("WORKTREE_HEAD_DRIFT", "Worktree HEAD does not match prepared base_commit", {"run_id": run_id})
            pre_staged = [p.strip() for p in _run_git(worktree, ["diff", "--cached", "--name-only"]).stdout.splitlines() if p.strip()]
            if pre_staged:
                raise WatchlistJobError("DIRTY_STAGED_WORKTREE", "Worktree has unexpected pre-staged files", {"run_id": run_id})
            allowed_after = set(ALLOWED_PUBLISH_PATHS) | set(config.allowed_untracked)
            _check_worktree_allowlist(worktree, allowed_after)
            diff_names = sorted(
                p.strip() for p in _run_git(worktree, ["diff", "--name-only"]).stdout.splitlines() if p.strip()
            )
            if not diff_names or set(diff_names) != set(expected_changed_files) or not set(diff_names).issubset(set(ALLOWED_PUBLISH_PATHS)):
                raise WatchlistJobError("UNEXPECTED_WORKTREE_ARTIFACTS", "Worktree diff does not match finalized allowlist", {"run_id": run_id})
            if _run_git(worktree, ["rev-parse", "--verify", f"refs/heads/{branch_name}"], check=False).returncode == 0:
                raise WatchlistJobError("WORKTREE_HEAD_DRIFT", "Target branch already exists before run-owned transition", {"run_id": run_id})

            # Check GitHub PRs before creating branch/commit
            list_proc = _run_gh(
                gh_exe,
                ["pr", "list", "--repo", config.github_repo, "--state", "all", "--json", "number,url,state,headRefName,baseRefName,mergedAt"],
                cwd=worktree,
                evidence_dir=evidence_dir,
                label="gh_pr_list",
                run_id=run_id,
                error_code="PENDING_PR_CHECK_FAILED",
            )
            try:
                all_prs = json.loads(list_proc.stdout or "[]")
            except Exception as exc:
                raise WatchlistJobError("PENDING_PR_CHECK_FAILED", "Invalid PR list JSON", {"run_id": run_id}) from exc
            if not isinstance(all_prs, list):
                raise WatchlistJobError("PENDING_PR_CHECK_FAILED", "Unexpected PR list payload", {"run_id": run_id})
            for pr in all_prs:
                if not isinstance(pr, dict):
                    continue
                head_ref = str(pr.get("headRefName") or "")
                pr_st = str(pr.get("state") or "").upper()
                pr_url_clean = _sanitize_github_pr_url(pr.get("url"))
                if head_ref == branch_name:
                    if pr_st == "CLOSED" and not pr.get("mergedAt"):
                        raise WatchlistJobError(
                            "PR_CLOSED_WITHOUT_MERGE",
                            "PR for this run was closed without merge; CoS disposition required",
                            {"run_id": run_id, "pending_pr_url": pr_url_clean},
                        )
                    raise WatchlistJobError(
                        "STALE_OR_CONFLICTING_PR",
                        "Unexpected existing PR for uncommitted branch",
                        {"run_id": run_id, "pending_pr_url": pr_url_clean},
                    )
                if head_ref.startswith("automated/watchlist-refresh-") and pr_st == "OPEN":
                    raise WatchlistJobError(
                        "PENDING_REFRESH_PR",
                        "Another automated watchlist refresh PR is already open",
                        {"run_id": run_id, "pending_pr_url": pr_url_clean},
                    )

            # Persist minimal run-owned Git transition intent BEFORE mutating Git (F03)
            pub_state = {
                "run_id": run_id,
                "status": "PREPARING_COMMIT",
                "branch_name": branch_name,
                "base_commit": base_commit,
                "commit_message": commit_message,
                "changed_files": diff_names,
                "candidate_hashes": cur_hashes,
                "github_repo": config.github_repo,
                "updated_at": config.now_fn().astimezone(datetime.timezone.utc).isoformat(),
            }
            atomic_write_json(pub_state_path, pub_state, mode=0o600)

            # Create branch (never -f / -B), stage ONLY exact allowlisted changed paths, and commit
            _run_git(worktree, ["checkout", "-b", branch_name])
            _run_git(worktree, ["add", "--", *diff_names])
            staged_after = sorted(
                p.strip() for p in _run_git(worktree, ["diff", "--cached", "--name-only"]).stdout.splitlines() if p.strip()
            )
            if staged_after != diff_names or not set(staged_after).issubset(set(ALLOWED_PUBLISH_PATHS)):
                raise WatchlistJobError("UNEXPECTED_STAGED_FILES", "Staged files do not match allowlist", {"run_id": run_id})
            _verify_staged_blobs_match(worktree, staged_after, cur_hashes, run_id)

            commit_args = ["commit", "-m", commit_message]
            has_name = _run_git(worktree, ["config", "--get", "user.name"], check=False).returncode == 0
            has_email = _run_git(worktree, ["config", "--get", "user.email"], check=False).returncode == 0
            if not has_name or not has_email:
                commit_args = [
                    "-c", "user.name=Watchlist Automation",
                    "-c", "user.email=watchlist-automation@localhost",
                    *commit_args,
                ]
            _run_git(worktree, commit_args)
            commit_sha = _run_git(worktree, ["rev-parse", "HEAD"]).stdout.strip()
            if _run_git(worktree, ["rev-parse", "HEAD^"]).stdout.strip() != base_commit:
                raise WatchlistJobError("COMMIT_VERIFICATION_FAILED", "Commit parent does not match base_commit", {"run_id": run_id})
            committed_files = sorted(
                p.strip()
                for p in _run_git(worktree, ["diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha]).stdout.splitlines()
                if p.strip()
            )
            if committed_files != diff_names:
                raise WatchlistJobError("COMMIT_VERIFICATION_FAILED", "Committed file set mismatch", {"run_id": run_id})

            pub_state.update(
                {
                    "status": "COMMITTED",
                    "commit_sha": commit_sha,
                    "changed_files": committed_files,
                    "updated_at": config.now_fn().astimezone(datetime.timezone.utc).isoformat(),
                }
            )
            atomic_write_json(pub_state_path, pub_state, mode=0o600)

        # 8. Push exact refresh branch (NEVER --force, NEVER master) and read back remote head
        ls_before = _run_git(worktree, ["ls-remote", config.remote_name, f"refs/heads/{branch_name}"]).stdout.strip()
        if ls_before:
            remote_head = ls_before.split()[0]
            if remote_head != commit_sha:
                raise WatchlistJobError(
                    "REMOTE_BRANCH_DRIFT",
                    "Remote refresh branch points to a different commit; refusing force-push",
                    {"run_id": run_id},
                )
        else:
            _run_git(worktree, ["push", config.remote_name, f"refs/heads/{branch_name}:refs/heads/{branch_name}"])
            ls_after = _run_git(worktree, ["ls-remote", config.remote_name, f"refs/heads/{branch_name}"]).stdout.strip()
            if not ls_after or ls_after.split()[0] != commit_sha:
                raise WatchlistJobError(
                    "REMOTE_HEAD_VERIFICATION_FAILED",
                    "Remote head read-back did not match pushed commit",
                    {"run_id": run_id},
                )

        pub_state["status"] = "PUSHED"
        pub_state["updated_at"] = config.now_fn().astimezone(datetime.timezone.utc).isoformat()
        atomic_write_json(pub_state_path, pub_state, mode=0o600)

        # 9. Check for existing PR on this exact branch (same-run recovery) or create one
        branch_prs_proc = _run_gh(
            gh_exe,
            [
                "pr",
                "list",
                "--repo",
                config.github_repo,
                "--head",
                branch_name,
                "--state",
                "all",
                "--json",
                "number,url,state,baseRefName,headRefName,mergedAt",
            ],
            cwd=worktree,
            evidence_dir=evidence_dir,
            label="gh_pr_list_branch",
            run_id=run_id,
            error_code="PENDING_PR_CHECK_FAILED",
        )
        try:
            branch_prs = json.loads(branch_prs_proc.stdout or "[]")
        except Exception as exc:
            raise WatchlistJobError("PENDING_PR_CHECK_FAILED", "Invalid branch PR list JSON", {"run_id": run_id}) from exc
        if not isinstance(branch_prs, list):
            raise WatchlistJobError("PENDING_PR_CHECK_FAILED", "Unexpected branch PR list payload", {"run_id": run_id})

        matching_prs = [p for p in branch_prs if isinstance(p, dict) and p.get("headRefName") == branch_name]
        pr_ref: Optional[str] = None
        if matching_prs:
            existing_pr = matching_prs[0]
            ex_state = str(existing_pr.get("state") or "").upper()
            ex_url = _sanitize_github_pr_url(existing_pr.get("url"))
            if ex_state == "CLOSED" and not existing_pr.get("mergedAt"):
                raise WatchlistJobError(
                    "PR_CLOSED_WITHOUT_MERGE",
                    "PR for this run was closed without merge; CoS disposition required",
                    {"run_id": run_id, "pending_pr_url": ex_url},
                )
            pr_ref = str(existing_pr.get("number") or existing_pr.get("url") or branch_name)
        else:
            pr_body = (
                f"Automated weekly watchlist refresh.\n\n"
                f"- Run ID: `{run_id}`\n"
                f"- UTC Window: `{run_data['window_start']}` to `{run_data['window_end']}`\n"
                f"- Videos Reviewed: {result_doc.get('video_count', 0)}\n"
                f"- Tickers Extracted: {result_doc.get('ticker_count', 0)}\n"
                f"- Files: {', '.join(committed_files)}\n"
            )
            create_proc = _run_gh(
                gh_exe,
                [
                    "pr",
                    "create",
                    "--repo",
                    config.github_repo,
                    "--base",
                    base_branch,
                    "--head",
                    branch_name,
                    "--title",
                    commit_message,
                    "--body",
                    pr_body,
                ],
                cwd=worktree,
                evidence_dir=evidence_dir,
                label="gh_pr_create",
                run_id=run_id,
                error_code="GH_PR_CREATE_FAILED",
            )
            created_out = (create_proc.stdout or "").strip().splitlines()
            pr_ref = created_out[-1].strip() if created_out else branch_name

        # 10. Read back PR and strictly validate base/head/headRefOid/files/url before declaring success
        try:
            pr_number, clean_pr_url, pr_state, verified_files = _verify_pr_readback(
                gh_exe,
                config.github_repo,
                pr_ref,
                branch_name=branch_name,
                commit_sha=commit_sha,
                expected_files=committed_files,
                cwd=worktree,
                evidence_dir=evidence_dir,
                run_id=run_id,
            )
        except WatchlistJobError as exc:
            if exc.code != "PR_CLOSED_WITHOUT_MERGE":
                pub_state["status"] = "PR_VERIFICATION_FAILED"
                pub_state["error_code"] = exc.code
                pub_state["updated_at"] = config.now_fn().astimezone(datetime.timezone.utc).isoformat()
                atomic_write_json(pub_state_path, pub_state, mode=0o600)
            raise

        # 11. Persist verified publication state, then replay-safe coverage -> claim release -> receipt LAST (F02)
        completed_at = config.now_fn().astimezone(datetime.timezone.utc).isoformat()
        pub_state.update(
            {
                "status": "PUBLISHED",
                "pr_number": pr_number,
                "pr_url": clean_pr_url,
                "pr_state": pr_state,
                "verified_files": verified_files,
                "completed_at": completed_at,
                "updated_at": completed_at,
            }
        )
        atomic_write_json(pub_state_path, pub_state, mode=0o600)
        return _complete_published_bookkeeping(
            config, run_data, result_doc, pub_state, pub_receipt_path, claim_path, reused_receipt=False
        )


# --- CoS-only Manual Recovery: abandon ---


def abandon(config: JobConfig, run_id: str, *, reason: str = "cos-manual-abandon") -> Dict[str, Any]:
    """
    CoS-only procedural recovery with mandatory technical quiescence gate.
    Runs under the SAME short state_lock as prepare/extract/finalize/supervisor.
    Retains active claim and leaves evidence/backups/coverage untouched on any active,
    unknown, missing, inconsistent, PID-mismatched, boot-mismatched, or unreadable kernel state.
    Persists abandonment.json BEFORE atomically releasing the matching active claim.
    """
    validate_run_id(run_id)
    if not isinstance(reason, str) or not reason.strip():
        raise WatchlistJobError("INVALID_ABANDON_REASON", "Abandon reason must be non-empty", {"run_id": run_id})

    claim_path = config.state_dir / "active_claim.json"

    with state_lock(config.state_dir, timeout_sec=config.lock_timeout_sec):
        if not claim_path.exists():
            raise WatchlistJobError("NO_ACTIVE_CLAIM", "No active claim exists to abandon", {"run_id": run_id})
        claim = read_json_safe(claim_path, config.state_dir, error_code="CORRUPT_ACTIVE_CLAIM")
        if claim.get("run_id") != run_id:
            raise WatchlistJobError(
                "CLAIM_RUN_ID_MISMATCH",
                "Active claim belongs to a different run",
                {"run_id": run_id},
            )

        # Verify current kernel boot_id matches claim boot_id
        current_boot_id = get_boot_id(config.proc_root)
        claim_boot_id = claim.get("boot_id")
        if not isinstance(claim_boot_id, str) or claim_boot_id != current_boot_id:
            raise WatchlistJobError("BOOT_ID_MISMATCH", "Kernel boot_id does not match claim", {"run_id": run_id})

        run_dir = config.state_dir / "runs" / run_id
        if not run_dir.exists() or run_dir.is_symlink():
            raise WatchlistJobError("MISSING_RUN_RECORD", "Run directory missing or invalid", {"run_id": run_id})
        run_data = read_json_safe(run_dir / "run.json", run_dir, error_code="CORRUPT_RUN_RECORD")
        if run_data.get("run_id") != run_id:
            raise WatchlistJobError("RUN_ID_MISMATCH", "run.json run_id mismatch", {"run_id": run_id})

        run_status = run_data.get("status")
        if run_status == "PREPARING":
            # Prepare never finished cleanly; refuse if owner alive/unknown or incomplete registration
            owner_state = inspect_recorded_process(
                claim.get("owner_pid"),
                claim.get("owner_start_time"),
                claim_boot_id,
                proc_root=config.proc_root,
            )
            raise WatchlistJobError(
                "INCOMPLETE_PREPARE_STATE",
                f"Run is still in PREPARING state (owner={owner_state}); claim retained",
                {"run_id": run_id},
            )

        # Check extraction lifecycle if extraction was ever initiated
        ext_state_path = run_dir / "extraction_state.json"
        if ext_state_path.exists():
            ext = read_json_safe(ext_state_path, run_dir, error_code="CORRUPT_EXTRACTION_STATE")
            if ext.get("run_id") != run_id:
                raise WatchlistJobError("EXTRACTION_RUN_ID_MISMATCH", "Extraction run_id mismatch", {"run_id": run_id})

            ext_boot_id = ext.get("boot_id")
            if not isinstance(ext_boot_id, str) or ext_boot_id != current_boot_id:
                raise WatchlistJobError("BOOT_ID_MISMATCH", "Extraction boot_id mismatch", {"run_id": run_id})

            ext_status = ext.get("status")
            if ext_status in ("LAUNCHING", "RUNNING"):
                raise WatchlistJobError(
                    "EXTRACTION_ACTIVE_OR_LAUNCH_GAP",
                    "Extraction is active or crashed before terminal quiescence record; claim retained",
                    {"run_id": run_id},
                )

            if ext.get("subreaper_enabled") is not True:
                raise WatchlistJobError("SUBREAPER_NOT_ENABLED", "Supervisor subreaper was not verified enabled", {"run_id": run_id})
            if ext.get("reap_exhausted") is not True:
                raise WatchlistJobError("REAP_NOT_EXHAUSTED", "Supervisor did not confirm kernel reap exhaustion", {"run_id": run_id})
            if ext.get("quiescent") is not True:
                raise WatchlistJobError("EXTRACTION_NOT_QUIESCENT", "Extraction is not proven quiescent", {"run_id": run_id})
            if ext.get("remaining_descendants") != []:
                raise WatchlistJobError("REMAINING_DESCENDANTS_RECORDED", "Unreaped descendants recorded", {"run_id": run_id})

            # Verify supervisor process is genuinely ABSENT in the kernel
            sup_state = inspect_recorded_process(
                ext.get("supervisor_pid"),
                ext.get("supervisor_start_time"),
                ext_boot_id,
                proc_root=config.proc_root,
            )
            if sup_state != "ABSENT":
                raise WatchlistJobError(
                    f"SUPERVISOR_{sup_state}",
                    "Supervisor process is not proven absent",
                    {"run_id": run_id},
                )

            # Verify every recorded child identity is in reaped set AND genuinely ABSENT in kernel
            children = ext.get("children")
            if not isinstance(children, list) or len(children) == 0:
                raise WatchlistJobError("MISSING_CHILD_IDENTITIES", "Recorded child identities missing", {"run_id": run_id})

            reaped_list = ext.get("reaped_children")
            if not isinstance(reaped_list, list):
                raise WatchlistJobError("MISSING_REAP_EVIDENCE", "Reaped children list missing", {"run_id": run_id})
            reaped_pids = {item.get("pid") for item in reaped_list if isinstance(item, dict)}

            for ch in children:
                if not isinstance(ch, dict):
                    raise WatchlistJobError("CORRUPT_CHILD_IDENTITY", "Invalid child record", {"run_id": run_id})
                cpid = ch.get("pid")
                cst = ch.get("start_time")
                if cpid not in reaped_pids:
                    raise WatchlistJobError("CHILD_NOT_REAPED", "Recorded child not present in reaped set", {"run_id": run_id})
                ch_state = inspect_recorded_process(cpid, cst, ext_boot_id, proc_root=config.proc_root)
                if ch_state != "ABSENT":
                    raise WatchlistJobError(
                        f"CHILD_{ch_state}",
                        "Recorded child process is not proven absent",
                        {"run_id": run_id},
                    )

            # Verify controller process if distinct from caller
            ctrl_pid = ext.get("controller_pid")
            ctrl_st = ext.get("controller_start_time")
            if ctrl_pid is not None and ctrl_pid != os.getpid():
                ctrl_state = inspect_recorded_process(ctrl_pid, ctrl_st, ext_boot_id, proc_root=config.proc_root)
                if ctrl_state != "ABSENT":
                    raise WatchlistJobError(
                        f"CONTROLLER_{ctrl_state}",
                        "Extraction controller process is not proven absent",
                        {"run_id": run_id},
                    )

        # Persist durable abandonment disposition BEFORE atomically releasing the matching claim
        abandon_path = run_dir / "abandonment.json"
        disposition = {
            "run_id": run_id,
            "status": "ABANDONED",
            "abandoned_at": config.now_fn().astimezone(datetime.timezone.utc).isoformat(),
            "reason": reason.strip(),
            "boot_id": current_boot_id,
            "previous_run_status": run_status,
            "verified_quiescent": True,
            "evidence_preserved": True,
            "coverage_unchanged": True,
        }
        atomic_write_json(abandon_path, disposition, mode=0o600)

        # Atomically release only the exact matching active claim
        claim_path.unlink()

        return sanitize_receipt(
            {
                "status": "ABANDONED",
                "run_id": run_id,
                "claim_released": True,
                "quiescent": True,
                "disposition_path": str(abandon_path.resolve()),
            }
        )


# --- CLI Entrypoint ---


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Grep Alpha weekly watchlist controller")
    parser.add_argument("--code-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--data-repo", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--base-ref", default="master")
    parser.add_argument("--remote-name", default="origin")
    parser.add_argument("--github-repo", default=None)
    parser.add_argument("--gh-executable", default=None)
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("GA_STATE_DIR", str(Path.home() / ".local/state/grep-alpha-watchlist")),
    )
    parser.add_argument(
        "--tmp-dir",
        default=os.path.join(os.environ.get("TMPDIR", tempfile.gettempdir()), "grep-alpha-watchlist"),
    )
    parser.add_argument("--agy-executable", default=None)
    parser.add_argument("--watchdog-timeout", type=float, default=DEFAULT_WATCHDOG_TIMEOUT_SEC)
    parser.add_argument("--reap-timeout", type=float, default=DEFAULT_REAP_TIMEOUT_SEC)
    parser.add_argument("--lock-timeout", type=float, default=DEFAULT_LOCK_TIMEOUT_SEC)

    sub = parser.add_subparsers(dest="command", required=True)

    p_prep = sub.add_parser("prepare", help="Prepare isolated worktree, backups, and dated transcript manifest")
    p_prep.add_argument("--days", type=int, default=None)

    p_ext = sub.add_parser("extract", help="Run fixed AGY Hydrogen medium extraction child for a prepared run")
    p_ext.add_argument("--run-id", required=True)

    p_fin = sub.add_parser("finalize", help="Validate and merge extraction into isolated candidate YAML pair")
    p_fin.add_argument("--run-id", required=True)

    p_pub = sub.add_parser("publish", help="Verify staged candidates, push fixed refresh branch, and open/verify data-only PR against master")
    p_pub.add_argument("--run-id", required=True)

    p_ab = sub.add_parser("abandon", help="CoS-only manual recovery after verified quiescence")
    p_ab.add_argument("--run-id", required=True)
    p_ab.add_argument("--reason", default="cos-manual-abandon")

    p_sup = sub.add_parser("_supervise", help=argparse.SUPPRESS)
    p_sup.add_argument("--spec", required=True)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "_supervise":
        return _run_supervisor_from_spec(Path(args.spec))

    cfg = JobConfig(
        code_root=Path(args.code_root),
        data_repo=Path(args.data_repo),
        state_dir=Path(args.state_dir),
        tmp_dir=Path(args.tmp_dir),
        base_ref=args.base_ref,
        remote_name=args.remote_name,
        github_repo=args.github_repo,
        gh_executable=Path(args.gh_executable) if args.gh_executable else None,
        agy_executable=Path(args.agy_executable) if args.agy_executable else None,
        watchdog_timeout_sec=args.watchdog_timeout,
        reap_timeout_sec=args.reap_timeout,
        lock_timeout_sec=args.lock_timeout,
    )

    try:
        if args.command == "prepare":
            receipt = prepare(cfg, days=args.days)
        elif args.command == "extract":
            receipt = extract(cfg, args.run_id)
        elif args.command == "finalize":
            receipt = finalize(cfg, args.run_id)
        elif args.command == "publish":
            receipt = publish(cfg, args.run_id)
        elif args.command == "abandon":
            receipt = abandon(cfg, args.run_id, reason=args.reason)
        else:
            raise WatchlistJobError("UNKNOWN_COMMAND", "Unknown command")
        print(json.dumps(sanitize_receipt(receipt), sort_keys=True))
        return 0
    except WatchlistJobError as exc:
        print(json.dumps(exc.details, sort_keys=True))
        return 2


if __name__ == "__main__":
    sys.exit(main())
