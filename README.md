# khwarizmi-hermes-plugin

Pre-LLM preflight plugin for [Hermes Agent](https://hermes-agent.nousresearch.com/). Wires `jabr` (reversible reference resolution) and `muqabalah` (contradiction-aware balancing) into Hermes's existing `pre_llm_call` and `pre_tool_call` hooks.

> v0.1 — proof-of-concept. Uses two of the four steps from the constraint-driven pattern (Restore, Balance). The third and fourth steps (`qadiya` constraint-driven classification + registered dispatch) are open work.

---

## What it does today

| Hook | Action |
|---|---|
| `pre_llm_call` | Runs `jabr.restore` + `muqabalah.balance` on the user message. Injects resolved-reference and balanced-input traces as context. On contradiction, injects a hard *"do not call any tool, ask one clarifying question"* directive and stashes the conflict reason on the session. |
| `pre_tool_call` | If muqabalah caught a contradiction earlier in this turn, returns `{"action": "block", "message": ...}` — picked up by Hermes's `get_pre_tool_call_block_message()`. Also blocks tools listed in `KHWARIZMI_BLOCK_TOOLS`. Otherwise audits. |
| `on_session_end` | Flushes per-session state, writes a `session_end` audit record. |

Every event is appended to `~/.hermes/plugins/khwarizmi/audit.jsonl` (JSONL, append-only).

## What it does NOT do (yet)

- **No qadiya integration.** The plugin name nods at the destination, not the current state. Tool blocking today is a session-state check + env-driven blocklist — it is *not* constraint-driven `CaseRegistry` validation.
- **No LLM-call saving on contradictions.** Hermes's existing `pre_llm_call` can only *append* context. It cannot replace the user message, and it cannot short-circuit the turn. So contradictions still cost one LLM call per turn — the strong injected directive steers most current models toward clarification, but the model is still consulted. Closing this gap requires the upstream extension proposed in [`docs/upstream_discussion.md`](docs/upstream_discussion.md).
- **Default contradiction predicates are minimal.** English-only, eight pairs. Fine for smoke tests, not for production traffic. Override via `config.yaml`.

## Install

```bash
git clone https://github.com/Moshe-ship/khwarizmi-hermes-plugin
mkdir -p ~/.hermes/plugins
cp -r khwarizmi-hermes-plugin/khwarizmi ~/.hermes/plugins/
```

Hermes plugins are opt-in by default. Enable:

```bash
hermes plugins enable khwarizmi
```

That adds `khwarizmi` to `plugins.enabled` in `~/.hermes/config.yaml`.

Install the two upstream packages the plugin imports:

```bash
pip install git+https://github.com/Moshe-ship/jabr.git
pip install git+https://github.com/Moshe-ship/muqabalah.git
```

Or, if you have the source checkouts at `~/Projects/jabr/` and `~/Projects/muqabalah/`, the plugin auto-vendors them onto `sys.path` at import time — no `pip install` needed for development.

## Required core patch

Hermes commit `fc8e4ebf` calls `get_pre_tool_call_block_message()` at two sites in `run_agent.py` without forwarding `session_id`. Plugins that key state by session can't read it back. Apply [`patches/run_agent_session_id.patch`](patches/run_agent_session_id.patch):

```bash
cd ~/.hermes/hermes-agent
git apply /path/to/khwarizmi-hermes-plugin/patches/run_agent_session_id.patch
```

Or do the two-line edit by hand at lines ~7551 and ~7993:

```python
# before
block_message = get_pre_tool_call_block_message(
    function_name, function_args, task_id=effective_task_id or "",
)
# after
block_message = get_pre_tool_call_block_message(
    function_name, function_args,
    task_id=effective_task_id or "",
    session_id=self.session_id or "",
)
```

Without that patch, the env blocklist still works, but the contradiction-triggered tool block silently no-ops because `session_id` arrives as `""`. The patch is also proposed upstream alongside the main `pre_llm_call` extension — see `docs/upstream_discussion.md`.

## Configure (optional)

`~/.hermes/plugins/khwarizmi/config.yaml`:

```yaml
contradiction_predicates:
  - ["yes", "no"]
  - ["send", "cancel"]
  - ["send", "do not send"]
  - ["now", "later"]
  - ["public", "private"]
  - ["approve", "reject"]
  - ["delete", "keep"]

# jabr: pronoun → name resolution
referents:
  # her: Alice
  # him: Bob

# jabr: defaults for missing slots
defaults:
  # recipient: Alice
  # channel: "#general"

audit_log: ~/.hermes/plugins/khwarizmi/audit.jsonl
```

Env knobs:

| Variable | Purpose |
|---|---|
| `KHWARIZMI_BLOCK_TOOLS` | Comma-separated tool names to hard-block via `{"action": "block"}`. |
| `KHWARIZMI_AUDIT_OFF` | Set to `1` to disable the audit log. |

## Verify

```bash
tail -f ~/.hermes/plugins/khwarizmi/audit.jsonl
```

In a fresh Hermes session, expect:

- one `preflight` record per turn (with `jabr_substitutions` and `muqabalah_changes` counts)
- one `tool_call` record per tool the agent dispatches
- a `contradiction_caught` record when the user input contains a configured contradiction predicate
- a `tool_blocked_contradiction` record if the model still attempts a tool after a contradiction was caught
- a `session_end` record on session shutdown

## Upstream proposal

The full proposal — *structured returns for `pre_llm_call` (allow / rewrite / early-exit)* — is in [`docs/upstream_discussion.md`](docs/upstream_discussion.md). This plugin is the reference implementation that motivates that discussion: every part of the pattern works on the existing hooks *except* the LLM-skip path on deterministically caught conditions.

## Honest framing

The benchmark behind this work is intentionally a *should-clarify* set, not a *should-call-a-tool* set. Across 12 current OpenRouter models on 91 ambiguous cases, the four-step pattern (in its unrestricted reference form, not this hook-limited subset) raised mean safe-outcome accuracy from 95.1% to 98.4% and resolved 16.5% of cases before any LLM call. Local plugin behaviour will differ on different traffic distributions. Full reports: [`Moshe-ship/case-eval`](https://github.com/Moshe-ship/case-eval).

## License

MIT. See [LICENSE](LICENSE).
