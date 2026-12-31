---
name: modulus-cost
description: Analyze and optimize token cost across Modulus multi-agent designs, prompt caching, compaction, budgets, and model tiers. Use when designing agent architectures, debugging high run costs, configuring model pricing, or tuning delegation.
---

# Modulus Cost & Token Optimization

In Modulus, the price of a request is dominated by `prompt_tokens * turns`. Prompt caching, context compaction, and delegating work to cheaper model tiers matter far more than shaving output tokens.

## Key Levers

1. **Prompt Caching (`cached_input` pricing & prefix stability)**
   - Report `input_tokens` as the whole prompt, with `cached_input_tokens` and `cache_write_tokens` as parts of it (`modulus/core/resources/llm/prices.py`).
   - Always define `cached_input` prices for every model in `DEFAULT_PRICES` (`prices.py`) or `[prices]` in `modulus.toml`. Missing `cached_input` bills cached tokens at the full input rate (in real coder runs with an 82.7% cache hit rate, missing `cached_input` inflated recorded cost from ~$16.37 to $51.71).
   - Keep system prompts and tool definitions stable across turns so provider prefix caches stay warm.

2. **Model Tiers & Delegation**
   - Route exploration, broad searches, mechanical multi-file edits, and test writing to cheaper tiers (`explore`, `delegate`, flash/haiku/hydrogen models via `[vars]`).
   - Reserve flagship models for design, coordination, and tricky logic.
   - Batch independent tool calls and parallel subagents in one turn to reduce total turns.

3. **Context Compaction (`compact_at`)**
   - Set `compact_at` on long-running agents (`modulus/core/resources/agent/compaction.py`) so prompt size does not grow linearly across dozens of turns.
   - Provider caveat: current Claude models reject edited history under thinking blocks, so compaction drops `Message.raw` and rebuilds turns.
   - Keep tool outputs small: use `search(..., output_mode="files")`, `outline`, and `read_file(offset, limit)` instead of reading whole large files into context.

4. **Budgets (`max_cost`)**
   - Every agent call charges its cost to a `Budget` chain (agent inside flow, sub-agent inside caller) and stops cleanly at `max_cost`.
   - Set sensible `max_cost` caps on flows and sub-agents to prevent runaway loops.

## Measuring & Auditing Cost

- Inspect run traces in `~/.modulus/.modulus/runs/<app>/` to break down turns, input tokens, cached input %, output tokens, and cost per model.
- For single-request profiling (only when asked to run live models), run `modulus --print "..." --output-format json` against a scratch clone to inspect turn count, context growth, and cost.
- Check `tests/core/test_cost.py` and `tests/core/agent/test_context.py` when changing pricing, budget accounting, or compaction logic.
