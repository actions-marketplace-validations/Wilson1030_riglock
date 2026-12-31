"""Content-addressed index of staged Git blobs. // CHANGED"""

import ast
import functools
import hashlib
import json
import sys
import subprocess
import time
from pathlib import Path
from typing import Any

from riglock import __version__
from riglock.events import _check_root
from riglock.policy.failure_packs import pack_state_digest


DIFF_ARGS = ("-c", "core.quotePath=false", "diff", "--src-prefix=a/", "--dst-prefix=b/", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z", "--patch",
             "--unified=0", "--no-color", "--text", "--no-ext-diff", "--no-textconv")  # // CHANGED


@functools.lru_cache(maxsize=128)
def parse(source: str, filename: str) -> ast.Module:
    return ast.parse(source, filename=filename)


def _fingerprint(repo: Path, raw: bytes, policy: dict[str, Any], *, read_only: bool = False) -> str:
    cache = _check_root(repo) / ".riglock"
    path = cache / "tree_index.json"
    version = json.dumps([__version__, sys.version, policy, pack_state_digest(repo)], sort_keys=True)
    try:
        prior = json.loads(path.read_bytes())
    except (OSError, ValueError):
        prior = {}
    parts = raw.rstrip(b"\0").split(b"\0") if raw else []
    leaves = {}
    for meta, name in sorted(zip(parts[::2], parts[1::2]), key=lambda item: item[1]):
        rel = name.decode("utf8", "surrogateescape")
        token = meta.decode("ascii")
        old = prior.get("leaves", {}).get(rel)
        if old and old[0] == token and prior.get("version") == version:
            leaves[rel] = old
        else:
            leaves[rel] = [token, hashlib.sha256(meta + b"\0" + name).hexdigest()]
    root = hashlib.sha256((version + "".join(v[1] for v in leaves.values())).encode()).hexdigest()
    if not read_only and prior.get("root") != root:
        cache.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(dict(version=version, root=root, leaves=leaves), sort_keys=True), encoding="utf8", newline="\n"
        )
    return root


def fingerprint(repo: Path, raw: bytes, policy: dict[str, Any]) -> str:
    return _fingerprint(repo, raw, policy, read_only=False)


def receipt(raw: bytes) -> str:
    base = Path(__file__).parent
    digest = hashlib.sha256(raw)
    digest.update((sys.version + __version__).encode())
    for name in ("git_gate.py", "static_quality_gate.py", "tree_index.py", "../policy/risk.py", "../policy/env.py", "../policy/failure_packs.py"):
        digest.update((base / name).read_bytes())
    return digest.hexdigest()


def _receipt_for_repo(repo: Path, raw: bytes, pack_digest: str | None = None) -> str:
    digest = hashlib.sha256(receipt(raw).encode("ascii"))
    token = pack_state_digest(repo) if pack_digest is None else pack_digest
    digest.update(token.encode("ascii"))
    return digest.hexdigest()


def index_generation(repo: Path) -> tuple[int, ...]:
    """Detect Git index replacement across separate readers, including linked worktrees."""
    directory = repo / ".git"
    if directory.is_file():
        directory = repo / directory.read_text(encoding="utf8").strip().removeprefix("gitdir: ")
    try:
        info = (directory / "index").stat()
    except FileNotFoundError:
        return ()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def reuse(repo: Path, fmt: str) -> bool:
    return _probe(repo, fmt, [])


def _probe(repo: Path, fmt: str, pending: list[bytes], *, read_only: bool = False) -> bool:
    """Replay signed pure-Python results only. Policy, tests and tools always run live."""
    from riglock.events import _verified, record
    from riglock.policy.env import scrubbed_env

    start = time.perf_counter()
    try:
        events, _, _ = _verified(repo)
        if not events or not events[-1].get("receipt") or not events[-1]["passed"]:
            return False
        policy = ".project/RISK_POLICY.json"
        if (repo / policy).exists():
            return False
        env = scrubbed_env()
        generation = index_generation(repo)
        with subprocess.Popen(["git", "ls-files", "--", policy], cwd=repo, env=env, stdout=subprocess.PIPE) as proc:
            raw = subprocess.check_output(
                ["git", *DIFF_ARGS], cwd=repo, env=env
            )
            if proc.communicate()[0] or proc.returncode or generation != index_generation(repo) or (repo / policy).exists():
                return False
        raw = raw.replace(b"\r\n", b"\n")
        token = _receipt_for_repo(repo, raw)
        if token != events[-1]["receipt"]:
            if raw and not (repo / policy).exists():
                pending.append(raw)
            return False
        if not read_only:
            record(repo, events[-1]["change"], True, (time.perf_counter() - start) * 1000, [], receipt=token)
    except (ValueError, KeyError, TypeError, OSError, subprocess.CalledProcessError):
        return False
    count = len(raw.partition(b"\0\0")[0].split(b"\0")) // 2
    if fmt == "json":
        from riglock.gate.envelope import build_envelope

        data = dict(
            task="",
            mode="pre-commit",
            computed_mode="pre-commit",
            diff_stat=f"{count} staged files",
            evidence=str(repo),
            evidence_path=str(repo),
        )
        print(json.dumps(build_envelope(status="ok", data=data), separators=(",", ":"), ensure_ascii=False))
    else:
        print(f"status=ok mode=pre-commit diff={count} staged files evidence={repo}")
    return True
