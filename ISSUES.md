# Issues

Problems found while working on Modulus. Update an entry when it's fixed or changes.

## Critical issues

None known.

## Warnings

- **Gemini 4 costs are overstated.** The `[prices]` entries for `gemini-4-hydrogen`, `gemini-4-neon`
  and `gemini-4-carbon` in `modulus/templates/home/modulus.toml` have no `cached_input` price, so
  tokens read from Gemini's implicit cache are charged at the full input price. In the coder's runs
  about 83% of input tokens were cache hits, and Modulus reported about $51 for usage Google billed
  at about $32. `max_cost` budgets stop runs early for the same reason. Fix: add the published
  cached input prices once they're confirmed (Vertex billing shows cached input as its own SKU).
- **Publishing to PyPI relies on the `pypi` environment's required reviewer.** The environment has
  no deployment branch or tag policy, and `.github/workflows/publish.yml` also runs on
  `workflow_dispatch`, which skips the tag and version check. Anyone with write access could
  dispatch it from a branch. Removing the reviewer without restricting the environment to `v*`
  tags (which only admins can create) would let them publish.

## Missing features

- **`/sessions delete all` has no confirmation.** Deleting sessions also clears their conversation
  memory, so a mistyped command cannot be taken back.
- **Finished runs can't be deleted from the chat.** `/runs delete` only reaches unfinished runs, the
  ones `/runs` lists. Finished ones need `modulus runs <deployment> --delete --all`.
