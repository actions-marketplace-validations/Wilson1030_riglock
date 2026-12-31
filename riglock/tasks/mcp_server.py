"""Zero-dependency async-capable stdio MCP server exposing RigLock tools.

Speaks newline-delimited JSON-RPC 2.0 over stdin/stdout. Stdout is reserved
strictly for JSON-RPC messages; diagnostics go to stderr only.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor  # // CHANGED
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, TextIO, TypeGuard

from riglock import __version__
from riglock.bridge import (
    BridgeError,
    discover_host_level1,
    register_host,
    set_host_tier,
)
from riglock.dispatch import DispatchError
from riglock.storage.store import LeaseContentionError, StateStore
from riglock.tasks import TaskError, TaskManager
import riglock.tasks.claims as claims_mod
import riglock.tasks.invariants as invariants
import riglock.tasks.lander as lander_mod
import riglock.tasks.prompt as prompt_mod
import riglock.tasks.proof as proof_mod

PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
)
REQUEST_CANCELLED_CODE = -32800

TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "acquire_scope",
        "description": (
            "Acquire a task write lock and create an isolated task worktree "
            "via RigLock task init."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Unique task identifier."},
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Repository-relative paths to lock for writing.",
                },
                "risk": {
                    "type": "string",
                    "enum": ["fast", "standard", "high"],
                    "description": "Optional requested risk tier (cannot downgrade policy).",
                },
                "provider": {"type": "string", "description": "Author provider name."},
                "author_dispatch_id": {"type": "string", "description": "Author dispatch ID."},
                "feature": {"type": "string", "description": "Feature ID in .project/FEATURE_MAP.json."},
                "spec_tests": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Spec/acceptance test files to SHA-256 hash-lock.",
                },
                "offline": {"type": "boolean", "description": "Disable pushes locally."},
                "pid": {"type": "integer", "description": "Optional owning process PID."},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "get_sliced_context",
        "description": (
            "Assemble a safe 4-part dependency-graph sliced prompt with symlink "
            "confinement and token budgeting via RigLock task prompt."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Existing task identifier."},
                "goal": {"type": "string", "description": "Task goal included in Part 1."},
                "max_tokens": {
                    "type": "integer",
                    "description": "Hard estimated token budget (default: 8000).",
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "verify_change",
        "description": (
            "Run scrubbed-env verification gates (AST assertion preservation, invariants, "
            "ratchet, failure fingerprint) and build a riglock-proof-v1 envelope."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Existing task identifier."},
                "provider": {"type": "string", "description": "Optional author provider."},
                "risk": {
                    "type": "string",
                    "enum": ["fast", "standard", "high"],
                    "description": "Optional risk tier (cannot downgrade policy).",
                },
                "dispatch_id": {"type": "string", "description": "Author dispatch ID."},
                "verifier_dispatch_id": {"type": "string", "description": "Independent verifier dispatch ID."},
                "verifier_provider": {"type": "string", "description": "Verifier provider name."},
                "verifier_worktree": {"type": "string", "description": "Verifier worktree path."},
                "verdict": {"type": "string", "description": "Verifier verdict (default: PASS)."},
                "test_cmd": {"type": "string", "description": "Optional targeted regression test command."},
                "timeout": {"type": "number", "description": "Gate/test timeout in seconds (default: 120)."},
                "proof_out": {"type": "string", "description": "Optional output path for riglock-proof-v1 JSON."},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "record_invariant",
        "description": (
            "Self-verify an invariant against its red_example (must fail) and "
            "green_example (must pass), then persist it to .riglock/invariants/<id>.json."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Invariant identifier."},
                "description": {"type": "string", "description": "Short rule description."},
                "rule_type": {
                    "type": "string",
                    "enum": ["forbidden_regex", "forbidden_import", "forbidden_call"],
                },
                "pattern": {"type": "string", "description": "Regex, import module, or call name."},
                "path_globs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Repository-relative file globs.",
                },
                "red_example": {"type": "string", "description": "Snippet that MUST violate the invariant."},
                "green_example": {"type": "string", "description": "Snippet that MUST pass the invariant."},
            },
            "required": ["id", "description", "rule_type", "pattern", "path_globs", "red_example", "green_example"],
        },
    },
    {
        "name": "riglock_register_host",
        "description": (
            "Level-2 self-registration for unknown Bot/Agent hosts: accepts available model/"
            "subagent descriptors and capabilities, scores them into the 8 logical tiers "
            "with 0 tokens, and persists the profile to .riglock/state.db."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "host_name": {"type": "string", "description": "Host platform identifier."},
                "models": {"type": "array", "description": "Available model names or descriptor objects."},
                "capabilities": {"type": "object", "description": "Host capabilities (can_select_model, can_resume, native_worktree)."},
                "mode": {"type": "string", "enum": ["mode_a", "mode_b"], "description": "Preferred bridge dispatch mode."},
            },
            "required": ["host_name"],
        },
    },
    {
        "name": "riglock_set_tier",
        "description": "Override one logical tier mapping for a registered host profile in .riglock/state.db.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "host_name": {"type": "string", "description": "Registered host identifier."},
                "tier": {"type": "string", "description": "Logical tier name (e.g. BUILD or TIER_AUDIT)."},
                "model": {"type": "string", "description": "Target model or subagent name."},
                "effort": {"type": "string", "description": "Optional effort level (low, medium, high)."},
            },
            "required": ["host_name", "tier", "model"],
        },
    },
    {
        "name": "riglock_claim_scope",
        "description": (
            "Acquire a repo/issue-level Scope Claim before editing. Detects glob/prefix "
            "and symbol-graph impact_closure conflicts and fails closed on collision."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "owner": {"type": "string", "description": "Human or agent owner identifier."},
                "issue_or_pr": {"type": "string", "description": "Linked issue or PR identifier."},
                "paths": {"type": "array", "items": {"type": "string"}, "description": "Paths or globs to claim."},
                "ttl_sec": {"type": "number", "description": "Claim TTL in seconds (default: 3600)."},
                "check_semantic": {"type": "boolean", "description": "Enable symbol-graph conflict check."},
            },
            "required": ["owner", "issue_or_pr", "paths"],
        },
    },
    {
        "name": "riglock_land_check",
        "description": (
            "Run a read-only 0-token speculative merge check (claims + symbol-graph + "
            "git merge-tree --write-tree) against the target branch without mutating refs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "candidate_ref": {"type": "string", "description": "Candidate branch or commit SHA."},
                "target_branch": {"type": "string", "description": "Target branch (default: main)."},
                "owner": {"type": "string", "description": "Optional candidate owner."},
                "issue_or_pr": {"type": "string", "description": "Optional linked issue or PR."},
                "check_claims": {"type": "boolean", "description": "Check active scope claims (default: true)."},
                "check_semantic": {"type": "boolean", "description": "Check symbol-graph conflicts (default: true)."},
            },
            "required": ["candidate_ref"],
        },
    },
)


def _negotiate_protocol_version(requested: Any) -> str:
    if isinstance(requested, str) and requested.strip() in SUPPORTED_PROTOCOL_VERSIONS:
        return requested.strip()
    if isinstance(requested, str) and requested.strip():
        return SUPPORTED_PROTOCOL_VERSIONS[-1]
    return PROTOCOL_VERSION


def _is_valid_req_id(value: Any) -> TypeGuard[str | int]:
    """Return True if *value* is a valid hashable JSON-RPC request ID (str or non-bool int)."""
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}],
        "isError": is_error,
    }


def _opt_str(args: dict[str, Any], key: str) -> str | None:
    val = args.get(key)
    return str(val) if val else None


def _str_arg(args: dict[str, Any], key: str, default: str = "") -> str:
    val = args.get(key)
    return str(val) if val else default


def _parse_timeout(args: dict[str, Any]) -> float:
    raw = args.get("timeout", 120.0)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return 120.0


def _parse_test_cmd(args: dict[str, Any]) -> tuple[str | None, str | None]:
    """Validate optional test_cmd; return (cmd, error_message)."""
    if "test_cmd" not in args:
        return None, None
    raw = args["test_cmd"]
    if not isinstance(raw, str) or not raw.strip():
        return None, "test_cmd must be a non-empty string when provided."
    return raw.strip(), None


def _requested_proof_failure(test_cmd: Any, proof_out: dict[str, Any] | None) -> str | None:
    """Return a failure reason when a requested regression proof did not verify."""
    if not test_cmd:
        return None
    if not isinstance(proof_out, dict):
        return "Requested regression proof did not return a valid proof envelope."
    r2g = proof_out.get("red_to_green")
    if isinstance(r2g, dict) and r2g.get("verified") is True:
        return None
    reason = str(r2g.get("reason") or "").strip() if isinstance(r2g, dict) else ""
    return reason or "Requested regression proof failed verification."


def _run_verify_proof(
    manager: TaskManager,
    task_id: str,
    test_cmd: str | None,
    proof_out_path: str | None,
    timeout: float,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        proof_out = proof_mod.prove_task(
            manager,
            task_id,
            test_cmd=test_cmd,
            out_path=proof_out_path,
            timeout=timeout,
        )
    except Exception as exc:
        return None, str(exc).strip() or type(exc).__name__
    return proof_out, _requested_proof_failure(test_cmd, proof_out)


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


class RigLockMCPServer:
    """Thin unprivileged JSON-RPC 2.0 server wrapping the riglock.tasks kernel."""

    def __init__(
        self,
        repo: str | Path = ".",
        *,
        state_root: str | Path | None = None,
        hmac_key_file: str | Path | None = None,
        manifest: str | Path | None = None,
        progress_sink: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.repo = Path(repo).expanduser().resolve()
        self.state_root = state_root
        self.hmac_key_file = hmac_key_file
        self.manifest = manifest
        self._progress_sink = progress_sink
        self._current = threading.local()  # // CHANGED
        self._committed: set[threading.Event] = set()  # // CHANGED
        self._in_flight_lock = threading.Lock()
        self._in_flight: dict[str | int, threading.Event] = {}
        self.client_info: dict[str, Any] = {}
        self.negotiated_protocol_version: str = PROTOCOL_VERSION

    def _state_store(self) -> StateStore:
        return StateStore(self.repo / ".riglock" / "state.db")

    def _emit_progress(
        self,
        token: Any,
        progress: float,
        *,
        total: float = 100.0,
        message: str = "",
    ) -> None:
        if token is None or self._progress_sink is None:
            return
        params: dict[str, Any] = {
            "progressToken": token,
            "progress": float(progress),
            "total": float(total),
        }
        if message:
            params["message"] = message
        self._progress_sink(
            {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": params,
            }
        )

    def _manager(self, pid: int | None = None) -> TaskManager:
        return TaskManager(
            self.repo,
            state_root=self.state_root,
            hmac_key_file=self.hmac_key_file,
            manifest=self.manifest,
            pid=pid,
        )

    def _begin_write(self) -> None:
        # // CHANGED Linearize cancellation against the irreversible write.
        key = getattr(self._current, "key", None)
        if key is None:
            return
        with self._in_flight_lock:
            event = self._in_flight.get(key)
            if event is not None and event.is_set():
                raise InterruptedError("Cancelled before write")
            if event is not None:
                self._committed.add(event)

    def _finish_request(self, key: str | int, event: threading.Event) -> None:
        with self._in_flight_lock:
            if self._in_flight.get(key) is event:
                del self._in_flight[key]
                self._committed.discard(event)

    def _call_acquire_scope(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            return _tool_result({"status": "fail", "code": "MISSING_TASK_ID", "error": "task_id is required."}, is_error=True)
        paths = args.get("paths") or []
        spec_tests = args.get("spec_tests") or None
        pid_raw = args.get("pid")
        pid = int(pid_raw) if isinstance(pid_raw, int) and not isinstance(pid_raw, bool) else None
        manager = self._manager(pid=pid)
        self._begin_write()  # // CHANGED
        out = manager.init(
            task_id,
            risk=args.get("risk") or None,
            paths=list(paths) if isinstance(paths, list) else [],
            provider=args.get("provider") or None,
            author_dispatch_id=args.get("author_dispatch_id") or None,
            feature=str(args.get("feature") or ""),
            offline=bool(args.get("offline", False)),
            spec_tests=list(spec_tests) if isinstance(spec_tests, list) else None,
        )
        return _tool_result(out, is_error=(out.get("status") == "fail"))

    def _call_get_sliced_context(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            return _tool_result({"status": "fail", "code": "MISSING_TASK_ID", "error": "task_id is required."}, is_error=True)
        max_tokens_raw = args.get("max_tokens", prompt_mod.DEFAULT_MAX_TOKENS)
        max_tokens = int(max_tokens_raw) if isinstance(max_tokens_raw, int) and not isinstance(max_tokens_raw, bool) else prompt_mod.DEFAULT_MAX_TOKENS
        out = prompt_mod.build_task_prompt(
            self._manager(),
            task_id,
            goal=str(args.get("goal") or ""),
            max_tokens=max_tokens,
        )
        return _tool_result(out, is_error=(out.get("status") == "fail"))

    def _call_verify_change(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = _str_arg(args, "task_id").strip()
        if not task_id:
            return _tool_result({"status": "fail", "code": "MISSING_TASK_ID", "error": "task_id is required."}, is_error=True)
        test_cmd, test_cmd_err = _parse_test_cmd(args)
        if test_cmd_err is not None:
            return _tool_result({"status": "fail", "code": "INVALID_TEST_CMD", "error": test_cmd_err}, is_error=True)
        timeout = _parse_timeout(args)
        manager = self._manager()
        gate_out = manager.gate(
            task_id,
            dispatch_id=_opt_str(args, "dispatch_id"),
            provider=_opt_str(args, "provider"),
            risk=_opt_str(args, "risk"),
            timeout=timeout,
            verifier_dispatch_id=_str_arg(args, "verifier_dispatch_id"),
            verifier_provider=_str_arg(args, "verifier_provider"),
            verifier_worktree=_str_arg(args, "verifier_worktree"),
            verdict=_str_arg(args, "verdict", "PASS"),
        )
        proof_out, proof_error = _run_verify_proof(manager, task_id, test_cmd, _opt_str(args, "proof_out"), timeout)
        is_err = (gate_out.get("status") == "fail") or (proof_error is not None)
        combined: dict[str, Any] = {
            "status": "fail" if is_err else gate_out.get("status", "ok"),
            "gate": gate_out,
            "proof": proof_out,
        }
        if proof_error:
            combined["proof_error"] = proof_error
        return _tool_result(combined, is_error=is_err)

    def _call_record_invariant(self, args: dict[str, Any]) -> dict[str, Any]:
        spec = {
            "schema": invariants.SCHEMA,
            "id": args.get("id", ""),
            "description": args.get("description", ""),
            "rule_type": args.get("rule_type", ""),
            "pattern": args.get("pattern", ""),
            "path_globs": list(args.get("path_globs") or []) if isinstance(args.get("path_globs"), list) else [],
            "red_example": args.get("red_example", ""),
            "green_example": args.get("green_example", ""),
        }
        self._begin_write()  # // CHANGED
        out = invariants.add_invariant(self.repo, spec)
        return _tool_result(out, is_error=(out.get("status") != "pass"))

    def _call_register_host(self, args: dict[str, Any]) -> dict[str, Any]:
        host_name = _str_arg(args, "host_name").strip()
        raw_models = args.get("models")
        models: list[Any] = raw_models if isinstance(raw_models, list) else []
        capabilities = args.get("capabilities") if isinstance(args.get("capabilities"), dict) else None
        mode = _str_arg(args, "mode", "mode_b")
        self._begin_write()  # // CHANGED
        out = register_host(self._state_store(), host_name, models, capabilities=capabilities, mode=mode)
        return _tool_result(out, is_error=False)

    def _call_set_tier(self, args: dict[str, Any]) -> dict[str, Any]:
        host_name = _str_arg(args, "host_name").strip()
        tier = _str_arg(args, "tier").strip()
        model = _str_arg(args, "model").strip()
        effort = _str_arg(args, "effort").strip()
        self._begin_write()  # // CHANGED
        out = set_host_tier(self._state_store(), host_name, tier, model, effort=effort)
        return _tool_result(out, is_error=False)

    def _call_claim_scope(self, args: dict[str, Any]) -> dict[str, Any]:
        owner = _str_arg(args, "owner").strip()
        issue_or_pr = _str_arg(args, "issue_or_pr").strip()
        raw_paths = args.get("paths")
        paths = [str(p) for p in raw_paths] if isinstance(raw_paths, list) else []
        ttl_raw = args.get("ttl_sec", claims_mod.DEFAULT_CLAIM_TTL_SEC)
        ttl_sec = (
            float(ttl_raw)
            if isinstance(ttl_raw, (int, float)) and not isinstance(ttl_raw, bool)
            else claims_mod.DEFAULT_CLAIM_TTL_SEC
        )
        check_semantic = bool(args.get("check_semantic", True))
        out = claims_mod.acquire_claim(
            self.repo,
            owner=owner,
            issue_or_pr=issue_or_pr,
            paths=paths,
            ttl_sec=ttl_sec,
            before_commit=self._begin_write,  # // CHANGED
            check_semantic=check_semantic,
        )
        return _tool_result(out, is_error=(out.get("status") != "ok"))

    def _call_land_check(self, args: dict[str, Any]) -> dict[str, Any]:
        candidate_ref = _str_arg(args, "candidate_ref").strip()
        target_branch = _str_arg(args, "target_branch", "main").strip()
        owner = _str_arg(args, "owner").strip()
        issue_or_pr = _str_arg(args, "issue_or_pr").strip()
        check_claims = bool(args.get("check_claims", True))
        check_semantic = bool(args.get("check_semantic", True))
        out = lander_mod.check_candidate(
            self.repo,
            candidate_ref,
            target_branch=target_branch,
            owner=owner,
            issue_or_pr=issue_or_pr,
            check_claims=check_claims,
            check_semantic=check_semantic,
            gate_fn=lander_mod.default_tree_gate,
        )
        return _tool_result(out, is_error=(out.get("status") != "ready"))

    def _discover_host(self, client_name: str) -> dict[str, Any]:
        if (self.repo / ".riglock").is_dir():
            try:
                store = self._state_store()
                return discover_host_level1(client_name, store=store)
            except (sqlite3.OperationalError, LeaseContentionError):
                fallback = discover_host_level1(client_name, store=None)
                fallback.pop("registration_hint", None)
                fallback["needs_registration"] = False
                fallback["profile_status"] = "unavailable"
                fallback["profile_lookup_degraded"] = True
                return fallback
        return discover_host_level1(client_name, store=None)

    def _resolve_tool_handler(self, name: Any) -> Callable[[dict[str, Any]], dict[str, Any]] | None:
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "acquire_scope": self._call_acquire_scope,
            "get_sliced_context": self._call_get_sliced_context,
            "verify_change": self._call_verify_change,
            "record_invariant": self._call_record_invariant,
            "riglock_register_host": self._call_register_host,
            "riglock_set_tier": self._call_set_tier,
            "riglock_claim_scope": self._call_claim_scope,
            "riglock_land_check": self._call_land_check,
        }
        return handlers.get(name) if isinstance(name, str) else None

    def handle_request(self, message: dict[str, Any], *, pending: threading.Event | None = None) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 message. Returns None for notifications."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid Request")

        method = message.get("method")
        req_id = message.get("id")
        is_notification = "id" not in message
        raw_params = message.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

        if method == "notifications/initialized":
            return None

        if method == "notifications/cancelled":
            target_id = params.get("requestId")
            if not _is_valid_req_id(target_id):
                return None
            with self._in_flight_lock:
                event = self._in_flight.get(target_id)
                if event is not None and event not in self._committed:
                    event.set()
            return None

        if not is_notification and req_id is not None and not _is_valid_req_id(req_id):
            return _jsonrpc_error(None, -32600, "Invalid Request: id must be a string, integer, or null.")

        if method == "ping":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "initialize":
            proto = _negotiate_protocol_version(params.get("protocolVersion"))
            self.negotiated_protocol_version = proto
            client_info = params.get("clientInfo")
            self.client_info = dict(client_info) if isinstance(client_info, dict) else {}
            client_name = str(self.client_info.get("name") or "")
            discovery = self._discover_host(client_name)
            result = {
                "protocolVersion": proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "progress": True,
                    "cancellation": True,
                },
                "serverInfo": {"name": "riglock", "version": __version__},
                "riglockDiscovery": discovery,
            }
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": result}

        if method == "tools/list":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {"tools": list(TOOLS)}}

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}
            raw_meta = params.get("_meta")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            progress_token = meta.get("progressToken")

            handler = self._resolve_tool_handler(name)
            if handler is None:
                return None if is_notification else _jsonrpc_error(req_id, -32601, f"Unknown tool: {name}")

            cancel_event: threading.Event | None = None
            cancel_key: str | int | None = None
            if not is_notification and _is_valid_req_id(req_id):
                cancel_key = req_id
                cancel_event = pending or threading.Event()  # // CHANGED
                with self._in_flight_lock:
                    if cancel_key in self._in_flight and self._in_flight[cancel_key] is not cancel_event:
                        return _jsonrpc_error(req_id, -32600, "Duplicate request id")
                    self._in_flight[cancel_key] = cancel_event

            try:
                self._current.key = cancel_key  # // CHANGED
                if cancel_event is not None and cancel_event.is_set():
                    return _jsonrpc_error(req_id, REQUEST_CANCELLED_CODE, "Request cancelled by client.")
                self._emit_progress(progress_token, 0.0, message=f"starting {name}")
                try:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError
                    if name == "verify_change":
                        self._begin_write()
                    tool_res = handler(arguments)
                except (TaskError, BridgeError, claims_mod.ClaimError, lander_mod.LandError) as exc:
                    extra = getattr(exc, "extra", {})
                    tool_res = _tool_result({"status": "fail", "code": exc.code, "error": str(exc), **extra}, is_error=True)
                except DispatchError as exc:
                    tool_res = _tool_result({"status": "fail", "code": exc.code, "error": str(exc)}, is_error=True)
                except Exception as exc:
                    tool_res = _tool_result({"status": "fail", "code": "TOOL_ERROR", "error": str(exc)}, is_error=True)

                if cancel_event is not None and cancel_event.is_set():
                    return _jsonrpc_error(req_id, REQUEST_CANCELLED_CODE, "Request cancelled by client.")

                self._emit_progress(progress_token, 100.0, message=f"completed {name}")
                return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": tool_res}
            finally:
                self._current.key = None
                if pending is None and cancel_key is not None and cancel_event is not None:
                    self._finish_request(cancel_key, cancel_event)

        if is_notification:
            return None
        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def serve_stdio(
    repo: str | Path = ".",
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    state_root: str | Path | None = None,
    hmac_key_file: str | Path | None = None,
    manifest: str | Path | None = None,
) -> int:
    """Run the newline-delimited JSON-RPC 2.0 MCP server loop on stdin/stdout."""
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr
    write_lock = threading.Lock()

    def _write_json(payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with write_lock:
            out_stream.write(encoded)
            out_stream.flush()

    server = RigLockMCPServer(
        repo,
        state_root=state_root,
        hmac_key_file=hmac_key_file,
        manifest=manifest,
        progress_sink=_write_json,
    )

    raw_lines: Iterable[str]
    if stdin is not None:
        raw_lines = stdin
    else:
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw_lines = (raw.decode("utf-8", errors="replace") for raw in buf)
        else:
            raw_lines = sys.stdin

    # // CHANGED Keep tools FIFO while the reader handles ping and cancellation.
    workers = ThreadPoolExecutor(max_workers=1)

    def _run_tool_async(message: dict[str, Any], pending: threading.Event) -> None:
        try:  # // CHANGED Reserve through response flush.
            resp = server.handle_request(message, pending=pending)
            if resp is not None:
                _write_json(resp)
        finally:
            key = message.get("id")
            if _is_valid_req_id(key):
                server._finish_request(key, pending)

    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err_stream.write(f"riglock mcp: parse error: {exc}\n")
            err_stream.flush()
            error_resp = _jsonrpc_error(None, -32700, f"Parse error: {exc}")
            _write_json(error_resp)
            continue

        if isinstance(msg, dict) and msg.get("jsonrpc") == "2.0" and msg.get("method") == "tools/call":
            pending = threading.Event()
            key = msg.get("id")
            params = msg.get("params")
            if _is_valid_req_id(key) and isinstance(params, dict) and server._resolve_tool_handler(params.get("name")):
                with server._in_flight_lock:
                    if key in server._in_flight:
                        _write_json(_jsonrpc_error(key, -32600, "Duplicate request id"))
                        continue
                    server._in_flight[key] = pending
            workers.submit(_run_tool_async, msg, pending)
            continue

        resp = server.handle_request(msg)
        if resp is not None:
            _write_json(resp)

    workers.shutdown(wait=True)  # // CHANGED
    return 0
