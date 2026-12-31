"""Dual-mode Orchestrator Bridge SPI, 3-level zero-config self-discovery,
and portable Bot SOUL/Skill mount bundle exporter.

Strict compliance guardrails:
- NEVER reads ~/.claude, ~/.codex, browser cookies, or subscription tokens.
- NEVER rotates accounts or drives consumer subscription CLIs.
- Mode A supports only public Orca CLI, official paid API endpoints, or local Ollama.
- Mode B never performs network calls or spawns vendor CLIs; it prepares a deterministic
  dispatch packet so closed Bot hosts execute using their own native subagent tools.
"""

from __future__ import annotations

import http.client  # // CHANGED
import json
import os
import subprocess
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from riglock.adapters import file_lock  # // CHANGED
from riglock.detect import PROVIDER_BY_KEY, detect_api_keys
from riglock.dispatch_policy import (
    CooldownCircuitBreaker,
    build_handoff_capsule,
    model_family,
    write_handoff_capsule,
)
from riglock.policy.env import scrubbed_env
from riglock.solver import TIER_EFFORT, TIER_ROLES, TIERS
from riglock.storage.store import StateStore

LOGICAL_TIERS: tuple[str, ...] = tuple(t.removeprefix("TIER_") for t in TIERS)

_TIER_CANONICAL: dict[str, str] = {
    name.removeprefix("TIER_"): name for name in TIERS
}
_TIER_CANONICAL.update({name: name for name in TIERS})

HOST_PROFILES_TABLE = "host_profiles"
BRIDGE_SCHEMA = "riglock-bridge-packet-v1"
HOST_PROFILE_SCHEMA = "riglock-host-profile-v1"
MOUNT_BUNDLE_SCHEMA = "riglock-bot-mount-v1"

ALLOWED_MODE_A_DRIVERS: frozenset[str] = frozenset({"orca", "official_api", "ollama"})
TRUSTED_ORCA_EXECUTABLES: frozenset[str] = frozenset({"orca", "orca.exe", "orca.cmd", "orca.bat"})
VALID_EFFORTS: frozenset[str] = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max", "default"}
)
FORBIDDEN_DRIVER_PATTERNS: tuple[str, ...] = (
    "claude",
    "codex",
    "cursor",
    "cookie",
    "oauth",
    "subscription",
)
KEY_BY_PROVIDER: dict[str, str] = {prov: key for key, prov in PROVIDER_BY_KEY.items()}

_KNOWN_HOST_ALIASES: tuple[tuple[str, str], ...] = (
    ("orca", "orca"),
    ("rex", "rex"),
    ("openbot", "openbot"),
    ("openclaw", "openclaw"),
    ("openmanus", "openmanus"),
    ("manus", "openmanus"),
    ("zed", "zed"),
    ("vscode", "vscode"),
    ("vs code", "vscode"),
    ("generic", "generic"),
)


class BridgeError(RuntimeError):
    """Structured error raised by Bridge SPI validation or dispatch."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.extra = extra


def normalize_tier(tier: str) -> str:
    """Normalize a logical tier name (e.g. ``BUILD`` or ``TIER_BUILD``) to canonical ``TIER_*``."""
    raw = str(tier or "").strip().upper()
    canonical = _TIER_CANONICAL.get(raw)
    if canonical is None:
        raise BridgeError(
            "INVALID_TIER",
            f"Unknown logical tier {tier!r}. Expected one of: {', '.join(LOGICAL_TIERS)}.",
            valid_tiers=list(LOGICAL_TIERS),
        )
    return canonical


def logical_tier_name(tier: str) -> str:
    """Return short logical tier name (e.g. ``BUILD``) without ``TIER_`` prefix."""
    return normalize_tier(tier).removeprefix("TIER_")


# ---------------------------------------------------------------------------
# WorkerDriver SPI (Mode A)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DispatchRequest:
    """Standard request passed to a Mode A WorkerDriver."""

    task_id: str
    tier: str
    mapped_model: str
    effort: str
    worktree: str
    spec_file: str
    handoff_capsule: Mapping[str, Any]
    timeout_sec: float = 300.0
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DispatchResult:
    """Standard result returned by a Mode A WorkerDriver."""

    ok: bool
    driver: str
    task_id: str
    dispatch_id: str = ""
    status: str = "completed"
    output: str = ""
    error: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class WorkerDriver(Protocol):
    """Minimal SPI implemented by active Mode A orchestrator drivers."""

    @property
    def driver_kind(self) -> str: ...

    def validate_config(self) -> None: ...

    def dispatch(self, request: DispatchRequest) -> DispatchResult: ...


def _assert_safe_driver_name(name: str) -> None:
    low = str(name or "").strip().lower()
    if low not in ALLOWED_MODE_A_DRIVERS:
        raise BridgeError(
            "FORBIDDEN_DRIVER",
            f"Driver {name!r} is not in the allowed Mode A set {sorted(ALLOWED_MODE_A_DRIVERS)}.",
        )


def _assert_trusted_orca_executable(executable: str) -> None:
    raw = str(executable or "").strip()
    if not raw:
        raise BridgeError("INVALID_DRIVER_CONFIG", "Orca executable path must be non-empty.")
    base = Path(raw).name.lower()
    for pat in FORBIDDEN_DRIVER_PATTERNS:
        if pat in base:
            raise BridgeError(
                "COMPLIANCE_VIOLATION",
                f"Refusing to invoke disallowed executable {executable!r} (matched {pat!r}).",
            )
    if base not in TRUSTED_ORCA_EXECUTABLES:
        raise BridgeError(
            "UNTRUSTED_EXECUTABLE",
            f"OrcaCLIDriver only permits trusted Orca CLI executable names {sorted(TRUSTED_ORCA_EXECUTABLES)}; got {executable!r}.",
        )


def _validate_https_endpoint(endpoint: str) -> None:
    parsed = urllib.parse.urlparse(endpoint)
    if parsed.scheme != "https" or not parsed.hostname:
        raise BridgeError(
            "INVALID_ENDPOINT",
            f"OfficialAPIDriver endpoint must be a valid https:// URL; got {endpoint!r}.",
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise BridgeError("INVALID_ENDPOINT", f"Malformed endpoint port in {endpoint!r}.") from exc
    if port is not None and not (1 <= port <= 65535):
        raise BridgeError("INVALID_ENDPOINT", f"Endpoint port out of range in {endpoint!r}.")


def _validate_loopback_ollama_url(base_url: str) -> None:
    parsed = urllib.parse.urlparse(base_url)
    if (parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
            or parsed.username is not None or parsed.query or parsed.fragment or parsed.path):  # // CHANGED
        raise BridgeError(
            "NON_LOOPBACK_OLLAMA_URL",
            f"OllamaDriver only permits loopback URLs; got {base_url!r}.",
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise BridgeError(
            "INVALID_OLLAMA_PORT",
            f"OllamaDriver URL has malformed port: {base_url!r}.",
        ) from exc
    if port is not None and not (1 <= port <= 65535):
        raise BridgeError(
            "INVALID_OLLAMA_PORT",
            f"OllamaDriver URL port must be in 1..65535; got {port} in {base_url!r}.",
        )


class OrcaCLIDriver:
    """Mode A driver invoking the public ``orca orchestration worker-start`` CLI."""

    driver_kind = "orca"

    def __init__(
        self,
        *,
        executable: str = "orca",
        agent: str = "",
        terminal: str = "",
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.executable = executable
        self.agent = str(agent or "").strip()
        self.terminal = str(terminal or "").strip()
        self._runner = runner or subprocess.run

    def validate_config(self) -> None:
        _assert_safe_driver_name(self.driver_kind)
        _assert_trusted_orca_executable(self.executable)
        if self.agent and self.terminal:
            raise BridgeError(
                "INVALID_DRIVER_CONFIG",
                "Specify either agent or terminal for OrcaCLIDriver, not both.",
            )

    def dispatch(self, request: DispatchRequest) -> DispatchResult:
        self.validate_config()
        canonical_tier = normalize_tier(request.tier)
        if not str(request.worktree or "").strip() or not str(request.spec_file or "").strip():
            raise BridgeError("INVALID_DISPATCH_REQUEST", "worktree and spec_file are required.")
        effort = str(request.effort or "").strip().lower()
        if effort and effort not in VALID_EFFORTS:
            raise BridgeError(
                "INVALID_EFFORT",
                f"Unsupported effort {request.effort!r}. Expected one of: {sorted(VALID_EFFORTS)}.",
            )
        agent = str(request.metadata.get("agent") or self.agent or "").strip()
        terminal = str(request.metadata.get("terminal") or self.terminal or "").strip()
        if bool(agent) == bool(terminal):
            raise BridgeError(
                "MISSING_TARGET_SELECTOR",
                "OrcaCLIDriver requires exactly one of agent or terminal (constructor or request.metadata).",
            )
        model = str(request.mapped_model or "").strip()
        if terminal and (model or effort):  # // CHANGED
            raise BridgeError("UNSUPPORTED_TERMINAL_ROUTE", "Terminal dispatch cannot select model or effort.")
        if effort and not model:
            raise BridgeError(
                "INVALID_DISPATCH_REQUEST",
                "OrcaCLIDriver requires a non-empty mapped_model when effort is specified.",
            )

        argv = [
            self.executable,
            "orchestration",
            "worker-start",
            "--spec-file",
            str(request.spec_file),
            "--worktree",
            str(request.worktree),
        ]
        if agent:
            argv.extend(["--agent", agent])
            if model:
                argv.extend(["--model", model])
            if effort:
                argv.extend(["--effort", effort])
        else:
            argv.extend(["--terminal", terminal])
        argv.append("--json")

        try:
            proc = self._runner(
                argv,
                stdin=subprocess.DEVNULL,  # // CHANGED
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(1.0, float(request.timeout_sec)),
                check=False,
                env=scrubbed_env(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return DispatchResult(
                ok=False,
                driver=self.driver_kind,
                task_id=request.task_id,
                status="error",
                error=str(exc),
                raw={"tier": canonical_tier},
            )
        raw_out = (proc.stdout or "").strip()
        if proc.returncode != 0:
            return DispatchResult(
                ok=False,
                driver=self.driver_kind,
                task_id=request.task_id,
                status="failed",
                output=raw_out,
                error=(proc.stderr or raw_out or f"exit {proc.returncode}").strip(),
                raw={"exit_code": proc.returncode, "tier": canonical_tier},
            )
        try:
            parsed = json.loads(raw_out) if raw_out else None
        except json.JSONDecodeError:
            parsed = None
        if not isinstance(parsed, dict):
            return DispatchResult(
                ok=False,
                driver=self.driver_kind,
                task_id=request.task_id,
                status="invalid_receipt",
                output=raw_out,
                error="Orca CLI exited 0 without a valid JSON launch receipt.",
                raw={"tier": canonical_tier},
            )
        # // CHANGED A successful exit alone is insufficient evidence of launch.
        receipt = parsed.get("result", parsed)
        if not isinstance(receipt, dict):
            receipt = {}
        raw_id = receipt.get("dispatch_id", receipt.get("dispatchId"))
        dispatch_id = raw_id.strip() if isinstance(raw_id, str) else ""
        # // CHANGED Orca's start envelope is resolved only when state is ready.
        state = receipt.get("state", receipt.get("status"))
        status = state.strip().lower() if isinstance(state, str) else ""
        if "state" in receipt:
            launched = status == "ready" and parsed.get("ok") is True and receipt.get("status", "ready") == "ready"
        else:
            launched = status in {"running", "started", "dispatched", "completed"}
        if (not dispatch_id or not launched
                or parsed.get("ok", True) is not True or receipt.get("ok", True) is not True):
            return DispatchResult(
                ok=False,
                driver=self.driver_kind,
                task_id=request.task_id,
                dispatch_id=dispatch_id,
                status=status or "invalid_receipt",
                output=raw_out,
                error=f"Orca CLI receipt missing dispatch_id or reported non-success status {status!r}.",
                raw=parsed,
            )
        return DispatchResult(
            ok=True,
            driver=self.driver_kind,
            task_id=request.task_id,
            dispatch_id=dispatch_id,
            status=status,
            output=raw_out,
            raw=parsed,
        )


# // CHANGED Only these provider-specific origins and paths receive credentials.
_API_BASES = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "deepseek": "https://api.deepseek.com/v1",
    "xai": "https://api.x.ai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}


def _dispatch_http(request: DispatchRequest, base: str, provider: str,
                   env: Mapping[str, str] | None = None) -> DispatchResult:
    """One bounded POST. Never follow redirects or include credentials in receipts."""
    driver = "ollama" if provider == "ollama" else "official_api"
    parsed = urllib.parse.urlsplit(base)
    client = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = client(parsed.hostname or "", parsed.port, timeout=request.timeout_sec)
    headers = {"Content-Type": "application/json"}
    try:
        prompt = (Path(request.worktree) / request.spec_file).read_text(encoding="utf-8")
        payload: dict[str, Any] = {"model": request.mapped_model, "messages": [{"role": "user", "content": prompt}]}
        path = "/chat/completions"
        if env is not None:
            key = env[KEY_BY_PROVIDER[provider]]
            if provider == "anthropic":
                path = "/messages"
                headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
                payload["max_tokens"] = 4096
            else:
                headers["Authorization"] = f"Bearer {key}"
        conn.request("POST", parsed.path + path, json.dumps(payload).encode(), headers)
        response = conn.getresponse()
        raw: dict[str, Any] = {"status_code": response.status}
        if response.status != 200:
            retry = response.getheader("Retry-After") or ""
            if retry.isdecimal():
                raw["retry_after"] = int(retry)
            status = "rate_limited" if response.status == 429 else "failed"
            return DispatchResult(False, driver, request.task_id, status=status, raw=raw)
        data = json.loads(response.read())
        output = data["content"][0]["text"] if provider == "anthropic" else data["choices"][0]["message"]["content"]
        if not isinstance(output, str) or not output.strip():
            raise ValueError("Empty completion")
        return DispatchResult(True, driver, request.task_id, output=output, raw=raw)
    except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError, IndexError) as exc:
        return DispatchResult(False, driver, request.task_id, status="error", error=type(exc).__name__)
    finally:
        conn.close()


class OfficialAPIDriver:
    """Mode A abstraction for official paid API providers (presence-only key check + 429 breaker)."""

    driver_kind = "official_api"

    def __init__(
        self,
        *,
        provider: str,
        api_key_env: str,
        endpoint: str = "",
        transport: Callable[[DispatchRequest], DispatchResult] | None = None,
        env: Mapping[str, str] | None = None,
        breaker: CooldownCircuitBreaker | None = None,
    ) -> None:
        self.provider = str(provider or "").strip().lower()
        self.api_key_env = str(api_key_env or "").strip()
        self.endpoint = str(endpoint or "").strip()
        self._transport = transport
        self._env = env
        self.breaker = breaker if breaker is not None else CooldownCircuitBreaker()

    def validate_config(self) -> None:
        _assert_safe_driver_name(self.driver_kind)
        if not self.provider or self.provider not in KEY_BY_PROVIDER:
            raise BridgeError(
                "UNSUPPORTED_PROVIDER",
                f"provider {self.provider!r} must be one of: {sorted(KEY_BY_PROVIDER)}.",
            )
        expected_key = KEY_BY_PROVIDER[self.provider]
        if self.api_key_env != expected_key:
            raise BridgeError(
                "PROVIDER_KEY_MISMATCH",
                f"provider {self.provider!r} requires api_key_env {expected_key!r}, got {self.api_key_env!r}.",
            )
        if self.endpoint:
            _validate_https_endpoint(self.endpoint)
            base = _API_BASES[self.provider]  # // CHANGED
            suffix = "/messages" if self.provider == "anthropic" else "/chat/completions"
            if self.endpoint.rstrip("/") not in (base, base + suffix):
                raise BridgeError("INVALID_ENDPOINT", "Endpoint does not match the configured provider.")
        # Enumerate names only; NEVER invoke Mapping.__contains__ / __getitem__ on credential values.
        source = os.environ if self._env is None else self._env
        present_names = set(iter(source))
        if self.api_key_env not in present_names:
            raise BridgeError(
                "MISSING_API_KEY_PRESENCE",
                f"Environment variable {self.api_key_env} is not present (value was not read).",
            )

    def dispatch(self, request: DispatchRequest) -> DispatchResult:
        self.validate_config()
        if self.breaker.is_open(self.provider):
            rem = self.breaker.remaining_seconds(self.provider)
            return DispatchResult(
                ok=False,
                driver=self.driver_kind,
                task_id=request.task_id,
                status="cooldown_open",
                error=f"Provider {self.provider!r} is in 429 cooldown for {rem:.1f}s.",
                raw={"status_code": 429, "retry_after": rem},
            )
        # // CHANGED Production transport is bound only at explicit dispatch.
        result = self._transport(request) if self._transport is not None else _dispatch_http(request, _API_BASES[self.provider], self.provider, os.environ if self._env is None else self._env)
        if result.raw.get("status_code") == 429 or result.status == "rate_limited":
            retry_after_raw = result.raw.get("retry_after")
            retry_after = float(retry_after_raw) if isinstance(retry_after_raw, (int, float)) else None
            self.breaker.record_rate_limit(self.provider, retry_after=retry_after)
        elif result.ok:
            self.breaker.record_success(self.provider)
        return result


class OllamaDriver:
    """Mode A driver targeting a local Ollama daemon (loopback-only URL + port + 429 breaker)."""

    driver_kind = "ollama"

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        transport: Callable[[DispatchRequest], DispatchResult] | None = None,
        breaker: CooldownCircuitBreaker | None = None,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self._transport = transport
        self.breaker = breaker if breaker is not None else CooldownCircuitBreaker()

    def validate_config(self) -> None:
        _assert_safe_driver_name(self.driver_kind)
        _validate_loopback_ollama_url(self.base_url)

    def dispatch(self, request: DispatchRequest) -> DispatchResult:
        self.validate_config()
        if self.breaker.is_open("ollama"):
            rem = self.breaker.remaining_seconds("ollama")
            return DispatchResult(
                ok=False,
                driver=self.driver_kind,
                task_id=request.task_id,
                status="cooldown_open",
                error=f"Ollama driver is in 429 cooldown for {rem:.1f}s.",
                raw={"status_code": 429, "retry_after": rem},
            )
        # // CHANGED Production transport is bound only at explicit dispatch.
        result = self._transport(request) if self._transport is not None else _dispatch_http(request, self.base_url + "/v1", "ollama")
        if result.raw.get("status_code") == 429 or result.status == "rate_limited":
            retry_after_raw = result.raw.get("retry_after")
            retry_after = float(retry_after_raw) if isinstance(retry_after_raw, (int, float)) else None
            self.breaker.record_rate_limit("ollama", retry_after=retry_after)
        elif result.ok:
            self.breaker.record_success("ollama")
        return result


def create_mode_a_driver(kind: str, **kwargs: Any) -> WorkerDriver:
    """Factory returning a validated Mode A driver or failing closed."""
    norm = str(kind or "").strip().lower()
    _assert_safe_driver_name(norm)
    driver: WorkerDriver
    if norm == "orca":
        driver = OrcaCLIDriver(**kwargs)
    elif norm == "official_api":
        driver = OfficialAPIDriver(**kwargs)
    elif norm == "ollama":
        driver = OllamaDriver(**kwargs)
    else:  # pragma: no cover - guarded by _assert_safe_driver_name
        raise BridgeError("FORBIDDEN_DRIVER", f"Unsupported driver: {kind!r}")
    driver.validate_config()
    return driver


# ---------------------------------------------------------------------------
# Host profile storage in StateStore (SQLite WAL)
# ---------------------------------------------------------------------------


def _ensure_host_profiles_table(store: StateStore) -> None:
    conn = store._connect()
    try:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HOST_PROFILES_TABLE} (
                host_name TEXT PRIMARY KEY,
                profile_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
    finally:
        conn.close()


def save_host_profile(store: StateStore, profile: Mapping[str, Any]) -> dict[str, Any]:
    """Persist a host profile dict in SQLite WAL state store."""
    import time

    _ensure_host_profiles_table(store)
    host_name = str(profile.get("host_name") or "").strip().lower()
    if not host_name:
        raise BridgeError("INVALID_HOST_NAME", "host_name must be a non-empty string.")
    record = dict(profile)
    record["schema"] = HOST_PROFILE_SCHEMA
    record["host_name"] = host_name
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            f"INSERT OR REPLACE INTO {HOST_PROFILES_TABLE} (host_name, profile_json, updated_at) VALUES (?, ?, ?)",
            (host_name, payload, time.time()),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return record


def load_host_profile(store: StateStore, host_name: str) -> dict[str, Any] | None:
    """Load a persisted host profile by normalized name, or None."""
    _ensure_host_profiles_table(store)
    key = str(host_name or "").strip().lower()
    if not key:
        return None
    conn = store._connect()
    try:
        row = conn.execute(
            f"SELECT profile_json FROM {HOST_PROFILES_TABLE} WHERE host_name = ?",
            (key,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    loaded = json.loads(str(row["profile_json"]))
    return _reconcile_profile(loaded) if isinstance(loaded, dict) else None  # // CHANGED


def _reconcile_profile(profile: dict[str, Any]) -> dict[str, Any]:
    # // CHANGED Older rows could contain unsupported overrides for fixed hosts.
    if (profile.get("capabilities") or {}).get("can_select_model") is not True:
        fixed = score_models_to_tiers(profile.get("models") or [], can_select_model=False)
        for tier, entry in fixed["tiers"].items():  # // CHANGED Preserve valid fixed-host preferences.
            old = (profile.get("tiers") or {}).get(tier) or {}
            if old.get("model") == entry["model"] and old.get("effort") in VALID_EFFORTS:
                entry["effort"] = old["effort"]
        profile.update(fixed)
    return profile


def list_host_profiles(store: StateStore) -> list[dict[str, Any]]:
    """Return all persisted host profiles sorted by host_name."""
    _ensure_host_profiles_table(store)
    conn = store._connect()
    try:
        rows = conn.execute(
            f"SELECT profile_json FROM {HOST_PROFILES_TABLE} ORDER BY host_name"
        ).fetchall()
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            loaded = json.loads(str(row["profile_json"]))
            if isinstance(loaded, dict):
                out.append(_reconcile_profile(loaded))  # // CHANGED
        except json.JSONDecodeError:
            continue
    return out


# ---------------------------------------------------------------------------
# 3-Level Zero-Config Self-Discovery & 0-Token Rule Scorer
# ---------------------------------------------------------------------------


def _score_model_descriptor(item: Mapping[str, Any] | str) -> dict[str, Any]:
    """Compute 0-token heuristic capability scores for a host-declared model/subagent."""
    if isinstance(item, str):
        name = item.strip()
        caps: dict[str, Any] = {}
    else:
        name = str(item.get("model") or item.get("name") or item.get("id") or "").strip()
        caps = dict(item.get("capabilities") or {}) if isinstance(item.get("capabilities"), Mapping) else {}
        if "effort" in item and "effort" not in caps:
            caps["effort"] = item["effort"]
        if "tier_hint" in item and "tier_hint" not in caps:
            caps["tier_hint"] = item["tier_hint"]
    low = name.lower()
    fam = model_family(name)

    strength = 50
    speed = 50
    search = 0
    if any(k in low for k in ("opus", "o3", "o1", "pro", "ultra", "gpt-5", "gpt-6", "r1", "reasoner", "heavy")):
        strength += 35
        speed -= 15
    elif any(k in low for k in ("sonnet", "codex", "medium", "plus", "chat", "hydrogen", "helium")):
        strength += 18
        speed += 5
    elif any(k in low for k in ("haiku", "mini", "nano", "flash", "lite", "small", "tiny", "fast")):
        strength -= 10
        speed += 35
    if any(k in low for k in ("grok", "search", "web", "perplexity", "sonar")) or caps.get("web_search"):
        search = 40
    if isinstance(caps.get("strength"), (int, float)):
        strength = int(caps["strength"])
    if isinstance(caps.get("speed"), (int, float)):
        speed = int(caps["speed"])

    return {
        "name": name,
        "family": fam,
        "strength": strength,
        "speed": speed,
        "search": search,
        "effort": str(caps.get("effort") or "").strip().lower(),
        "tier_hint": str(caps.get("tier_hint") or "").strip().upper(),
    }


def score_models_to_tiers(
    models: Sequence[Mapping[str, Any] | str],
    *,
    can_select_model: bool = True,
) -> dict[str, Any]:
    """Deterministically map host-declared models to the 8 logical RigLock tiers (0 tokens)."""
    scored = [_score_model_descriptor(m) for m in models]
    scored = [s for s in scored if s["name"]]
    if not scored:
        scored = [_score_model_descriptor("default")]

    distinct_names = sorted({s["name"] for s in scored})
    collapsed = (not can_select_model) or len(distinct_names) == 1

    if collapsed:
        chosen = scored[0]
        mapping = {
            tier: {
                "model": chosen["name"],
                "family": chosen["family"],
                "effort": chosen["effort"] or TIER_EFFORT[tier],
                "role": TIER_ROLES[tier],
            }
            for tier in TIERS
        }
        return {
            "tier_mode": "collapsed",
            "audit_orthogonality": "same_family",
            "tiers": mapping,
        }

    by_strength = sorted(scored, key=lambda s: (-s["strength"], -s["speed"], s["name"]))
    by_speed = sorted(scored, key=lambda s: (-s["speed"], -s["strength"], s["name"]))
    by_search = sorted(scored, key=lambda s: (-s["search"], -s["strength"], s["name"]))

    builder = by_strength[min(1, len(by_strength) - 1)]
    orthogonal_candidates = [
        s for s in by_strength if s["family"] != builder["family"] and s["family"] != "unknown"
    ]
    auditor = orthogonal_candidates[0] if orthogonal_candidates else by_strength[0]
    verifier = (
        orthogonal_candidates[min(1, len(orthogonal_candidates) - 1)]
        if orthogonal_candidates
        else by_strength[0]
    )

    defaults: dict[str, dict[str, Any]] = {
        "TIER_ORCHESTRATE": by_strength[0],
        "TIER_RECON": by_speed[0],
        "TIER_BUILD_LIGHT": by_speed[0],
        "TIER_BUILD": builder,
        "TIER_CORE": by_strength[0],
        "TIER_VERIFY": verifier,
        "TIER_AUDIT": auditor,
        "TIER_RESEARCH_EXTERNAL": by_search[0],
    }

    for entry in scored:
        hint = entry["tier_hint"]
        if hint in _TIER_CANONICAL:
            defaults[_TIER_CANONICAL[hint]] = entry

    b_fam = defaults["TIER_BUILD"]["family"]
    a_fam = defaults["TIER_AUDIT"]["family"]
    orthogonality = (
        "orthogonal"
        if b_fam != "unknown" and a_fam != "unknown" and b_fam != a_fam
        else "same_family"
    )

    mapping = {
        tier: {
            "model": defaults[tier]["name"],
            "family": defaults[tier]["family"],
            "effort": defaults[tier]["effort"] or TIER_EFFORT[tier],
            "role": TIER_ROLES[tier],
        }
        for tier in TIERS
    }
    return {
        "tier_mode": "multi_tier",
        "audit_orthogonality": orthogonality,
        "tiers": mapping,
    }


def _match_known_host(client_name: str) -> str | None:
    low = str(client_name or "").strip().lower()
    if not low:
        return None
    for needle, host in _KNOWN_HOST_ALIASES:
        if needle in low:
            return host
    return None


def discover_host_level1(
    client_info_name: str = "",
    *,
    env: Mapping[str, str] | None = None,
    store: StateStore | None = None,
) -> dict[str, Any]:
    """Level 1 zero-config self-discovery using MCP clientInfo.name and presence-only env booleans.

    NEVER claims ``multi_tier`` or ``orthogonal`` without an actual persisted model map.
    NEVER reads secret values, credential files, ~/.claude, ~/.codex, or browser cookies.
    """
    matched_host = _match_known_host(client_info_name)
    key_presence = detect_api_keys(env=env)
    present_keys = sorted(k for k, v in key_presence.items() if v)
    persisted = load_host_profile(store, matched_host) if (store is not None and matched_host) else None
    if persisted is None and store is not None and client_info_name.strip():
        persisted = load_host_profile(store, client_info_name.strip().lower())

    if persisted is not None:
        return {
            "level": 2,
            "host_name": persisted["host_name"],
            "matched": True,
            "mode": persisted.get("mode", "mode_b"),
            "tier_mode": persisted.get("tier_mode", "collapsed"),
            "audit_orthogonality": persisted.get("audit_orthogonality", "same_family"),
            "api_key_presence": key_presence,
            "present_key_names": present_keys,
            "has_model_map": True,
            "needs_registration": False,
            "profile": persisted,
        }

    if matched_host is not None:
        mode = "mode_a" if matched_host == "orca" else "mode_b"
        return {
            "level": 1,
            "host_name": matched_host,
            "matched": True,
            "mode": mode,
            "tier_mode": "collapsed",
            "audit_orthogonality": "same_family",
            "api_key_presence": key_presence,
            "present_key_names": present_keys,
            "has_model_map": False,
            "needs_registration": True,
            "registration_hint": "Call riglock_register_host with selectable model/subagent names to enable multi-tier orthogonal routing.",
            "profile": None,
        }

    return {
        "level": 3,
        "host_name": str(client_info_name or "unknown").strip().lower() or "unknown",
        "matched": False,
        "mode": "mode_b",
        "tier_mode": "collapsed",
        "audit_orthogonality": "same_family",
        "api_key_presence": key_presence,
        "present_key_names": present_keys,
        "has_model_map": False,
        "needs_registration": True,
        "registration_hint": "Call riglock_register_host with available model/subagent names to enable 8-tier routing.",
        "profile": None,
    }


def register_host(
    store: StateStore,
    host_name: str,
    models: Sequence[Mapping[str, Any] | str] = (),
    *,
    capabilities: Mapping[str, Any] | None = None,
    mode: str = "mode_b",
) -> dict[str, Any]:
    """Level 2 host self-registration: score models -> 8 tiers and persist to StateStore."""
    clean_name = str(host_name or "").strip().lower()
    if not clean_name:
        raise BridgeError("INVALID_HOST_NAME", "host_name is required.")
    caps = dict(capabilities or {})
    can_select = bool(caps.get("can_select_model", True))
    can_resume = bool(caps.get("can_resume", False))
    native_worktree = bool(caps.get("native_worktree", False))
    scored = score_models_to_tiers(models, can_select_model=can_select)
    profile: dict[str, Any] = {
        "schema": HOST_PROFILE_SCHEMA,
        "host_name": clean_name,
        "mode": "mode_a" if str(mode).lower() == "mode_a" else "mode_b",
        "capabilities": {
            "can_select_model": can_select,
            "can_resume": can_resume,
            "native_worktree": native_worktree,
        },
        "models": [
            str(m if isinstance(m, str) else (m.get("model") or m.get("name") or m.get("id") or "")).strip()
            for m in models
        ],
        "tier_mode": scored["tier_mode"],
        "audit_orthogonality": scored["audit_orthogonality"],
        "tiers": scored["tiers"],
    }
    saved = save_host_profile(store, profile)
    return {"status": "ok", "profile": saved}


def set_host_tier(
    store: StateStore,
    host_name: str,
    tier: str,
    model: str,
    *,
    effort: str = "",
) -> dict[str, Any]:
    """Override a single logical tier mapping for a registered host profile."""
    clean_name = str(host_name or "").strip().lower()
    if not clean_name:
        raise BridgeError("INVALID_HOST_NAME", "host_name is required.")
    canonical_tier = normalize_tier(tier)
    clean_model = str(model or "").strip()
    if not clean_model:
        raise BridgeError("INVALID_MODEL", "model must be a non-empty string.")
    if effort and str(effort).strip().lower() not in VALID_EFFORTS:
        raise BridgeError("INVALID_EFFORT", f"Unsupported effort {effort!r}.")

    profile = load_host_profile(store, clean_name)
    if profile is None:
        base = score_models_to_tiers([clean_model], can_select_model=True)
        profile = {
            "schema": HOST_PROFILE_SCHEMA,
            "host_name": clean_name,
            "mode": "mode_b",
            "capabilities": {"can_select_model": True, "can_resume": False, "native_worktree": False},
            "models": [clean_model],
            "tier_mode": base["tier_mode"],
            "audit_orthogonality": base["audit_orthogonality"],
            "tiers": base["tiers"],
        }

    # Enforce graceful collapse when the host declared can_select_model=False.
    caps = profile.get("capabilities") or {}
    if caps.get("can_select_model") is False:
        raise BridgeError(
            "MODEL_SELECTION_DISABLED",
            f"Host {clean_name!r} declared can_select_model=false; cannot override {canonical_tier} to {clean_model!r}.",
            tier_mode="collapsed",
            audit_orthogonality="same_family",
        )

    tiers_map = dict(profile.get("tiers") or {})
    tiers_map[canonical_tier] = {
        "model": clean_model,
        "family": model_family(clean_model),
        "effort": str(effort or TIER_EFFORT[canonical_tier]).strip().lower(),
        "role": TIER_ROLES[canonical_tier],
    }
    profile["tiers"] = tiers_map

    unique_models = {
        str(entry.get("model") or "")
        for entry in tiers_map.values()
        if isinstance(entry, Mapping) and entry.get("model")
    }
    profile["tier_mode"] = "multi_tier" if len(unique_models) > 1 else "collapsed"
    b_fam = str((tiers_map.get("TIER_BUILD") or {}).get("family") or "unknown")
    a_fam = str((tiers_map.get("TIER_AUDIT") or {}).get("family") or "unknown")
    profile["audit_orthogonality"] = (
        "orthogonal" if b_fam != "unknown" and a_fam != "unknown" and b_fam != a_fam else "same_family"
    )
    saved = save_host_profile(store, profile)
    return {
        "status": "ok",
        "host_name": clean_name,
        "tier": canonical_tier,
        "entry": saved["tiers"][canonical_tier],
        "tier_mode": saved["tier_mode"],
        "audit_orthogonality": saved["audit_orthogonality"],
    }


# ---------------------------------------------------------------------------
# Mode B: Host-Native Dispatch Packet + isolated git worktree fallback
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str, check: bool = False, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=scrubbed_env(),
    )
    if check and proc.returncode != 0:
        raise BridgeError("GIT_FAILED", f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc


def _initializing(target: Path) -> bool:
    admin = _git(target, "rev-parse", "--absolute-git-dir", check=True).stdout.strip()
    lock = Path(admin) / "locked"
    return lock.is_file() and lock.read_bytes().strip() == b"initializing"


def _add_dispatch_worktree(repo: Path, target: Path, branch: str) -> None:
    # // CHANGED Never remove a pre-existing path, branch or worker's edits.
    ref = f"refs/heads/{branch}"
    exists = _git(repo, "show-ref", "--verify", ref).returncode == 0
    base = _git(repo, "rev-parse", "--verify", ref if exists else "HEAD", check=True).stdout.strip()
    new_path = not target.exists()
    args = (str(target), branch) if exists else ("-b", branch, str(target), base)
    try:
        _git(repo, "worktree", "add", *args, check=True)
    except subprocess.TimeoutExpired as exc:
        if (new_path and (target / ".git").is_file()
                and _git(target, "symbolic-ref", "HEAD").stdout.strip() == ref
                and _git(target, "rev-parse", "HEAD").stdout.strip() == base):
            if _initializing(target):
                _git(repo, "worktree", "remove", "--force", "--force", str(target), check=True)
            else:
                _git(repo, "worktree", "remove", str(target))
        if not exists and not target.exists():
            _git(repo, "update-ref", "-d", ref, base)
        raise BridgeError("WORKTREE_TIMEOUT", "Dispatch worktree creation timed out.") from exc


def _resolve_or_create_worktree(
    repo: Path,
    task_id: str,
    *,
    worktree_dir: Path | None = None,
    create_worktree: bool = True,
) -> Path:
    """Resolve an isolated linked git worktree or create one as Mode B fallback.

    Rejects reusing the source repository checkout itself.
    """
    # // CHANGED Serialize checks, creation and timeout cleanup across linked checkouts.
    common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir", check=True)
    git_dir = Path(common.stdout.strip()).resolve()
    with file_lock(git_dir / "riglock-dispatch.lock"):
        return _resolve_locked_worktree(repo.resolve(), task_id, worktree_dir, create_worktree, git_dir)


def _resolve_locked_worktree(
    repo_resolved: Path, task_id: str, worktree_dir: Path | None, create_worktree: bool, git_dir: Path,
) -> Path:
    safe_id = task_id  # // CHANGED Already validated, preserve trailing hyphens.
    target = (
        worktree_dir.expanduser().resolve()
        if worktree_dir is not None
        else (repo_resolved.parent / f".riglock-wt-{safe_id}").resolve()
    )
    if target == repo_resolved:
        raise BridgeError(
            "UNISOLATED_WORKTREE",
            f"Mode B dispatch requires an isolated worktree distinct from source repository {repo_resolved.as_posix()}.",
        )
    if target.exists() and (target / ".git").exists():
        # Confirm target is a linked worktree (its .git entry is a file, not a main checkout dir).
        # // CHANGED Compare Git identities before any packet or spec write.
        linked = _git(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if (not (target / ".git").is_file() or linked.returncode
                or git_dir != Path(linked.stdout.strip()).resolve()):
            raise BridgeError(
                "UNISOLATED_WORKTREE",
                f"Existing directory {target.as_posix()} is not a linked worktree of this repository.",
            )
        if _initializing(target):  # // CHANGED A registered checkout may be incomplete.
            raise BridgeError("WORKTREE_INITIALIZING", "Dispatch worktree is still initializing.")
        return target
    if not create_worktree:
        raise BridgeError(
            "WORKTREE_REQUIRED",
            f"Isolated worktree {target.as_posix()} does not exist and create_worktree=False.",
        )
    _add_dispatch_worktree(repo_resolved, target, f"riglock/{safe_id}")
    return target


def build_dispatch_packet(
    repo: str | Path,
    *,
    task_id: str,
    tier: str = "BUILD",
    goal: str,
    allowed_paths: Sequence[str] = (),
    verify_commands: Sequence[str] = (),
    risk: str = "standard",
    host_name: str = "",
    store: StateStore | None = None,
    worktree_dir: str | Path | None = None,
    create_worktree: bool = True,
    output_dir: str | Path | None = None,
    notes: Sequence[str] = (),
    owner: str = "",
    issue_or_pr: str = "",
    check_claims: bool = True,  # // CHANGED
) -> dict[str, Any]:
    """Build a deterministic Mode B Host-Native Dispatch Packet with worktree isolation."""
    repo_path = Path(repo).expanduser().resolve()
    canonical_tier = normalize_tier(tier)
    short_tier = logical_tier_name(canonical_tier)
    from riglock.dispatch import DispatchError, validate_task_id

    try:  # // CHANGED Validate before deriving any paths.
        clean_task_id = validate_task_id(task_id)
    except DispatchError as exc:
        raise BridgeError(exc.code, str(exc)) from exc

    norm_paths = sorted(str(p).replace("\\", "/") for p in allowed_paths)
    if check_claims and norm_paths:
        from riglock.tasks import claims as claims_mod

        claim_check = claims_mod.check_claim_conflicts(
            repo_path,
            norm_paths,
            owner=owner,
            issue_or_pr=issue_or_pr,
            check_semantic=True,
        )
        if claim_check.get("status") == "conflict":
            raise BridgeError(
                "SCOPE_CLAIM_CONFLICT",
                "Cannot build dispatch packet: allowed_paths conflict with active scope claim.",
                conflicts=claim_check.get("conflicts", []),
            )

    profile = load_host_profile(store, host_name) if (store is not None and host_name) else None
    if profile is not None:
        tiers_map = profile.get("tiers") or {}
        entry = tiers_map.get(canonical_tier) or {}
        mapped_model = str(entry.get("model") or "default")
        effort = str(entry.get("effort") or TIER_EFFORT[canonical_tier])
        tier_mode = str(profile.get("tier_mode") or "collapsed")
        selected = model_family(mapped_model)  # // CHANGED Compare the dispatched tier.
        auditor = model_family((tiers_map.get("TIER_AUDIT") or {}).get("model", ""))
        distinct = selected != auditor and "unknown" not in (selected, auditor)
        audit_orthogonality = "orthogonal" if distinct else "same_family"
    else:
        mapped_model = "default"
        effort = TIER_EFFORT[canonical_tier]
        tier_mode = "collapsed"
        audit_orthogonality = "same_family"

    wt_path = _resolve_or_create_worktree(
        repo_path,
        clean_task_id,
        worktree_dir=Path(worktree_dir) if worktree_dir is not None else None,
        create_worktree=create_worktree,
    )

    head_sha = _git(wt_path, "rev-parse", "HEAD").stdout.strip() or "0" * 40

    capsule = build_handoff_capsule(
        task_id=clean_task_id,
        repo_root=wt_path.as_posix(),
        head_sha=head_sha,
        goal=goal,
        allowed_paths=norm_paths,
        verify_commands=verify_commands,
        risk=risk,
        builder_family=mapped_model,
        required_auditor_orthogonality=(str(risk).lower() == "high" and audit_orthogonality == "orthogonal"),
        notes=notes,
        tier_mode=tier_mode,
        audit_orthogonality=audit_orthogonality,
    )

    pkt_dir = (
        Path(output_dir).expanduser().resolve()
        if output_dir is not None
        else (repo_path / ".riglock" / "dispatch" / clean_task_id)
    )
    pkt_dir.mkdir(parents=True, exist_ok=True)
    spec_path = pkt_dir / "spec.md"
    capsule_path = pkt_dir / "handoff_capsule.json"

    scope_lines = "\n".join(f"- `{p}`" for p in norm_paths) if norm_paths else "- (unrestricted — declare before commit)"
    cmd_lines = "\n".join(f"- `{c}`" for c in verify_commands) if verify_commands else "- `riglock check`"
    spec_content = (
        f"# Task Spec: {clean_task_id}\n\n"
        f"- **Tier**: `{canonical_tier}` (`{short_tier}`)\n"
        f"- **Mapped Model / Effort**: `{mapped_model}` / `{effort}`\n"
        f"- **Tier Mode**: `{tier_mode}`\n"
        f"- **Audit Orthogonality**: `{audit_orthogonality}`\n"
        f"- **Risk**: `{str(risk).lower()}`\n"
        f"- **Base HEAD**: `{head_sha}`\n"
        f"- **Worktree**: `{wt_path.as_posix()}`\n\n"
        f"## Goal\n{str(goal).strip()}\n\n"
        f"## Locked Scope\n{scope_lines}\n\n"
        f"## Verification Commands\n{cmd_lines}\n\n"
        f"## Completion\n"
        f"Execute inside the isolated worktree above, stay strictly inside Locked Scope, "
        f"and run `riglock check` for deterministic verification.\n"
    )
    spec_path.write_text(spec_content, encoding="utf-8", newline="\n")
    write_handoff_capsule(capsule_path, capsule)

    return {
        "schema": BRIDGE_SCHEMA,
        "task_id": clean_task_id,
        "worktree": wt_path.as_posix(),
        "tier": canonical_tier,
        "logical_tier": short_tier,
        "mapped_model": mapped_model,
        "effort": effort,
        "spec_file": spec_path.as_posix(),
        "handoff_capsule_path": capsule_path.as_posix(),
        "handoff_capsule": capsule,
        "tier_mode": tier_mode,
        "audit_orthogonality": audit_orthogonality,
        "allowed_paths": norm_paths,
        "risk": str(risk).lower(),
    }


# ---------------------------------------------------------------------------
# Portable Bot SOUL / Skill Mount Bundle
# ---------------------------------------------------------------------------


def build_bot_mount_bundle(
    *,
    host_name: str = "generic",
    repo_root: str = ".",
) -> dict[str, Any]:
    """Generate a portable SOUL.md + SKILL.md + MCP config snippet for any Bot host."""
    clean_host = str(host_name or "generic").strip().lower()
    posix_repo = str(repo_root or ".").replace("\\", "/")
    soul_md = (
        f"# RigLock Chief of Staff Overlay ({clean_host})\n\n"
        "You are operating with RigLock mounted as your deterministic control plane.\n"
        "- Register your available model/subagent names once via `riglock_register_host`.\n"
        "- Before editing code, acquire a scope claim via `riglock_claim_scope`.\n"
        "- Dispatch bounded tasks via `riglock bridge packet` (`worktree`, `spec_file`, `handoff_capsule`).\n"
        "- Verify every change through `verify_change` / `riglock check` before landing via `riglock_land_check`.\n"
        "- Never bypass scope locks, tests, or signed policy tickets.\n"
    )
    skill_md = (
        "---\n"
        "name: riglock-control-plane\n"
        "description: Deterministic worktree isolation, 8-tier routing, scope claims, and gate verification via RigLock MCP.\n"
        "---\n\n"
        "# RigLock Control Plane Skill\n\n"
        "1. On first connect, call `riglock_register_host` with your host name and available models.\n"
        "2. Before writing files, call `riglock_claim_scope` with `(owner, issue_or_pr, paths, ttl_sec)`.\n"
        "3. Generate a Mode B dispatch packet via `riglock bridge packet` and execute inside the assigned isolated `git worktree`.\n"
        "4. Call `verify_change` and resolve any reported minimal counterexample.\n"
        "5. Before merging to `main`, call `riglock_land_check` to verify conflict-free speculative merge.\n"
    )
    mcp_config = {
        "mcpServers": {
            "riglock": {
                "command": "riglock",
                "args": ["mcp", "--repo", posix_repo],
            }
        }
    }
    return {
        "schema": MOUNT_BUNDLE_SCHEMA,
        "host_name": clean_host,
        "files": {
            "SOUL.riglock.md": soul_md,
            "skills/riglock-control-plane/SKILL.md": skill_md,
            "mcp.riglock.json": json.dumps(mcp_config, indent=2, sort_keys=True) + "\n",
        },
    }


def export_bot_mount_bundle(
    target_dir: str | Path,
    *,
    host_name: str = "generic",
    repo_root: str = ".",
) -> dict[str, Any]:
    """Write the portable Bot SOUL/Skill/MCP mount bundle to *target_dir* with LF newlines."""
    dest = Path(target_dir).expanduser().resolve()
    bundle = build_bot_mount_bundle(host_name=host_name, repo_root=repo_root)
    written: list[str] = []
    for rel, content in sorted(bundle["files"].items()):
        path = dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        written.append(path.as_posix())
    return {
        "schema": MOUNT_BUNDLE_SCHEMA,
        "host_name": bundle["host_name"],
        "target_dir": dest.as_posix(),
        "written": written,
    }
