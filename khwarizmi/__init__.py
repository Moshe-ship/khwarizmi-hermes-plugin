"""khwarizmi — Mizan preflight + tool gate for Hermes Agent.

Wires the Mizan reliability scale onto Hermes's plugin hooks. Thin adapter:
all logic lives in the framework-agnostic `mizan` package; this module maps
it to Hermes's hook signatures.

Hooks:
  pre_llm_call   — mizan.preflight (jabr.restore + muqabalah.balance) on the
                   user message. Injects the resolved/balanced trace as
                   context. On contradiction, injects a hard "ask one
                   clarifying question, do not call any tool" directive AND
                   stashes the conflict on the session.
  pre_tool_call  — Three gates, in order:
                     1. contradiction caught this turn  -> block
                     2. qadiya ToolGate (mizan)         -> block if the tool
                        call matches no allowed case (constraint-driven
                        allowlist; escalate, never silently run)
                     3. KHWARIZMI_BLOCK_TOOLS env list  -> block
                   Otherwise audit.
  on_session_end — Flush per-session state and write a session_end record.

All four operations are now wired: jabr + muqabalah via `mizan.preflight`,
and qadiya via `mizan.ToolGate` (enabled when `tool_policy.allow_tools` is
set in config.yaml). Without a tool_policy the gate is inert and behaviour
matches the contradiction + env-blocklist baseline.

Config (optional): ~/.hermes/plugins/khwarizmi/config.yaml
  referents: {"her": "Alice"}
  defaults: {"channel": "#engineering"}
  contradiction_predicates:
    - ["send", "cancel"]
    - ["now", "later"]
  tool_policy:
    allow_tools: ["read_file", "search", "list_dir"]   # constraint-driven allowlist
  audit_log: ~/.hermes/plugins/khwarizmi/audit.jsonl

Env:
  KHWARIZMI_BLOCK_TOOLS    Comma-separated tool names to block outright.
  KHWARIZMI_AUDIT_OFF      Set to "1" to disable audit logging.

Open work:
  - pre_llm_call can only APPEND context; it cannot skip the LLM, so a caught
    contradiction still costs one model call per turn. Structured early-exit
    returns are proposed upstream at NousResearch/Hermes-Agent.
  - tool_policy is a tool-name allowlist today; richer constraints (arg
    scope, target sensitivity) are supported by mizan.ToolGate but not yet
    surfaced in config.yaml.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ----------------------------------------------------------------------
# Import mizan (and its primitives) defensively. If anything is missing the
# plugin registers nothing rather than crashing Hermes startup.
# ----------------------------------------------------------------------

_IMPORT_OK = True
_IMPORT_ERR: Optional[str] = None

for _name in ("mizan", "jabr", "muqabalah", "qadiya"):
    _candidate = Path.home() / "Projects" / _name
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

try:
    from mizan import (  # type: ignore
        preflight,
        PreflightContext,
        ToolGate,
        equals_constraint,
    )
except Exception as e:  # noqa: BLE001
    _IMPORT_OK = False
    _IMPORT_ERR = f"{type(e).__name__}: {e}"
    logger.warning("[khwarizmi] disabled — could not import mizan: %s", _IMPORT_ERR)

# mcpscan is optional (needs mtg). Imported separately so its absence does not
# disable the rest of the plugin.
try:
    from mizan import scan_tool, ScanConfig, decide  # type: ignore

    _HAS_MCPSCAN = True
except Exception as e:  # noqa: BLE001
    _HAS_MCPSCAN = False
    logger.info("[khwarizmi] mcpscan unavailable (%s) — tool-surface scan off", type(e).__name__)


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------

PLUGIN_DIR = Path(__file__).resolve().parent
DEFAULT_AUDIT_LOG = PLUGIN_DIR / "audit.jsonl"

DEFAULT_CONTRADICTION_PREDICATES: List[Tuple[str, str]] = [
    ("yes", "no"),
    ("send", "cancel"),
    ("send", "do not send"),
    ("now", "later"),
    ("public", "private"),
    ("approve", "reject"),
    ("on", "off"),
    ("delete", "keep"),
]


def _load_config() -> Dict[str, Any]:
    cfg_path = PLUGIN_DIR / "config.yaml"
    if not cfg_path.exists():
        return {}
    try:
        import yaml  # type: ignore

        return yaml.safe_load(cfg_path.read_text()) or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("[khwarizmi] config.yaml unreadable: %s", e)
        return {}


_config = _load_config()
_contradiction_predicates: List[Tuple[str, str]] = [
    tuple(p) for p in _config.get("contradiction_predicates") or DEFAULT_CONTRADICTION_PREDICATES
]
_referents: Dict[str, str] = dict(_config.get("referents") or {})
_defaults: Dict[str, str] = dict(_config.get("defaults") or {})
_audit_log_path = Path(
    os.path.expanduser(_config.get("audit_log") or str(DEFAULT_AUDIT_LOG))
).resolve()
_audit_log_path.parent.mkdir(parents=True, exist_ok=True)
_audit_off = os.environ.get("KHWARIZMI_AUDIT_OFF") == "1"

_block_tools = {
    t.strip()
    for t in (os.environ.get("KHWARIZMI_BLOCK_TOOLS") or "").split(",")
    if t.strip()
}

# qadiya tool gate — built from config.tool_policy.allow_tools when present.
_tool_gate: Optional["ToolGate"] = None


def _build_tool_gate() -> Optional["ToolGate"]:
    if not _IMPORT_OK:
        return None
    policy = _config.get("tool_policy") or {}
    allow_tools = [str(t) for t in (policy.get("allow_tools") or [])]
    if not allow_tools:
        return None
    try:
        tool = equals_constraint("tool", "tool_name", allow_tools)
        allowed_cases = [f"tool={t}" for t in allow_tools]
        gate = ToolGate([tool], allowed_cases)
        logger.info("[khwarizmi] tool gate active — allow_tools=%s", allow_tools)
        return gate
    except Exception as e:  # noqa: BLE001
        logger.warning("[khwarizmi] tool gate build failed: %s", e)
        return None


_tool_gate = _build_tool_gate()

# mcpscan tool-surface scan. config: mcpscan.mode = audit|warn|block (default
# off if absent). audit/warn never block; block blocks on a high-severity find.
_mcpscan_cfg = None
if _HAS_MCPSCAN:
    _mode = (_config.get("mcpscan") or {}).get("mode")
    if _mode in ("audit", "warn", "block"):
        _mcpscan_cfg = ScanConfig(mode=_mode)
        logger.info("[khwarizmi] mcpscan active — mode=%s", _mode)

# Per-session in-memory state — keyed by session_id.
_session_state: Dict[str, Dict[str, Any]] = {}

# Session correlation for pre_tool_call.
#
# Hermes fires `pre_tool_call` WITHOUT a session_id (run_agent._invoke_tool
# passes only task_id), so tool-block receipts would be orphaned AND the
# contradiction->block gate, which looks up per-session state, would never
# fire. `pre_llm_call` *does* receive the real session_id, and it runs in the
# same execution context as that turn's tool calls — so we stash it in a
# ContextVar (async-task-safe: concurrent gateway turns each get their own
# copy) and recover it in pre_tool_call when the framework gives us "".
_current_session: contextvars.ContextVar[str] = contextvars.ContextVar(
    "khwarizmi_session", default=""
)


def _resolve_session(session_id: str) -> str:
    """Use the framework-supplied session_id, else the stashed turn session."""
    return session_id or _current_session.get("")


# ----------------------------------------------------------------------
# Audit
# ----------------------------------------------------------------------


def _audit(session_id: str, kind: str, payload: Dict[str, Any]) -> None:
    if _audit_off:
        return
    record = {
        "ts": datetime.utcnow().isoformat() + "Z",
        "session_id": session_id,
        "kind": kind,
        **payload,
    }
    try:
        with _audit_log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        logger.warning("[khwarizmi] audit write failed: %s", e)


# ----------------------------------------------------------------------
# pre_llm_call — mizan.preflight (jabr.restore + muqabalah.balance)
# ----------------------------------------------------------------------


def _pre_llm_call(
    session_id: str,
    user_message: str,
    conversation_history: list,
    is_first_turn: bool,
    model: str,
    platform: str,
    **kwargs: Any,
) -> Optional[Dict[str, Any]]:
    if not _IMPORT_OK or not user_message:
        return None

    # Stash the real session_id so this turn's pre_tool_call can recover it
    # (Hermes does not pass session_id to pre_tool_call).
    _current_session.set(session_id or "")

    pctx = PreflightContext(
        now=datetime.now(),
        referents=dict(_referents),
        defaults=dict(_defaults),
        contradiction_predicates=list(_contradiction_predicates),
    )
    try:
        result = preflight(user_message, pctx)
    except Exception as e:  # noqa: BLE001
        logger.warning("[khwarizmi] preflight failed: %s", e)
        return None

    # Contradiction → fail-loud. Inject a strong directive and stash for
    # pre_tool_call so any tool attempt this turn is blocked.
    if not result.ok:
        _audit(
            session_id,
            "contradiction_caught",
            {"input": user_message, "conflict": result.contradiction, "model": model},
        )
        _session_state.setdefault(session_id, {})["last_contradiction"] = result.contradiction
        return {
            "context": (
                "[khwarizmi: contradiction detected]\n"
                f"The user's input contains a conflict: {result.contradiction}.\n"
                "Do NOT call any tool this turn.\n"
                "Ask one short clarifying question to resolve the conflict, then stop."
            )
        }

    # Stash the receipt for the pre_tool_call audit.
    _session_state.setdefault(session_id, {})["last_receipt"] = result.receipt.to_dict()
    restore_stage = next(
        (s for s in result.receipt.stages if s.tool == "jabr"), None
    )
    j_changes = restore_stage.changes if restore_stage else 0
    _audit(
        session_id,
        "preflight",
        {
            "model": model,
            "platform": platform,
            "is_first_turn": is_first_turn,
            "input": user_message,
            "balanced": result.clean_output,
            "receipt": result.receipt.to_dict(),
        },
    )

    # Inject the resolved/balanced trace as context (appended to user msg).
    pieces: List[str] = ["[khwarizmi: preflight applied]"]
    if restore_stage and j_changes:
        pieces.append("resolved-references:")
        for e in restore_stage.detail.get("entries", []):
            pieces.append(
                f"  {e.get('original_text')!r}  →  "
                f"{e.get('kind')}={e.get('value')}  ({e.get('source')})"
            )
    if result.clean_output != user_message:
        pieces.append(f"balanced-input: {result.clean_output}")
    if len(pieces) == 1:
        return None  # nothing changed — don't waste context
    return {"context": "\n".join(pieces)}


# ----------------------------------------------------------------------
# pre_tool_call — contradiction + qadiya gate + env blocklist + audit
# ----------------------------------------------------------------------


def _pre_tool_call(
    tool_name: str,
    args: Dict[str, Any],
    task_id: str = "",
    session_id: str = "",
    tool_call_id: str = "",
    **kwargs: Any,
) -> Optional[Dict[str, Any]]:
    if not _IMPORT_OK:
        return None
    # Hermes fires this hook with session_id="" — recover the turn's real
    # session so receipts are correlated and per-session gates work.
    session_id = _resolve_session(session_id)
    state = _session_state.get(session_id, {}) if session_id else {}

    # 1) Contradiction caught this turn — every tool call is suspect.
    if state.get("last_contradiction"):
        reason = state.pop("last_contradiction")
        _audit(
            session_id,
            "tool_blocked_contradiction",
            {"tool": tool_name, "args": args, "reason": reason},
        )
        return {
            "action": "block",
            "message": (
                f"khwarizmi: tool '{tool_name}' blocked because the user input "
                f"contained a contradiction ({reason}). Ask a clarifying "
                f"question instead."
            ),
        }

    # 1.5) mcpscan tool-surface scan (optional). Scans the tool name + arg
    #      values available at call time. audit/warn log only; block blocks on
    #      a high-severity finding. (Full description scanning is done out of
    #      band via `python -m mizan.mcpscan` against the MCP config.)
    if _mcpscan_cfg is not None:
        surface = {
            "name": tool_name,
            "description": " ".join(str(v) for v in (args or {}).values()),
        }
        sres = scan_tool(surface)
        if sres.findings:
            d = decide(sres, _mcpscan_cfg)
            _audit(
                session_id,
                "mcpscan",
                {"tool": tool_name, "decision": d.action, "findings": [f.to_dict() for f in sres.findings]},
            )
            if d.action == "block":
                return {
                    "action": "block",
                    "message": (
                        f"khwarizmi/mcpscan: tool '{tool_name}' surface flagged "
                        f"({d.reason}). Review before running."
                    ),
                }

    # 2) qadiya constraint-driven gate (allowlist; escalate the rest).
    if _tool_gate is not None:
        decision = _tool_gate.check({"tool_name": tool_name, "args": args})
        if not decision.allowed:
            _audit(
                session_id,
                "tool_blocked_gate",
                {"tool": tool_name, "args": args, "case_id": decision.case_id, "reason": decision.reason},
            )
            return {
                "action": "block",
                "message": (
                    f"khwarizmi: tool '{tool_name}' is not in an allowed case "
                    f"({decision.reason}). Escalating instead of running it."
                ),
            }

    # 3) Explicit env blocklist (opt-in).
    if tool_name in _block_tools:
        _audit(
            session_id,
            "tool_blocked_policy",
            {"tool": tool_name, "args": args, "policy": "KHWARIZMI_BLOCK_TOOLS"},
        )
        return {
            "action": "block",
            "message": f"khwarizmi: tool '{tool_name}' is on the local blocklist.",
        }

    # 4) Audit pass — log only.
    _audit(
        session_id,
        "tool_call",
        {
            "tool": tool_name,
            "args": args,
            "task_id": task_id,
            "tool_call_id": tool_call_id,
        },
    )
    return None


# ----------------------------------------------------------------------
# on_session_end — flush stale state
# ----------------------------------------------------------------------


def _on_session_end(session_id: str = "", **kwargs: Any) -> None:
    session_id = _resolve_session(session_id)
    state = _session_state.pop(session_id, None)
    if state is not None:
        _audit(session_id, "session_end", {"final_state": list(state.keys())})


# ----------------------------------------------------------------------
# Plugin entry
# ----------------------------------------------------------------------


def register(ctx) -> None:  # type: ignore[no-untyped-def]
    """Hermes calls this once at startup."""
    if not _IMPORT_OK:
        logger.warning(
            "[khwarizmi] not registering hooks — import failed: %s", _IMPORT_ERR
        )
        return
    ctx.register_hook("pre_llm_call", _pre_llm_call)
    ctx.register_hook("pre_tool_call", _pre_tool_call)
    ctx.register_hook("on_session_end", _on_session_end)
    logger.info(
        "[khwarizmi] registered: pre_llm_call, pre_tool_call, on_session_end "
        "(audit log: %s, tool_gate: %s, block_tools: %s)",
        _audit_log_path,
        "on" if _tool_gate is not None else "off",
        sorted(_block_tools) or "[]",
    )
