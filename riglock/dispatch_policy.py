"""Multi-vendor orthogonal dispatch policy, 429 cooldown circuit breaker,
KV-cache prefix alignment, and vendor-neutral handoff capsule.

Strict compliance:
- Never rotates accounts or touches subscription credentials.
- Enforces Builder family != Auditor family for high-risk audits (fail-closed
  unless overridden by a valid signed policy ticket).
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from riglock import dispatch

HANDOFF_SCHEMA = "riglock-handoff-capsule-v1"
DYNAMIC_DELTA_MARKER = "\n\n--- DYNAMIC_TASK_DELTA ---\n\n"

_FAMILY_ALIASES: tuple[tuple[str, str], ...] = (
    ("anthropic", "anthropic"),
    ("claude", "anthropic"),
    ("openai", "openai"),
    ("gpt", "openai"),
    ("o1-", "openai"),
    ("o3-", "openai"),
    ("o4-", "openai"),
    ("codex", "openai"),
    ("google", "google"),
    ("gemini", "google"),
    ("deepseek", "deepseek"),
    ("xai", "xai"),
    ("grok", "xai"),
    ("qwen", "qwen"),
    ("meta", "meta"),
    ("llama", "meta"),
    ("mistral", "mistral"),
    ("ollama", "local"),
    ("local", "local"),
)


def model_family(provider_or_model: str) -> str:
    """Resolve a provider or model string to a canonical vendor family token."""
    raw = str(provider_or_model or "").strip().lower()
    if not raw:
        return "unknown"
    for needle, family in _FAMILY_ALIASES:
        if needle in raw:
            return family
    return raw.split("/", 1)[0].split(":", 1)[0].split("-", 1)[0]


def _verify_orthogonality_override(
    override_ticket: Mapping[str, Any] | None,
    *,
    builder_family: str,
    auditor_family: str,
    key_file: Path | str | None,
    repo_root: Path | str | None,
) -> tuple[bool, str]:
    if not isinstance(override_ticket, Mapping):
        return False, "No signed orthogonality override ticket provided."
    sig = override_ticket.get("hmac_sha256")
    if not isinstance(sig, str) or not sig.strip():
        return False, "Override ticket missing hmac_sha256 signature."
    if not str(override_ticket.get("reason") or "").strip():
        return False, "Override ticket requires a non-empty reason."
    if not str(override_ticket.get("nonce") or "").strip():
        return False, "Override ticket requires a non-empty nonce."
    expires_at = override_ticket.get("expires_at")
    if isinstance(expires_at, (int, float)) and expires_at < time.time():
        return False, "Override ticket has expired."
    expected_b = str(override_ticket.get("builder_family") or "").strip().lower()
    expected_a = str(override_ticket.get("auditor_family") or "").strip().lower()
    if expected_b and expected_b != builder_family:
        return False, "Override ticket builder_family mismatch."
    if expected_a and expected_a != auditor_family:
        return False, "Override ticket auditor_family mismatch."

    resolved_repo = Path(repo_root).expanduser().resolve() if repo_root is not None else None
    key_path = dispatch.resolve_hmac_key_file(key_file)
    unsigned = {k: v for k, v in override_ticket.items() if k != "hmac_sha256"}
    try:
        valid = dispatch.verify_record(
            unsigned, sig, key_file=key_path, repo_root=resolved_repo, kind="orthogonality_override"
        )
    except dispatch.DispatchError as exc:
        return False, f"Override ticket HMAC error: {exc}"
    if not valid:
        return False, "Override ticket HMAC signature invalid."
    return True, "signed_override"


def check_audit_orthogonality(
    builder: str,
    auditor: str,
    *,
    risk: str = "high",
    override_ticket: Mapping[str, Any] | None = None,
    key_file: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Enforce Builder family != Auditor family for high-risk audits (fail-closed)."""
    b_fam = model_family(builder)
    a_fam = model_family(auditor)
    norm_risk = str(risk or "high").strip().lower()

    if b_fam != "unknown" and a_fam != "unknown" and b_fam != a_fam:
        return {
            "allowed": True,
            "audit_orthogonality": "orthogonal",
            "builder_family": b_fam,
            "auditor_family": a_fam,
            "risk": norm_risk,
            "reason": "distinct_vendor_families",
        }

    if norm_risk != "high":
        return {
            "allowed": True,
            "audit_orthogonality": "same_family",
            "builder_family": b_fam,
            "auditor_family": a_fam,
            "risk": norm_risk,
            "reason": "same_family_allowed_non_high_risk",
        }

    ok, ov_reason = _verify_orthogonality_override(
        override_ticket,
        builder_family=b_fam,
        auditor_family=a_fam,
        key_file=key_file,
        repo_root=repo_root,
    )
    return {
        "allowed": ok,
        "audit_orthogonality": "same_family",
        "builder_family": b_fam,
        "auditor_family": a_fam,
        "risk": norm_risk,
        "reason": ov_reason if ok else f"high_risk_same_family_blocked ({ov_reason})",
    }


@dataclass
class _BreakerState:
    consecutive_429: int = 0
    open_until: float = 0.0


@dataclass
class CooldownCircuitBreaker:
    """Per-provider 429/rate-limit cooldown circuit breaker (zero credential rotation)."""

    base_cooldown_seconds: float = 30.0
    max_cooldown_seconds: float = 600.0
    _states: dict[str, _BreakerState] = field(default_factory=dict)

    def _key(self, provider: str) -> str:
        return str(provider or "").strip().lower()

    def record_rate_limit(
        self,
        provider: str,
        *,
        now: float | None = None,
        retry_after: float | None = None,
    ) -> float:
        ts = time.time() if now is None else float(now)
        key = self._key(provider)
        st = self._states.setdefault(key, _BreakerState())
        st.consecutive_429 += 1
        backoff = min(self.max_cooldown_seconds, self.base_cooldown_seconds * (2 ** (st.consecutive_429 - 1)))
        cooldown = max(backoff, float(retry_after)) if retry_after is not None else backoff
        st.open_until = ts + cooldown
        return st.open_until

    def record_success(self, provider: str) -> None:
        key = self._key(provider)
        self._states.pop(key, None)

    def remaining_seconds(self, provider: str, *, now: float | None = None) -> float:
        ts = time.time() if now is None else float(now)
        st = self._states.get(self._key(provider))
        if st is None or st.open_until <= ts:
            return 0.0
        return round(st.open_until - ts, 3)

    def is_open(self, provider: str, *, now: float | None = None) -> bool:
        return self.remaining_seconds(provider, now=now) > 0.0

    def to_dict(self) -> dict[str, dict[str, float | int]]:
        return {
            k: {"consecutive_429": v.consecutive_429, "open_until": v.open_until}
            for k, v in sorted(self._states.items())
        }


def select_provider_adaptive(
    candidates: Sequence[str],
    *,
    ledger_stats: Mapping[str, Mapping[str, Any]] | None = None,
    breaker: CooldownCircuitBreaker | None = None,
    exclude_families: Sequence[str] | set[str] | frozenset[str] = (),
    now: float | None = None,
) -> dict[str, Any]:
    """Deterministically select best available provider using verified ledger stats.

    Skips providers whose 429 cooldown circuit breaker is open or whose vendor
    family is listed in *exclude_families*.
    """
    excluded = {model_family(f) for f in exclude_families}
    stats = ledger_stats or {}
    eligible: list[tuple[float, str, str]] = []
    skipped: list[dict[str, str]] = []

    for raw in candidates:
        provider = str(raw or "").strip().lower()
        if not provider:
            continue
        fam = model_family(provider)
        if fam in excluded:
            skipped.append({"provider": provider, "reason": f"excluded_family:{fam}"})
            continue
        if breaker is not None and breaker.is_open(provider, now=now):
            rem = breaker.remaining_seconds(provider, now=now)
            skipped.append({"provider": provider, "reason": f"cooldown_open:{rem}s"})
            continue
        row = stats.get(provider) or {}
        first_pass = float(row.get("first_pass_rate", 0.5))
        avg_tokens = float(row.get("avg_tokens", 10000.0))
        token_penalty = min(0.5, avg_tokens / 100000.0)
        score = round(first_pass - token_penalty, 6)
        eligible.append((score, provider, fam))

    if not eligible:
        return {
            "selected": None,
            "family": None,
            "score": None,
            "reason": "no_eligible_provider",
            "skipped": skipped,
        }

    eligible.sort(key=lambda item: (-item[0], item[1]))
    best_score, best_provider, best_fam = eligible[0]
    return {
        "selected": best_provider,
        "family": best_fam,
        "score": best_score,
        "reason": "ledger_adaptive_best",
        "skipped": skipped,
    }


def align_kv_cache_prefix(
    static_sections: Mapping[str, str],
    dynamic_delta: str,
) -> dict[str, Any]:
    """Build a byte-stable KV-cache aligned prompt: sorted static prefix before dynamic delta."""
    lines: list[str] = []
    for key in sorted(static_sections.keys()):
        val = str(static_sections[key]).replace("\r\n", "\n").strip()
        lines.append(f"## {key}\n{val}")
    prefix = "\n\n".join(lines)
    delta = str(dynamic_delta or "").replace("\r\n", "\n")
    prompt = f"{prefix}{DYNAMIC_DELTA_MARKER}{delta}"
    prefix_bytes = prefix.encode("utf-8")
    return {
        "prefix": prefix,
        "prefix_bytes": len(prefix_bytes),
        "prefix_sha256": hashlib.sha256(prefix_bytes).hexdigest(),
        "dynamic_delta": delta,
        "prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
    }


def compute_handoff_sha256(capsule: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 over handoff capsule excluding ``handoff_sha256``."""
    body = {k: v for k, v in capsule.items() if k != "handoff_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_handoff_capsule(
    *,
    task_id: str,
    repo_root: str,
    head_sha: str,
    goal: str,
    allowed_paths: Sequence[str] = (),
    verify_commands: Sequence[str] = (),
    risk: str = "standard",
    builder_family: str = "",
    required_auditor_orthogonality: bool = False,
    last_failure_fingerprint: str = "",
    prefix_sha256: str = "",
    notes: Sequence[str] = (),
    tier_mode: str = "",
    audit_orthogonality: str = "",
) -> dict[str, Any]:
    """Emit a compact, schema-versioned, vendor-neutral cold-start handoff capsule."""
    capsule: dict[str, Any] = {
        "schema": HANDOFF_SCHEMA,
        "task_id": str(task_id),
        "repo_root": str(repo_root).replace("\\", "/"),
        "head_sha": str(head_sha).strip(),
        "goal": str(goal).strip(),
        "risk": str(risk or "standard").strip().lower(),
        "allowed_paths": sorted(str(p).replace("\\", "/") for p in allowed_paths),
        "verify_commands": [str(c) for c in verify_commands],
        "builder_family": model_family(builder_family) if builder_family else "unknown",
        "required_auditor_orthogonality": bool(required_auditor_orthogonality),
        "last_failure_fingerprint": str(last_failure_fingerprint),
        "prefix_sha256": str(prefix_sha256),
        "notes": [str(n) for n in notes],
    }
    if tier_mode:
        capsule["tier_mode"] = str(tier_mode)
    if audit_orthogonality:
        capsule["audit_orthogonality"] = str(audit_orthogonality)
    capsule["handoff_sha256"] = compute_handoff_sha256(capsule)
    return capsule


def verify_handoff_capsule(capsule: Any) -> tuple[bool, list[str]]:
    """Verify schema, required fields, and SHA-256 integrity of a handoff capsule."""
    errors: list[str] = []
    if not isinstance(capsule, Mapping):
        return False, ["Handoff capsule must be a JSON object."]
    if capsule.get("schema") != HANDOFF_SCHEMA:
        errors.append(f"Expected schema {HANDOFF_SCHEMA!r}, got {capsule.get('schema')!r}.")
    for field_name in ("task_id", "head_sha", "goal"):
        if not str(capsule.get(field_name) or "").strip():
            errors.append(f"Handoff capsule missing required field {field_name!r}.")
    recorded = str(capsule.get("handoff_sha256") or "")
    expected = compute_handoff_sha256(capsule)
    if not recorded or recorded != expected:
        errors.append("Handoff capsule SHA-256 mismatch (capsule may be tampered).")
    return (len(errors) == 0), errors


def write_handoff_capsule(path: str | Path, capsule: Mapping[str, Any]) -> Path:
    """Write a handoff capsule deterministically as UTF-8 LF JSON."""
    dest = Path(path).expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(dict(capsule), indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return dest
