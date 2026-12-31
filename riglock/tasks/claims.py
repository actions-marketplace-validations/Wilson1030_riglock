"""Repo/Issue-level Scope Claim registry with transitive symbol-graph conflict detection.

Humans and agents declare ``(owner, issue_or_pr, paths, ttl_sec)`` before editing.
Claims are persisted atomically in the shared repository's ``.riglock/state.db``
(resolved via ``--git-common-dir`` so sibling linked worktrees share one registry)
and exported deterministically to ``.riglock/claims.json``.
Overlaps (glob/prefix or transitive ``symbol_graph`` impact closure) fail closed.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path, PureWindowsPath  # // CHANGED
from typing import Any

from riglock.harnesses.symbol_graph import testmap
from riglock.policy.env import scrubbed_env
from riglock.policy.risk import glob_match, normalize_posix_path, paths_overlap
from riglock.storage.store import StateStore, read_state

CLAIMS_SCHEMA = "riglock-claims-v1"
CLAIMS_TABLE = "scope_claims"
CLAIMS_EXPORT_REL = ".riglock/claims.json"
DEFAULT_CLAIM_TTL_SEC = 3600.0


class ClaimError(RuntimeError):
    """Structured error raised on invalid or conflicting scope claims."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.extra = extra


def _shared_repo_root(repo: Path) -> Path:
    """Resolve the shared repository root across linked git worktrees."""
    resolved = repo.expanduser().resolve()
    try:
        proc = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15.0,
            check=False,
            env=scrubbed_env(),
        )
    except OSError:
        return resolved
    if proc.returncode == 0 and proc.stdout.strip():
        common_dir = Path(proc.stdout.strip()).resolve()
        if common_dir.name == ".git":
            return common_dir.parent
        return common_dir
    return resolved


def _db_path(repo: Path) -> Path:
    return _shared_repo_root(repo) / ".riglock" / "state.db"


def _export_path(repo: Path) -> Path:
    return _shared_repo_root(repo) / CLAIMS_EXPORT_REL


def _ensure_table(store: StateStore) -> None:
    conn = store._connect()
    try:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {CLAIMS_TABLE} (
                claim_id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                issue_or_pr TEXT NOT NULL,
                paths_json TEXT NOT NULL,
                acquired_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'active'
            )
            """
        )
    finally:
        conn.close()


def _normalize_paths(paths: Sequence[str]) -> list[str]:
    cleaned: set[str] = set()  # // CHANGED
    for raw in paths:
        if not str(raw).strip():
            continue
        path = normalize_posix_path(str(raw))
        if PureWindowsPath(path).anchor or ".." in path.split("/"):
            raise ClaimError("INVALID_CLAIM_PATH", f"Expected a repository-relative path: {raw!r}")
        cleaned.add("/".join(part for part in path.split("/") if part not in ("", ".")) or "**")
    out = sorted(cleaned)
    if not out:
        raise ClaimError("EMPTY_PATHS", "At least one repository-relative path or glob is required.")
    return out


def _compute_impact_modules(
    repo: Path,
    target_paths: Sequence[str],
    graph: dict[str, Any] | None = None,
) -> set[str]:
    """Compute transitive reverse-dependent Python modules impacted by *target_paths*."""
    sym_graph = graph if graph is not None else testmap(repo)
    if not sym_graph:
        return set()

    impacted_files: set[str] = set()
    for rel in sorted(sym_graph.keys()):
        if any(paths_overlap(rel, pat) or glob_match(rel, pat) for pat in target_paths):
            impacted_files.add(rel)

    if not impacted_files:
        return set()

    # Traverse reverse dependency edges to a fixed point (handles core <- mid <- leaf).
    impacted_modules: set[str] = {sym_graph[rel].owner for rel in impacted_files}
    changed = True
    while changed:
        changed = False
        for rel, bindings in sym_graph.items():
            if rel in impacted_files:
                continue
            for _src, dst, _lineno in bindings.edges:
                if any(dst == mod or dst.startswith(mod + ".") for mod in impacted_modules):
                    impacted_files.add(rel)
                    impacted_modules.add(bindings.owner)
                    changed = True
                    break
    return impacted_files


def detect_claim_conflicts(
    repo: str | Path,
    paths: Sequence[str],
    existing_claims: Sequence[dict[str, Any]],
    *,
    owner: str = "",
    issue_or_pr: str = "",
    check_semantic: bool = True,
    now: float | None = None,
    graph: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Detect active path (glob/prefix) and transitive semantic (impact_closure) conflicts."""
    repo_path = Path(repo).expanduser().resolve()
    ts = time.time() if now is None else float(now)
    norm_paths = _normalize_paths(paths)
    conflicts: list[dict[str, Any]] = []

    # // CHANGED Skip the graph if no other live reservation applies.
    applicable = [c for c in existing_claims if c.get("status", "active") == "active"
                  and float(c.get("expires_at", 0.0)) > ts
                  and not (owner and issue_or_pr and c.get("owner") == owner and c.get("issue_or_pr") == issue_or_pr)]
    if not applicable:
        return conflicts
    sym_graph: dict[str, Any] | None = graph
    target_impact: set[str] = set()
    if check_semantic and repo_path.is_dir():
        if sym_graph is None:
            sym_graph = testmap(repo_path)
        target_impact = _compute_impact_modules(repo_path, norm_paths, graph=sym_graph)

    for claim in applicable:
        other_paths = [str(p) for p in claim.get("paths", [])]
        path_hits = sorted(
            {
                f"{p}<->{q}"
                for p in norm_paths
                for q in other_paths
                if paths_overlap(p, q)
            }
        )
        if path_hits:
            conflicts.append(
                {
                    "conflict_type": "path_overlap",
                    "claim_id": claim.get("claim_id", ""),
                    "owner": claim.get("owner", ""),
                    "issue_or_pr": claim.get("issue_or_pr", ""),
                    "overlapping": path_hits,
                    "expires_at": float(claim.get("expires_at", 0.0)),
                }
            )
            continue

        if check_semantic and sym_graph:
            other_impact = _compute_impact_modules(repo_path, other_paths, graph=sym_graph)
            shared_impact = sorted(target_impact & other_impact)
            if shared_impact:
                conflicts.append(
                    {
                        "conflict_type": "semantic_impact",
                        "claim_id": claim.get("claim_id", ""),
                        "owner": claim.get("owner", ""),
                        "issue_or_pr": claim.get("issue_or_pr", ""),
                        "overlapping": shared_impact,
                        "expires_at": float(claim.get("expires_at", 0.0)),
                    }
                )
    return conflicts


def _row_to_claim(row: Any) -> dict[str, Any]:
    paths_raw = json.loads(str(row["paths_json"]))
    return {
        "claim_id": str(row["claim_id"]),
        "owner": str(row["owner"]),
        "issue_or_pr": str(row["issue_or_pr"]),
        "paths": list(paths_raw) if isinstance(paths_raw, list) else [],
        "acquired_at": float(row["acquired_at"]),
        "expires_at": float(row["expires_at"]),
        "status": str(row["status"]),
    }


def _read_active_rows(conn: sqlite3.Connection, *, ts: float, include_expired: bool = False) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"SELECT claim_id, owner, issue_or_pr, paths_json, acquired_at, expires_at, status "
        f"FROM {CLAIMS_TABLE} ORDER BY claim_id"
    ).fetchall()
    claims = [_row_to_claim(r) for r in rows]
    if not include_expired:
        claims = [c for c in claims if c["status"] == "active" and c["expires_at"] > ts]
    return claims


def _export_claims_json(repo: Path, store: StateStore, *, now: float) -> Path:
    dest = _export_path(repo)
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_suffix(f".{secrets.token_hex(8)}.tmp")
    conn = store._connect()
    try:  # // CHANGED Serialize snapshot and atomic publication with registry writes.
        conn.execute("BEGIN IMMEDIATE")
        payload = {"schema": CLAIMS_SCHEMA, "claims": _read_active_rows(conn, ts=now)}
        temp.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                        encoding="utf-8", newline="\n")
        temp.replace(dest)
        conn.execute("COMMIT")
    finally:
        conn.close()
        temp.unlink(missing_ok=True)
    return dest


def _list_claims_from_store(
    store: StateStore,
    *,
    include_expired: bool = False,
    now: float | None = None,
) -> list[dict[str, Any]]:
    _ensure_table(store)
    ts = time.time() if now is None else float(now)
    conn = store._connect()
    try:
        return _read_active_rows(conn, ts=ts, include_expired=include_expired)
    finally:
        conn.close()


def list_claims(
    repo: str | Path,
    *,
    include_expired: bool = False,
    now: float | None = None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """List repo scope claims sorted by claim_id without creating state.db."""
    repo_path = Path(repo).expanduser().resolve()
    target = db_path if db_path is not None else _db_path(repo_path)
    if not target.is_file():
        return []
    ts = time.time() if now is None else float(now)
    try:
        with read_state(target) as conn:  # // CHANGED
            return _read_active_rows(conn, ts=ts, include_expired=include_expired)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise


def acquire_claim(
    repo: str | Path,
    *,
    owner: str,
    issue_or_pr: str,
    paths: Sequence[str],
    ttl_sec: float = DEFAULT_CLAIM_TTL_SEC,
    check_semantic: bool = True,
    now: float | None = None,
    db_path: Path | None = None,
    export: bool = True,
    before_commit: Callable[[], None] | None = None,  # // CHANGED
) -> dict[str, Any]:
    """Acquire or extend an owner/issue reservation. Release explicitly to drop paths."""
    repo_path = Path(repo).expanduser().resolve()
    clean_owner = str(owner or "").strip()
    clean_issue = str(issue_or_pr or "").strip()
    if not clean_owner:
        raise ClaimError("INVALID_OWNER", "owner is required.")
    if not clean_issue:
        raise ClaimError("INVALID_ISSUE", "issue_or_pr is required.")
    norm_paths = _normalize_paths(paths)
    ttl = max(1.0, float(ttl_sec))

    store = StateStore(db_path if db_path is not None else _db_path(repo_path))
    _ensure_table(store)

    # Pre-build symbol graph outside the SQLite write lock to keep lock hold time tiny.
    sym_graph = testmap(repo_path) if (check_semantic and repo_path.is_dir()) else None

    claim_id = ""
    conflicts: list[dict[str, Any]] = []

    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        ts = time.time() if now is None else float(now)  # // CHANGED TTL starts under lock.
        expires_at = ts + ttl
        existing = _read_active_rows(conn, ts=ts, include_expired=False)
        existing_same = next((c for c in existing if c["owner"] == clean_owner
                              and c["issue_or_pr"] == clean_issue), None)
        if existing_same:  # // CHANGED Reacquisition extends the existing reservation.
            norm_paths = sorted(set(norm_paths).union(existing_same["paths"]))
        conflicts = detect_claim_conflicts(
            repo_path,
            norm_paths,
            existing,
            owner=clean_owner,
            issue_or_pr=clean_issue,
            check_semantic=check_semantic,
            now=ts,
            graph=sym_graph,
        )
        if conflicts:
            conn.execute("ROLLBACK")
        else:
            claim_id = str(existing_same["claim_id"]) if existing_same else f"claim-{secrets.token_hex(6)}"
            conn.execute(f"DELETE FROM {CLAIMS_TABLE} WHERE expires_at <= ? OR status != 'active'", (ts,))
            conn.execute(
                f"INSERT OR REPLACE INTO {CLAIMS_TABLE} "
                "(claim_id, owner, issue_or_pr, paths_json, acquired_at, expires_at, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'active')",
                (claim_id, clean_owner, clean_issue, json.dumps(norm_paths, separators=(",", ":")), ts, expires_at),
            )
            if before_commit is not None:  # // CHANGED Roll back on cancellation.
                before_commit()
            conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    if conflicts:
        return {
            "status": "conflict",
            "code": "SCOPE_CLAIM_CONFLICT",
            "owner": clean_owner,
            "issue_or_pr": clean_issue,
            "paths": norm_paths,
            "conflicts": conflicts,
        }

    exported = _export_claims_json(repo_path, store, now=ts).as_posix() if export else ""
    claim = {
        "claim_id": claim_id,
        "owner": clean_owner,
        "issue_or_pr": clean_issue,
        "paths": norm_paths,
        "acquired_at": ts,
        "expires_at": expires_at,
        "status": "active",
    }
    return {
        "status": "ok",
        "claim": claim,
        "exported_path": exported,
    }


def release_claim(
    repo: str | Path,
    claim_id: str,
    *,
    owner: str = "",
    now: float | None = None,
    db_path: Path | None = None,
    export: bool = True,
) -> dict[str, Any]:
    """Release an active claim by claim_id; requires a matching non-empty owner."""
    repo_path = Path(repo).expanduser().resolve()
    clean_id = str(claim_id or "").strip()
    clean_owner = str(owner or "").strip()
    if not clean_id:
        raise ClaimError("INVALID_CLAIM_ID", "claim_id is required.")
    if not clean_owner:
        return {
            "status": "forbidden",
            "code": "OWNER_REQUIRED",
            "claim_id": clean_id,
            "released": False,
        }
    ts = time.time() if now is None else float(now)
    store = StateStore(db_path if db_path is not None else _db_path(repo_path))
    _ensure_table(store)

    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"SELECT owner FROM {CLAIMS_TABLE} WHERE claim_id = ?",
            (clean_id,),
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return {"status": "not_found", "claim_id": clean_id, "released": False}
        if str(row["owner"]) != clean_owner:
            conn.execute("ROLLBACK")
            return {
                "status": "forbidden",
                "code": "CLAIM_OWNER_MISMATCH",
                "claim_id": clean_id,
                "released": False,
            }
        conn.execute(f"DELETE FROM {CLAIMS_TABLE} WHERE claim_id = ?", (clean_id,))
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    exported = _export_claims_json(repo_path, store, now=ts).as_posix() if export else ""
    return {"status": "ok", "claim_id": clean_id, "released": True, "exported_path": exported}


def check_claim_conflicts(
    repo: str | Path,
    paths: Sequence[str],
    *,
    owner: str = "",
    issue_or_pr: str = "",
    check_semantic: bool = True,
    now: float | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Read-only conflict check against currently active claims."""
    repo_path = Path(repo).expanduser().resolve()
    norm_paths = _normalize_paths(paths)
    active = list_claims(repo_path, include_expired=False, now=now, db_path=db_path)
    conflicts = detect_claim_conflicts(
        repo_path,
        norm_paths,
        active,
        owner=owner,
        issue_or_pr=issue_or_pr,
        check_semantic=check_semantic,
        now=now,
    )
    return {
        "status": "conflict" if conflicts else "ok",
        "paths": norm_paths,
        "conflicts": conflicts,
        "active_count": len(active),
    }
