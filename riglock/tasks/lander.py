"""0-token deterministic single-writer merge queue (``riglock land``).

Replay candidate commits serially in an isolated object store. Gate the exact
result before publishing via guarded compare-and-swap. A shared SQLite writer
lock serializes queue consumers and a durable intent reconciles interrupted CAS.
"""

from __future__ import annotations

import sqlite3  # // CHANGED
import json
import secrets
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext  # // CHANGED
from pathlib import Path
from typing import Any

from riglock.harnesses.symbol_graph import testmap  # // CHANGED
from riglock.policy.env import scrubbed_env
from riglock.storage.store import StateStore, read_state
import riglock.tasks.claims as claims_mod

LAND_QUEUE_TABLE = "land_queue"
LAND_SCHEMA = "riglock-land-v1"
BOUNCE_SCHEMA = "riglock-bounce-packet-v1"


class LandError(RuntimeError):
    """Structured error raised by the single-writer merge queue."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.extra = extra


def _db_path(repo: Path) -> Path:
    return claims_mod._shared_repo_root(repo) / ".riglock" / "state.db"


def _ensure_table(store: StateStore) -> None:
    conn = store._connect()
    try:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {LAND_QUEUE_TABLE} (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id TEXT UNIQUE NOT NULL,
                candidate_ref TEXT NOT NULL,
                target_branch TEXT NOT NULL,
                owner TEXT NOT NULL,
                issue_or_pr TEXT NOT NULL,
                status TEXT NOT NULL,
                result_json TEXT NOT NULL,
                enqueued_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
    finally:
        conn.close()


def _git(repo: Path, *args: str, extra_env: dict[str, str] | None = None, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    env = scrubbed_env(extra=extra_env) if extra_env else scrubbed_env()
    guard = _checkout_guard(repo, args[2]) if args[:2] == ("update-ref", "--no-deref") else nullcontext()
    with guard:  # // CHANGED Hold checkout locks across the actual Git process.
        return subprocess.run(
            ["git", "-c", "diff.mnemonicPrefix=false", "-c", "diff.noprefix=false", *args],
            cwd=str(repo),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env=env,
        )


def _resolve_ref(repo: Path, ref: str) -> str | None:
    proc = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}")
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha if sha else None


# // CHANGED Keep Git filenames and blob bytes lossless, including LF and non-ASCII.
def _bytes(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, stdin=subprocess.DEVNULL,
                          timeout=30, check=True, env=scrubbed_env()).stdout


def _checked_out(repo: Path, ref: str) -> bool:
    records = _bytes(repo, "worktree", "list", "--porcelain", "-z").split(b"\0")
    return b"branch " + ref.encode() in records


# // CHANGED Git switch uses index.lock and HEAD.lock in each worktree's admin directory.
@contextmanager
def _checkout_guard(repo: Path, ref: str) -> Iterator[None]:
    common = Path(_bytes(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
    linked = common / "worktrees"
    with ExitStack() as locks:
        siblings = sorted(linked.iterdir()) if linked.is_dir() else []
        for admin in [common, *siblings]:
            for name in ("index.lock", "HEAD.lock"):
                lock = admin / name
                try:
                    lock.touch(exist_ok=False)
                except (FileExistsError, FileNotFoundError) as exc:
                    raise LandError("CHECKOUT_BUSY", "Worktree checkout in progress.") from exc
                locks.callback(lock.unlink, missing_ok=True)
        if _checked_out(repo, ref):
            raise LandError("TARGET_CHECKED_OUT", "Target checked out in a worktree.")
        if siblings != (sorted(linked.iterdir()) if linked.is_dir() else []):
            raise LandError("CHECKOUT_BUSY", "Worktree registration changed.")
        yield


def _paths(repo: Path, target: str, tree: str, *, include_deleted: bool = True) -> list[str]:
    flags = [] if include_deleted else ["--diff-filter=ACMT"]
    raw = _bytes(repo, "diff", "--name-only", "--no-renames", "-z", *flags, target, tree, "--")
    return [p.decode("utf-8") for p in raw.split(b"\0") if p]


def _scratch_repo(repo: Path, directory: str) -> Path:
    scratch = Path(directory)
    fmt = _bytes(repo, "rev-parse", "--show-object-format").decode().strip()
    _bytes(scratch, "init", "--bare", "--object-format=" + fmt)
    objects = _bytes(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    (scratch / "objects/info/alternates").write_bytes(objects.rstrip(b"\r\n") + b"\n")
    return scratch


def _replay(repo: Path, target: str, candidate: str) -> dict[str, Any]:
    """Replay linear deltas or integrate the resolved tree of a nonlinear candidate."""
    base_result = _git(repo, "merge-base", target, candidate)  # // CHANGED
    if base_result.returncode == 1:
        return {"conflict_files": [], "reason": "Candidate and target have no common ancestor."}
    base_result.check_returncode()
    base = base_result.stdout.strip()
    head = target
    if base == target:
        head = candidate
    else:
        # // CHANGED For nonlinear history let Git compute the net delta including merge resolutions.
        history = _bytes(repo, "rev-list", "--reverse", "--parents", f"{target}..{candidate}").decode().splitlines()
        nonlinear = any(len(line.split()) > 2 for line in history)
        for commit in ([candidate] if nonlinear else [line.split()[0] for line in history]):
            options = [] if nonlinear else ["--merge-base=" + commit + "^1"]
            proc = _git(repo, "merge-tree", "--write-tree", "--name-only", "-z",
                        *options, head, commit)
            fields = proc.stdout.split("\0")
            if proc.returncode:
                return {"conflict_files": fields[1:fields.index("", 1)] if "" in fields[1:] else [],
                        "reason": proc.stderr.strip() or "Rebase conflict at " + commit}
            author, email, date, message = _bytes(repo, "show", "-s", "--format=%an%x00%ae%x00%aI%x00%B", commit).decode().split("\0", 3)
            identity = {"GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": email, "GIT_AUTHOR_DATE": date,
                        "GIT_COMMITTER_NAME": "RigLock", "GIT_COMMITTER_EMAIL": "lander@localhost"}
            replay = _git(repo, "commit-tree", fields[0], "-p", head, "-m", message, extra_env=identity)
            if replay.returncode:
                raise LandError("REBASE_FAILED", replay.stderr)
            head = replay.stdout.strip()
    return {"rebased_commit": head, "tree_sha": _bytes(repo, "rev-parse", head + "^{tree}").decode().strip()}


def default_tree_gate(repo: Path, candidate_sha: str, tree_sha: str, changed_paths: list[str]) -> dict[str, Any]:
    violations: list[dict[str, Any]] = []
    checked_files = [rel for rel in changed_paths if rel.endswith(".py")]
    for rel in checked_files:
        try:
            compile(_bytes(repo, "cat-file", "blob", f"{tree_sha}:{rel}"), rel, "exec", dont_inherit=True)
        except SyntaxError as exc:
            violations.append({"code": "SYNTAX_ERROR", "file": rel, "line": exc.lineno or 0, "message": exc.msg})
        except RecursionError:
            violations.append({"code": "SYNTAX_ERROR", "file": rel, "line": 0,
                               "message": "Compiler recursion limit exceeded while parsing file."})
        except subprocess.CalledProcessError:
            violations.append({"code": "UNREADABLE_BLOB", "file": rel})
    return {"status": "fail" if violations else "pass", "evaluated": True, "gate_name": "default_tree_gate",
            "checked_files": checked_files, "violations": violations}


def _build_bounce_packet(
    *,
    candidate_ref: str,
    candidate_sha: str,
    target_branch: str,
    target_sha: str,
    reason: str,
    code: str,
    conflict_files: list[str] | None = None,
    claim_conflicts: list[dict[str, Any]] | None = None,
    gate_violations: list[Any] | None = None,
    next_action: str = "",
    rebase_required: bool = False,
) -> dict[str, Any]:
    """Build a minimal 1-shot self-heal counterexample packet."""
    return {
        "schema": BOUNCE_SCHEMA,
        "code": code,
        "candidate_ref": candidate_ref,
        "candidate_sha": candidate_sha,
        "target_branch": target_branch,
        "target_sha": target_sha,
        "reason": reason,
        "conflict_files": list(conflict_files or []),
        "claim_conflicts": list(claim_conflicts or []),
        "gate_violations": list(gate_violations or []),
        "rebase_required": bool(rebase_required),
        "retry_budget": 1,
        "next_action": next_action,
    }


# // CHANGED Share the same speculative objects across rebase, gate and publication.
Gate = Callable[[Path, str, str, list[str]], dict[str, Any]]


def _bounce(check: dict[str, Any], code: str, reason: str, **details: Any) -> dict[str, Any]:
    packet = _build_bounce_packet(candidate_ref=check["candidate_ref"], candidate_sha=check["candidate_sha"],
                                  target_branch=check["target_branch"], target_sha=check["target_sha"],
                                  reason=reason, code=code, **details)
    return {**check, "status": "bounced", "code": code, "bounce_packet": packet}


def check_candidate(
    repo: str | Path, candidate_ref: str, *, target_branch: str = "main", owner: str = "",
    issue_or_pr: str = "", check_claims: bool = True, check_semantic: bool = True,
    gate_fn: Gate | None = None, now: float | None = None, db_path: Path | None = None,
) -> dict[str, Any]:
    path = Path(repo).resolve()
    with tempfile.TemporaryDirectory(prefix="riglock-rebase-") as temp:
        return _check(path, _scratch_repo(path, temp), candidate_ref, target_branch, owner, issue_or_pr,
                      check_claims, check_semantic, gate_fn, now, db_path)


def _check(repo: Path, scratch: Path, candidate_ref: str, target_branch: str, owner: str, issue: str,
           check_claims: bool, semantic: bool, gate: Gate | None, now: float | None, db: Path | None) -> dict[str, Any]:
    ref = "refs/heads/" + target_branch.removeprefix("refs/heads/")
    target = _resolve_ref(repo, ref)
    candidate = _resolve_ref(repo, candidate_ref)
    result: dict[str, Any] = {"schema": LAND_SCHEMA, "target_branch": target_branch, "target_sha": target or "",
                              "candidate_ref": candidate_ref, "candidate_sha": candidate or "", "bounce_packet": None}
    if not target or not candidate:
        code = "TARGET_REF_NOT_FOUND" if not target else "CANDIDATE_REF_NOT_FOUND"
        return {**_bounce(result, code, "Verify target and candidate refs."), "status": "error"}
    try:  # // CHANGED Reject malformed candidate data before any publication intent.
        replay = _replay(scratch, target, candidate)
        if "tree_sha" in replay:
            changed = _paths(scratch, target, replay["tree_sha"])
    except UnicodeDecodeError as exc:
        return _bounce(result, "INVALID_CANDIDATE_ENCODING", str(exc))
    if "reason" in replay:
        return _bounce(result, "MERGE_CONFLICT", replay["reason"], conflict_files=replay["conflict_files"],
                       rebase_required=True, next_action="Resolve conflicts on the candidate and retry.")
    result.update(replay)
    tree = replay["tree_sha"]
    result["changed_paths"] = changed
    if check_claims and changed:
        try:
            claims = claims_mod.check_claim_conflicts(repo, changed, owner=owner, issue_or_pr=issue,
                                                     check_semantic=semantic, now=now, db_path=db)
        except claims_mod.ClaimError as exc:  # // CHANGED Unsupported Git paths are terminal too.
            return _bounce(result, exc.code, str(exc))
        if claims["status"] == "conflict":
            return _bounce(result, "SCOPE_CLAIM_CONFLICT", "Active scope overlap.", claim_conflicts=claims["conflicts"])
    if gate is None:
        result["gate"] = {"status": "unverified", "evaluated": False, "violations": []}
    else:
        report = gate(scratch, candidate, tree, _paths(scratch, target, tree, include_deleted=False))
        result["gate"] = report
        if report.get("status") not in ("pass", "ok") or report.get("evaluated", True) is not True:
            return _bounce(result, "GATE_FAILED", "Proposed tree failed verification.",
                           gate_violations=report.get("violations"), next_action="Fix the candidate and retry.")
    return {**result, "status": "ready", "code": "OK"}


def enqueue_candidate(
    repo: str | Path,
    candidate_ref: str,
    *,
    target_branch: str = "main",
    owner: str = "",
    issue_or_pr: str = "",
    now: float | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Append a candidate branch/commit to the single-writer SQLite merge queue."""
    repo_path = Path(repo).expanduser().resolve()
    clean_ref = str(candidate_ref or "").strip()
    if not clean_ref:
        raise LandError("EMPTY_CANDIDATE", "candidate_ref is required.")
    ts = time.time() if now is None else float(now)
    entry_id = f"land-{secrets.token_hex(6)}"
    store = StateStore(db_path if db_path is not None else _db_path(repo_path))
    _ensure_table(store)
    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            f"INSERT INTO {LAND_QUEUE_TABLE} "
            "(entry_id, candidate_ref, target_branch, owner, issue_or_pr, status, result_json, enqueued_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'queued', '{}', ?, ?)",
            (entry_id, clean_ref, str(target_branch or "main"), str(owner), str(issue_or_pr), ts, ts),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return {
        "schema": LAND_SCHEMA,
        "status": "queued",
        "entry_id": entry_id,
        "candidate_ref": clean_ref,
        "target_branch": str(target_branch or "main"),
        "owner": str(owner),
        "issue_or_pr": str(issue_or_pr),
        "enqueued_at": ts,
    }


def _rows_to_queue(rows: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            res = json.loads(str(row["result_json"]))
        except json.JSONDecodeError:
            res = {}
        out.append(
            {
                "seq": int(row["seq"]),
                "entry_id": str(row["entry_id"]),
                "candidate_ref": str(row["candidate_ref"]),
                "target_branch": str(row["target_branch"]),
                "owner": str(row["owner"]),
                "issue_or_pr": str(row["issue_or_pr"]),
                "status": str(row["status"]),
                "result": res if isinstance(res, dict) else {},
                "enqueued_at": float(row["enqueued_at"]),
                "updated_at": float(row["updated_at"]),
            }
        )
    return out


def _list_queue_from_store(store: StateStore, *, status_filter: str | None = None) -> list[dict[str, Any]]:
    with closing(store._connect()) as conn:
        if status_filter:
            rows = conn.execute(
                f"SELECT seq, entry_id, candidate_ref, target_branch, owner, issue_or_pr, status, result_json, enqueued_at, updated_at "
                f"FROM {LAND_QUEUE_TABLE} WHERE status = ? ORDER BY seq ASC",
                (status_filter,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT seq, entry_id, candidate_ref, target_branch, owner, issue_or_pr, status, result_json, enqueued_at, updated_at "
                f"FROM {LAND_QUEUE_TABLE} ORDER BY seq ASC"
            ).fetchall()
    return _rows_to_queue(rows)


def list_queue(
    repo: str | Path,
    *,
    status_filter: str | None = None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return merge queue entries in deterministic FIFO sequence order without creating state.db."""
    repo_path = Path(repo).expanduser().resolve()
    target = db_path if db_path is not None else _db_path(repo_path)
    if not target.is_file():
        return []
    try:
        with read_state(target) as conn:  # // CHANGED
            if status_filter:
                rows = conn.execute(
                    f"SELECT seq, entry_id, candidate_ref, target_branch, owner, issue_or_pr, status, result_json, enqueued_at, updated_at "
                    f"FROM {LAND_QUEUE_TABLE} WHERE status = ? ORDER BY seq ASC",
                    (status_filter,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT seq, entry_id, candidate_ref, target_branch, owner, issue_or_pr, status, result_json, enqueued_at, updated_at "
                    f"FROM {LAND_QUEUE_TABLE} ORDER BY seq ASC"
                ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise
    return _rows_to_queue(rows)


def _claim_next_entry(store: StateStore, *, ts: float) -> dict[str, Any] | None:
    """Atomically claim the oldest ``queued`` row by transitioning it to ``in_progress``."""
    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"SELECT seq, entry_id, candidate_ref, target_branch, owner, issue_or_pr, status, result_json, enqueued_at, updated_at "
            f"FROM {LAND_QUEUE_TABLE} WHERE status = 'queued' ORDER BY seq ASC LIMIT 1"
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        entry_id = str(row["entry_id"])
        cur = conn.execute(
            f"UPDATE {LAND_QUEUE_TABLE} SET status = 'in_progress', updated_at = ? "
            f"WHERE entry_id = ? AND status = 'queued'",
            (ts, entry_id),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return None
        conn.execute("COMMIT")
        return {
            "seq": int(row["seq"]),
            "entry_id": entry_id,
            "candidate_ref": str(row["candidate_ref"]),
            "target_branch": str(row["target_branch"]),
            "owner": str(row["owner"]),
            "issue_or_pr": str(row["issue_or_pr"]),
            "status": "in_progress",
            "attempt": json.loads(row["result_json"]).get("attempt", 0),  # // CHANGED
            "enqueued_at": float(row["enqueued_at"]),
        }
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _finalize_entry(
    store: StateStore,
    entry_id: str,
    status: str,
    result: dict[str, Any],
    *,
    ts: float,
) -> bool:
    """Transition an ``in_progress`` entry to its terminal status (never overwrites ``landed``)."""
    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            f"UPDATE {LAND_QUEUE_TABLE} SET status = ?, result_json = ?, updated_at = ? "
            f"WHERE entry_id = ? AND status = 'in_progress'",
            (status, json.dumps(result, ensure_ascii=False, separators=(",", ":")), ts, entry_id),
        )
        conn.execute("COMMIT")
        return cur.rowcount == 1
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


# // CHANGED The OS releases this independent SQLite write lock even on process death.
@contextmanager
def _writer(db: Path) -> Iterator[bool]:
    with closing(sqlite3.connect(str(db) + ".land-lock", timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
            yield False
        else:
            yield True


def _recover(repo: Path, store: StateStore, ts: float) -> dict[str, dict[str, Any]]:
    confirmed: dict[str, dict[str, Any]] = {}  # // CHANGED
    for row in _list_queue_from_store(store, status_filter="in_progress"):
        intent = row["result"]
        commit = intent.get("merge_commit")
        ref = "refs/heads/" + row["target_branch"].removeprefix("refs/heads/")
        if commit and _git(repo, "merge-base", "--is-ancestor", commit, ref).returncode == 0:
            if _finalize_entry(store, row["entry_id"], "landed", intent, ts=ts):
                confirmed[row["entry_id"]] = intent
        else:
            _finalize_entry(store, row["entry_id"], "queued", {"attempt": intent.get("attempt", 0)}, ts=ts)
    return confirmed


def _publication_conflicts(conn: sqlite3.Connection, repo: Path, paths: list[str], item: dict[str, Any],
                           semantic: bool, now: float | None) -> list[dict[str, Any]]:
    # // CHANGED Release the writer during scanning, then read fresh rows under the CAS lock.
    graph = None
    while True:
        conn.execute("BEGIN IMMEDIATE")
        stamp = time.time() if now is None else now
        active = [row for row in claims_mod._read_active_rows(conn, ts=stamp)
                  if (row["owner"], row["issue_or_pr"]) != (item["owner"], item["issue_or_pr"])]
        if not active:
            return []
        if not semantic or graph is not None:
            return claims_mod.detect_claim_conflicts(
                repo, paths, active, owner=item["owner"], issue_or_pr=item["issue_or_pr"],
                now=stamp, check_semantic=semantic, graph=graph,
            )
        conn.execute("ROLLBACK")
        graph = testmap(repo)


def _publish(repo: Path, scratch: Path, store: StateStore, check: dict[str, Any], ts: float,
             item: dict[str, Any], check_claims: bool, semantic: bool, now: float | None) -> dict[str, Any]:
    ref = "refs/heads/" + check["target_branch"].removeprefix("refs/heads/")
    if check["gate"].get("status") not in ("pass", "ok"):
        return _bounce(check, "GATE_REQUIRED", "Landing requires a verified gate.")
    if _checked_out(repo, ref):
        return _bounce(check, "TARGET_CHECKED_OUT", "Target checked out in a worktree.")
    commit = check["rebased_commit"]
    if _resolve_ref(repo, commit) is None:
        _bytes(repo, "fetch", "--no-write-fetch-head", "--no-tags", "--no-auto-maintenance", scratch.as_posix(), commit)
    if _bytes(repo, "rev-parse", commit + "^{tree}").decode().strip() != check["tree_sha"]:
        raise LandError("TREE_MISMATCH", "Published tree differs from verified tree.")
    landed = {**check, "status": "landed", "code": "LANDED", "merge_commit": commit}
    if not _finalize_entry(store, check["entry_id"], "in_progress", landed, ts=ts):
        raise LandError("QUEUE_CHANGED", "Queue ownership lost before publication.")
    # // CHANGED Hold the shared claim writer lock from final validation through ref CAS.
    if check_claims and check["changed_paths"]:
        claims_mod._ensure_table(store)
    with closing(store._connect()) as conn:
        if check_claims and check["changed_paths"]:
            conflicts = _publication_conflicts(conn, repo, check["changed_paths"], item, semantic, now)
            if conflicts:
                return _bounce(check, "SCOPE_CLAIM_CONFLICT", "Active scope overlap.", claim_conflicts=conflicts)
        try:
            update = _git(repo, "update-ref", "--no-deref", ref, commit, check["target_sha"])
        except LandError as exc:
            return _bounce(check, exc.code, str(exc))
    if update.returncode:
        return _bounce(check, "TARGET_MOVED", "Target moved during publication.", rebase_required=True)
    return landed


def process_next(
    repo: str | Path, *, dry_run: bool = False, check_claims: bool = True, check_semantic: bool = True,
    gate_fn: Gate | None = default_tree_gate, now: float | None = None, db_path: Path | None = None,
) -> dict[str, Any]:
    path = Path(repo).resolve()
    store = StateStore(db_path or _db_path(path))
    _ensure_table(store)
    ts = time.time() if now is None else float(now)
    with _writer(store.db_path) as acquired:
        if not acquired:
            return {"schema": LAND_SCHEMA, "status": "busy", "code": "LAND_BUSY"}
        if dry_run:
            queue = _list_queue_from_store(store, status_filter="queued")
            item = queue[0] if queue else None
        else:
            _recover(path, store, ts)
            item = _claim_next_entry(store, ts=ts)
        if not item:
            return {"schema": LAND_SCHEMA, "status": "empty", "entry": None}
        try:
            with tempfile.TemporaryDirectory(prefix="riglock-rebase-") as temp:
                scratch = _scratch_repo(path, temp)
                result = _check(path, scratch, item["candidate_ref"], item["target_branch"], item["owner"],
                                item["issue_or_pr"], check_claims, check_semantic, gate_fn, ts, store.db_path)
                result["entry_id"] = item["entry_id"]
                if dry_run:
                    return {**result, "dry_run": True}
                result["attempt"] = item["attempt"]
                if result["status"] == "ready":
                    result = _publish(path, scratch, store, result, ts, item, check_claims, check_semantic, now)
                if result.get("bounce_packet"):
                    result["bounce_packet"].update(owner=item["owner"], entry_id=item["entry_id"],
                                                   retry_budget=int(bool(item["owner"]) and not item["attempt"]))
                _finalize_entry(store, item["entry_id"], result["status"], result, ts=ts)
                return result
        except Exception as exc:
            if not dry_run:
                confirmed = _recover(path, store, ts)
                if isinstance(exc, subprocess.TimeoutExpired) and item["entry_id"] in confirmed:
                    return confirmed[item["entry_id"]]  # // CHANGED Ref advanced before hook timeout.
            raise


def repair_inbox(repo: str | Path, owner: str) -> list[dict[str, Any]]:
    """Durable pull delivery for the original worker, shared across linked worktrees."""
    return [row["result"]["bounce_packet"] for row in list_queue(repo, status_filter="bounced")
            if owner and row["owner"] == owner and row["result"].get("bounce_packet")]


def retry_candidate(repo: str | Path, entry_id: str, owner: str) -> dict[str, Any]:
    """Consume the original worker's single repair allowance in the same transaction."""
    store = StateStore(_db_path(Path(repo).resolve()))
    _ensure_table(store)
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT result_json FROM land_queue WHERE entry_id=? AND owner=? AND status='bounced'",
                           (entry_id, owner)).fetchone()
        if not owner or not row or json.loads(row["result_json"]).get("bounce_packet", {}).get("retry_budget") != 1:
            return {"status": "error", "code": "RETRY_DENIED"}
        conn.execute("UPDATE land_queue SET status='queued', result_json=?, updated_at=? WHERE entry_id=?",
                     (json.dumps({"attempt": 1}), time.time(), entry_id))
        conn.commit()
    return {"status": "queued", "entry_id": entry_id, "retry_budget": 0}
