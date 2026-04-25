"""khwarizmi — pre-LLM preflight for Hermes Agent.

Wires two of the four steps from the constraint-driven pattern onto
Hermes's existing plugin hooks. Zero core patches required for the
default behaviour. The qadiya (constraint-driven classification +
registered dispatch) step is NOT yet integrated — see "open work" below.

Hooks:
  pre_llm_call   — jabr.restore + muqabalah.balance on the user message,
                   inject the resolved/balanced trace as context. On
                   contradiction, inject a hard "ask one clarifying
                   question, do not call any tool" directive AND stash
                   the conflict reason on the session.
  pre_tool_call  — Audit every tool call. If a contradiction was caught
                   in this turn's pre_llm_call, hard-block the tool with
                   {"action": "block", "message": ...}. Also blocks
                   tools listed in KHWARIZMI_BLOCK_TOOLS env (env-driven
                   allow-list, not constraint-driven yet).
  on_session_end — Flush per-session state and write a session_end audit
                   record.

Open work (not done in v0.1):
  - qadiya integration. Tool blocking today is a session-state check +
    env blocklist. A real qadiya CaseRegistry built from the agent's
    constraint set, validated for completeness at startup, would let
    pre_tool_call check whether a proposed tool maps to a registered
    case. Not wired yet; the plugin name nods at the destination, not
    the current state.
  - Default contradiction predicates are deliberately small and
    English-only. Production traffic will need a richer set, ideally
    profile-specific.
  - The current pre_llm_call hook can only APPEND context to the user
    message. It cannot replace the message or skip the LLM. So
    contradictions still cost one LLM call per turn — the strong
    injected directive steers most current models toward clarification,
    but the model is still consulted. To recover that call, pre_llm_call
    needs structured returns: {"action": "early_exit", "message": str}.
    Proposed upstream at NousResearch/Hermes-Agent.

Config (optional): ~/.hermes/plugins/khwarizmi/config.yaml
  contradiction_predicates:
    - ["yes", "no"]
    - ["send", "cancel"]
    - ["now", "later"]
  default_pronoun: null
  audit_log: ~/.hermes/plugins/khwarizmi/audit.jsonl

Env:
  KHWARIZMI_BLOCK_TOOLS    Comma-separated list of tool names to block
                           outright. Default: "" (audit only, no block).
  KHWARIZMI_AUDIT_OFF      Set to "1" to disable audit logging.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ----------------------------------------------------------------------
# Import the four packages defensively. If they're missing the plugin
# registers nothing rather than crashing Hermes startup.
# ----------------------------------------------------------------------

_IMPORT_OK = True
_IMPORT_ERR: Optional[str] = None

# Ensure the source checkouts are importable. Fall back to whatever's on
# sys.path if these specific paths don't exist.
for candidate in (
    str(Path.home() / "Projects" / "jabr"),
    str(Path.home() / "Projects" / "muqabalah"),
    str(Path.home() / "Projects" / "qadiya"),
):
    if Path(candidate).is_dir() and candidate not in sys.path:
        sys.path.insert(0, candidate)

try:
    from jabr import restore, RestorationContext  # type: ignore
    from muqabalah import balance, CancellationContext, CancellationConflict  # type: ignore
    # NOTE: qadiya is intentionally not imported here. v0.1 only uses
    # jabr + muqabalah. qadiya constraint-driven dispatch is open work.
except Exception as e:  # noqa: BLE001
    _IMPORT_OK = False
    _IMPORT_ERR = f"{type(e).__name__}: {e}"
    logger.warning("[khwarizmi] disabled — could not import jabr/muqabalah: %s", _IMPORT_ERR)


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------

PLUGIN_DIR = Path(__file__).resolve().parent
DEFAULT_AUDIT_LOG = PLUGIN_DIR / "audit.jsonl"

# Sensible default predicate pairs. Override via config.yaml.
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
# RestorationContext fields (see jabr/core.py): referents resolves
# pronouns to names; defaults supplies fallback values for missing slots.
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

# Per-session in-memory state — keyed by session_id.
_session_state: Dict[str, Dict[str, Any]] = {}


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
# pre_llm_call — jabr.restore + muqabalah.balance, inject as context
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

    # Step 1: jabr.restore
    rctx = RestorationContext(
        now=datetime.now(),
        referents=dict(_referents),
        defaults=dict(_defaults),
    )
    try:
        restored = restore(user_message, rctx)
    except Exception as e:  # noqa: BLE001
        logger.warning("[khwarizmi] jabr.restore failed: %s", e)
        return None

    # Step 2: muqabalah.balance
    cctx = CancellationContext(contradiction_predicates=_contradiction_predicates)
    try:
        balanced = balance(restored.output, cctx)
    except CancellationConflict as conflict:
        # Contradiction detected. We can't short-circuit the turn on the
        # current hook surface, so we inject a strong directive that
        # most models will obey — ask one clarifying question, do not
        # dispatch any tool.
        _audit(
            session_id,
            "contradiction_caught",
            {"input": user_message, "conflict": str(conflict), "model": model},
        )
        # Stash for pre_tool_call — if a tool is attempted this turn, block.
        _session_state.setdefault(session_id, {})["last_contradiction"] = str(conflict)
        return {
            "context": (
                "[khwarizmi: contradiction detected]\n"
                f"The user's input contains conflicting predicates: {conflict}.\n"
                "Do NOT call any tool this turn.\n"
                "Ask one short clarifying question to resolve the conflict, then stop."
            )
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("[khwarizmi] muqabalah.balance failed: %s", e)
        return None

    # Stash trace for the pre_tool_call audit.
    j_entries = list(getattr(restored.trace, "entries", ()) or ())
    m_entries = list(getattr(balanced.trace, "entries", ()) or ())
    _session_state.setdefault(session_id, {})["last_trace"] = {
        "jabr": _trace_to_dict(restored.trace),
        "muqabalah": _trace_to_dict(balanced.trace),
        "balanced_input": balanced.output,
    }
    _audit(
        session_id,
        "preflight",
        {
            "model": model,
            "platform": platform,
            "is_first_turn": is_first_turn,
            "input": user_message,
            "balanced": balanced.output,
            "jabr_substitutions": len(j_entries),
            "muqabalah_changes": len(m_entries),
        },
    )

    # Inject the resolved/balanced text as context (appended to user msg).
    pieces: List[str] = ["[khwarizmi: preflight applied]"]
    if j_entries:
        pieces.append("resolved-references:")
        for e in j_entries:
            kind = getattr(e, "kind", "?")
            original = getattr(e, "original_text", "?")
            value = getattr(e, "value", "?")
            source = getattr(e, "source", "?")
            pieces.append(f"  {original!r}  →  {kind}={value}  ({source})")
    if balanced.output != user_message:
        pieces.append(f"balanced-input: {balanced.output}")
    if len(pieces) == 1:
        # No substitutions, no balancing — don't waste context.
        return None
    return {"context": "\n".join(pieces)}


def _trace_to_dict(trace: Any) -> Optional[Dict[str, Any]]:
    """Serialise a jabr/muqabalah trace to a JSONable dict."""
    if trace is None:
        return None
    if hasattr(trace, "to_dict"):
        try:
            return trace.to_dict()
        except Exception:  # noqa: BLE001
            pass
    # Fallback — best-effort shallow extraction of the entries list.
    entries = getattr(trace, "entries", None) or ()
    return {
        "entries": [
            {
                k: getattr(e, k, None)
                for k in ("entry_id", "kind", "original_text", "value", "source")
            }
            for e in entries
        ],
    }


# ----------------------------------------------------------------------
# pre_tool_call — contradiction/blocklist enforcement + audit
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
    # Hermes's get_pre_tool_call_block_message dispatcher passes session_id
    # only after the run_agent.py patch (≥ this plugin's v0.1). Older Hermes
    # builds will pass session_id="" and the per-session block path will
    # silently no-op. Env blocklist still works in that case.
    state = _session_state.get(session_id, {}) if session_id else {}

    # If muqabalah caught a contradiction this turn, every tool call is
    # suspect — block with the contradiction reason.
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

    # Explicit blocklist (env-controlled, opt-in).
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

    # Audit pass — log only.
    _audit(
        session_id,
        "tool_call",
        {
            "tool": tool_name,
            "args": args,
            "task_id": task_id,
            "tool_call_id": tool_call_id,
            "balanced_input": state.get("last_trace", {}).get("balanced_input"),
        },
    )
    return None


# ----------------------------------------------------------------------
# on_session_end — flush stale state
# ----------------------------------------------------------------------


def _on_session_end(session_id: str = "", **kwargs: Any) -> None:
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
        "(audit log: %s, block_tools: %s)",
        _audit_log_path,
        sorted(_block_tools) or "[]",
    )
