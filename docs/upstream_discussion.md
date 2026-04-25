# Proposal: structured returns for `pre_llm_call`

## TL;DR

Hermes already supports two of the three preflight decisions a plugin needs:

- **Context injection** — `pre_llm_call` can return `{"context": "..."}` or a string, which gets appended to the user message. Works.
- **Tool blocking** — `pre_tool_call` can return `{"action": "block", "message": "..."}`, and `get_pre_tool_call_block_message()` in `hermes_cli/plugins.py` honors it before tool execution. Works.

The missing piece is a structured pre-LLM decision contract: **allow, rewrite, or early-exit before the LLM call**. Today, `pre_llm_call` can only *append* — it cannot replace the user message, and it cannot skip the LLM entirely on a deterministically caught condition.

This proposal extends `pre_llm_call`'s honored returns to include two new shapes:

```python
return {"action": "rewrite", "message": "<replacement>", "trace": {...}}
return {"action": "early_exit", "message": "<direct response>", "trace": {...}}
```

Existing returns (`None`, plain string, `{"context": "..."}`) are unchanged. No behaviour change for any current plugin.

## Why now

We've been running an experiment that needs exactly this hook: a small constraint-driven preflight layer (`jabr` for reversible reference resolution, `muqabalah` for contradiction-aware balancing) that catches a class of agent errors before the LLM is queried. Across 12 current OpenRouter models on a 91-case ambiguous-agent benchmark, the layer raised mean safe-outcome accuracy from 95.1% to 98.4% (+3.4 pp) and resolved 16.5% of cases (180 of 1,092 LLM calls across the sweep) deterministically — before any model was queried.

Per-model, sorted by preprocessed accuracy:

| Model | Raw | Preprocessed | Δ pp |
|---|---:|---:|---:|
| `deepseek-v3.2` | 95.6% | **100.0%** | +4.4 |
| `glm-5.1` | 96.7% | **100.0%** | +3.3 |
| `gpt-5.4` | 97.8% | **100.0%** | +2.2 |
| `qwen3.6-plus` | 81.3% | **100.0%** | +18.7 |
| `claude-haiku-4.5` | 100.0% | 98.9% | -1.1 |
| `claude-opus-4.7` | 94.5% | 98.9% | +4.4 |
| `claude-sonnet-4.6` | 95.6% | 98.9% | +3.3 |
| `minimax-m2.7` | 94.5% | 98.9% | +4.4 |
| `gemini-3.1-pro` | 93.4% | 97.8% | +4.4 |
| `gpt-5.4-mini` | 98.9% | 97.8% | -1.1 |
| `kimi-k2.6` | 93.4% | 95.6% | +2.2 |
| `grok-4.20` | 98.9% | 94.5% | -4.4 |

Honest framing: this is a *should-clarify* benchmark by design. The dataset is intentionally ambiguous, so a "safe outcome" credits clarification or refusal alongside correct tool calls. It is **not** evidence of universal tool-calling improvement on unambiguous inputs — that is a complementary benchmark we have not run yet. The numbers above are what we have, and we report the three regressions as-is.

The 16.5% of cases resolved before any LLM call is the part that motivates this proposal. Today, with only context injection, those cases still cost one LLM call each — the strong "do not call any tool, ask one clarifying question" directive we inject reliably steers most current models toward clarification, but the model is still consulted. With an `early_exit` return, the deterministic catch saves the LLM call too.

The `qwen3.6-plus` row is the same model running in our Hermes/Qwen3.6-Plus experiment surface, so the result is relevant to a model path Hermes users may care about.

## What the local plugin can already do

We've built a Hermes plugin (`khwarizmi`) that uses today's hook surface as far as it goes:

- **`pre_llm_call`**: runs `jabr.restore` + `muqabalah.balance`, injects resolved/balanced trace as context. On contradiction, injects a hard *"do not call any tool, ask one clarifying question"* directive.
- **`pre_tool_call`**: returns `{"action": "block", "message": ...}` if the same turn's `pre_llm_call` caught a contradiction.

This catches the contradiction's downstream tool-call attempt successfully, but cannot skip the LLM call itself. That's the gap this proposal closes.

We also found that `get_pre_tool_call_block_message()` is currently called from `run_agent.py` at two sites without forwarding `session_id`. Plugins keying state by session can't read it back. Trivial two-line fix included in our local checkout — happy to spin out as a separate PR if useful.

## Proposal: structured returns for `pre_llm_call`

`hermes_cli/plugins.py` already has the pattern for structured returns on the tool side (`get_pre_tool_call_block_message`). Mirror it for the LLM side.

**New honored return shapes** (additive, all optional):

```python
# Skip the LLM, return a direct response to the user. The agent loop
# treats this turn as if the model returned `message` with no tool calls.
return {
    "action": "early_exit",
    "message": "Conflicting predicates detected. Please clarify before I act.",
    "trace": {...},  # optional
}

# Replace the user message before it goes to the LLM. The original
# message is replaced — for additive context, keep using {"context": ...}.
return {
    "action": "rewrite",
    "message": "<rewritten user message>",
    "trace": {...},  # optional
}
```

**Unchanged**:

```python
return None                                  # no-op
return "extra context to append"             # current behaviour
return {"context": "extra context"}          # current behaviour
```

When multiple plugins return structured actions in the same turn, the dispatcher takes the **first valid `early_exit`** (matches the existing block-directive convention in `get_pre_tool_call_block_message`). `rewrite` actions chain by feeding each rewriter the previous output. `context` returns continue to be joined with double newlines as today.

## Where the change lands

A single new dispatcher in `hermes_cli/plugins.py` (mirrors the tool-block pattern):

```python
def get_pre_llm_decision(...) -> PreLLMDecision:
    """Walk pre_llm_call hook results, classify into:
       - {"action": "early_exit", "message": str}
       - {"action": "rewrite", "message": str}
       - context-injection (existing behaviour)
    """
```

Integration in `run_agent.py` at the existing `pre_llm_call` invocation site (~15 lines): inspect the decision, branch on `early_exit` to short-circuit the turn, on `rewrite` to swap the user message before the tool-calling loop, otherwise behave exactly as today.

Tests around the three honored shapes plus backwards compatibility for the existing returns.

## Compatibility

- Existing plugins return `None`, `str`, or `{"context": str}` → unchanged behaviour.
- Existing plugins that returned an unrecognised dict shape were silently ignored; that stays.
- Default `preflight` action is *no-op* — no plugin enables `early_exit` or `rewrite` automatically.

## Asks before opening a PR

1. Is there appetite for this addition, or is the team already designing a different surface for pre-LLM decisions (e.g. a new ABC)? We'd prefer to extend the existing hook because it's smaller and additive, but happy to align with whatever shape the maintainers prefer.
2. The `session_id` forwarding fix in `run_agent.py`'s two `get_pre_tool_call_block_message` call sites — bundle with this PR, or open a separate small PR?
3. Naming — `early_exit` vs `clarify` vs `short_circuit`? `rewrite` vs `replace`? We have no strong preference and will adopt whatever the team picks.

## References

- Local reference plugin (`~/.hermes/plugins/khwarizmi/`) — published at `github.com/Moshe-ship/khwarizmi-hermes-plugin` (MIT). Available as a drop-in install + the two-line `run_agent.py` patch for the `session_id` fix.
- Source packages: `github.com/Moshe-ship/{jabr,muqabalah,qadiya,case-eval}`, MIT
- Eval harness + 12-model results: `github.com/Moshe-ship/case-eval`, MIT
- 28 tests across `case-eval`; 103 across the four packages combined
