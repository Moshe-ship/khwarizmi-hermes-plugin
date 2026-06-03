"""Regression test: pre_tool_call must recover the turn's session_id.

Hermes fires `pre_tool_call` with session_id="" (run_agent._invoke_tool passes
only task_id). Without correlation, two things break:

  1. tool-block receipts are orphaned (session_id="").
  2. the contradiction->block gate looks up per-session state under "" and
     never fires — a contradictory turn could still run tools.

This test reproduces Hermes's exact call shape and asserts both are fixed.
Run: python -m pytest tests/ -q   (or: python tests/test_session_correlation.py)
"""

from __future__ import annotations

import os
import sys

# Run straight from the checkout without PYTHONPATH.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import khwarizmi

if not khwarizmi._IMPORT_OK:  # pragma: no cover - environment guard
    raise SystemExit(f"mizan not importable, cannot test: {khwarizmi._IMPORT_ERR}")

SESSION = "20260603_demo_abc123"


def _capture_audit(monkeypatchable):
    """Replace khwarizmi._audit with an in-memory collector. Returns the list."""
    records: list[dict] = []

    def fake_audit(session_id, kind, payload):
        records.append({"session_id": session_id, "kind": kind, **payload})

    monkeypatchable("_audit", fake_audit)
    return records


def _set_attr(name, value):
    setattr(khwarizmi, name, value)


def _reset_state():
    khwarizmi._session_state.clear()
    khwarizmi._current_session.set("")


def test_tool_block_receipt_is_correlated_to_session():
    """A blocked tool call must carry the turn's real session_id, not ''."""
    _reset_state()
    records = _capture_audit(_set_attr)

    # Turn starts: Hermes gives pre_llm_call the REAL session_id.
    khwarizmi._pre_llm_call(
        session_id=SESSION,
        user_message="Read the report and email Sara.",
        conversation_history=[],
        is_first_turn=True,
        model="test",
        platform="cli",
    )

    # Force a tool gate so a block fires regardless of allowlist config.
    _set_attr("_block_tools", {"terminal"})

    # Hermes fires pre_tool_call with session_id="" (the bug we correct).
    out = khwarizmi._pre_tool_call(
        tool_name="terminal", args={"command": "ls"}, task_id="t1", session_id=""
    )

    assert out and out["action"] == "block"
    blocks = [r for r in records if r["kind"].startswith("tool_blocked")]
    assert blocks, "expected a tool_blocked audit record"
    assert blocks[-1]["session_id"] == SESSION, (
        f"receipt orphaned: got {blocks[-1]['session_id']!r}, want {SESSION!r}"
    )
    print("OK: tool-block receipt correlated to", blocks[-1]["session_id"])


def test_contradiction_blocks_tools_for_the_turn():
    """A contradiction caught in pre_llm_call must block tools in pre_tool_call
    even though Hermes passes session_id=''."""
    _reset_state()
    _set_attr("_block_tools", set())  # no env blocklist; rely on contradiction gate
    records = _capture_audit(_set_attr)

    # "approve" vs "reject" is a default contradiction predicate.
    res = khwarizmi._pre_llm_call(
        session_id=SESSION,
        user_message="Approve the budget but reject it.",
        conversation_history=[],
        is_first_turn=True,
        model="test",
        platform="cli",
    )
    assert res and "contradiction" in res["context"].lower()

    # Tool attempt this turn — Hermes gives "" — must still be blocked.
    out = khwarizmi._pre_tool_call(
        tool_name="some_tool", args={}, task_id="t1", session_id=""
    )
    assert out and out["action"] == "block", "contradiction->block gate did not fire"
    blocked = [r for r in records if r["kind"] == "tool_blocked_contradiction"]
    assert blocked and blocked[-1]["session_id"] == SESSION
    print("OK: contradiction blocked the tool, receipt session =", blocked[-1]["session_id"])


if __name__ == "__main__":
    test_tool_block_receipt_is_correlated_to_session()
    test_contradiction_blocks_tools_for_the_turn()
    print("\nALL PASS")
