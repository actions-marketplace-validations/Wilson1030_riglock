"""Signed staged-check events in the owner's repository state directory. // CHANGED"""

import hashlib
import hmac
import json
import re
import sqlite3
import os
import secrets
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from riglock import dispatch
from riglock.tasks.ledger import repo_state_dir

Row = dict[str, Any]


def _check_root(repo: Path) -> Path:
    return repo_state_dir(repo) / "checks"


def _encode(row: Row) -> bytes:
    return (json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _read(root: Path, key: bytes) -> tuple[list[Row], list[Row], str]:
    path = root / "events.jsonl"
    failures = root / "failures.jsonl"
    anchor = root / "head.mac"
    prev = "0" * 64
    events: list[Row] = []
    rows: list[Row] = []
    if not any(p.exists() for p in (path, failures, anchor)):
        if (root / "initialized").exists():
            raise ValueError("missing signed history")
        return events, rows, prev
    for raw in path.read_bytes().splitlines(keepends=True):
        event = json.loads(raw)
        if not isinstance(event, dict) or raw != _encode(event) or event["prev_line_sha256"] != prev:
            raise ValueError("invalid event chain")
        sig = event.pop("hmac")
        if not hmac.compare_digest(sig, dispatch.record_mac(key, "check-v1", event)):
            raise ValueError("invalid event signature")
        events.append(event)
        rows.extend(event["failures"])
        prev = hashlib.sha256(raw).hexdigest()
    if failures.read_bytes() != b"".join(map(_encode, rows)) or anchor.read_bytes() != hmac.digest(
        key, prev.encode(), "sha256"
    ):
        raise ValueError("invalid failure projection or tail")
    return events, rows, prev


def _key(root: Path, repo: Path, *, create: bool = False) -> bytes:
    if root.resolve().is_relative_to(repo.resolve()):
        raise ValueError("event signing key must be outside the repository")
    path = root / "events.key"
    if create and not path.exists() and not (root / "events.jsonl").exists():  # // CHANGED
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(secrets.token_bytes(32))
    key = path.read_bytes()
    if len(key) != 32:
        raise ValueError("invalid event key")
    return key


def _failures(events: list[Row], rows: list[Row], violations: list[Row]) -> list[Row]:
    failures: list[Row] = []
    seen = {r["violation_code"] for r in rows}
    for v in violations:
        code = str(v.get("rule_id", "CHECK_FAILED"))
        if any(r["violation_code"] == code for r in failures):
            continue
        failures.append(
            dict(
                id=f"{len(events) + 1}-{len(failures) + 1}",
                mode_id="pre-commit",
                check_id="staged",
                violation_code=code,
                needs_gate=code in seen,
                file=str(v.get("file", ".")).replace("\\", "/"),
                example=v.get("example", ""),
            )
        )
    return failures


def record(
    repo: Path,
    change: str,
    passed: bool,
    elapsed: float,
    violations: list[Row],
    *,
    override: bool = False,
    receipt: str = "",
    preview: bool = False,
) -> None:
    root = _check_root(repo)
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "events.lock")) as lock:
        lock.execute("BEGIN IMMEDIATE")
        key = _key(root, repo, create=True)  # // CHANGED
        events, rows, prev = _read(root, key)
        if passed and violations and not override:
            raise ValueError("manual override requires authorization")
        if override:
            receipt = ""
            from riglock.policy.authorization import verify_authorization_ticket

            paths = [str(v["file"]) for v in violations if v.get("rule_id", "anti_gaming_assertion_drop") == "anti_gaming_assertion_drop"]
            if passed and len(paths) != len(violations):
                raise ValueError("authorization cannot override unrelated checks")
            if not paths or not verify_authorization_ticket(repo, paths, scope="test_edit", consume=passed and not preview)[0]:
                raise ValueError("invalid override ticket")
        failures = _failures(events, rows, violations)
        event: Row = dict(
            prev_line_sha256=prev,
            change=change,
            passed=passed,
            elapsed_ms=elapsed,
            timestamp=time.time(),
            failures=failures,
            override=override,
            preview=preview,
            authorized_paths=sorted(paths) if override else [],
            receipt=receipt,
        )
        event["hmac"] = dispatch.record_mac(key, "check-v1", event)
        raw = _encode(event)
        with (root / "events.jsonl").open("ab") as stream:
            stream.write(raw)
        with (root / "failures.jsonl").open("ab") as stream:
            stream.writelines(map(_encode, failures))
        (root / "initialized").touch()
        (root / "head.mac").write_bytes(hmac.digest(key, hashlib.sha256(raw).hexdigest().encode(), "sha256"))


def _verified(repo: Path) -> tuple[list[Row], list[Row], str]:
    root = _check_root(repo)
    # // CHANGED Readers validate the signed projection without opening the writer lock.
    if not (root / "events.jsonl").exists():
        if any((root / p).exists() for p in ("events.lock", "events.key", "head.mac", "failures.jsonl", "initialized")):
            raise ValueError("missing events")
        return [], [], ""
    return _read(root, _key(root, repo))


def metrics(repo: Path, since: float = 0) -> Row:
    from statistics import median

    try:
        events, _, _ = _verified(repo)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        return {"ledger_verified": False}
    events = [e for e in events if e["timestamp"] >= since]
    first: dict[str, bool] = {}
    for event in events:
        first.setdefault(event["change"], event["passed"])
    rows = [r for e in events for r in e["failures"]]
    return dict(
        ledger_verified=True,
        first_pass_rate=sum(first.values()) / len(first) if first else None,
        recurrence_rate=sum(r["needs_gate"] for r in rows) / len(rows) if rows else None,
        gate_catch_rate=sum(bool(e["failures"]) for e in events) / len(events) if events else None,
        median_check_ms=median(e["elapsed_ms"] for e in events) if events else None,
    )


def draft(repo: Path, failure_id: str) -> Row:
    from riglock.tasks.invariants import SCHEMA, verify_invariant_spec

    _, rows, _ = _verified(repo)
    for row in rows:
        if row["id"] == failure_id and row["example"]:
            example = row["example"]
            spec = dict(
                schema=SCHEMA,
                id="failure-" + failure_id,
                description=row["violation_code"],
                rule_type="forbidden_regex",
                pattern=r"(?m)^" + re.escape(example) + "$",
                path_globs=[row["file"]],
                red_example=example,
                green_example="\n",
            )
            check = verify_invariant_spec(spec)
            if check["status"] != "pass":
                raise ValueError(str(check))
            return spec
    raise ValueError("Unknown failure or missing source example")
