# What a task costs

The same tasks through Claude Code and through a checkout of Modulus, counted the same way: from the transcripts Claude Code
keeps, at the API's prices. `python evals/efficiency/run.py --help` says how to run it. It calls real models.

## 0.69.0, December 2026

Mean of two runs a task. All on Claude Opus 5.6 at low effort; Modulus with Sonnet 5.5 as its quick model and Haiku 5.5 as its
cheap one, reviews at medium effort. Every run passed its check.

| Task | Claude Code | Modulus 0.68.0 | Modulus 0.69.0 |
| --- | --- | --- | --- |
| `bug_duration` | $0.20 | $0.03 | $0.03 |
| `money_negative` | $0.23 | $0.05 | $0.03 |
| `verify_quiet` | $0.49 | $0.38 | $0.07 |
| `verify_json` | $0.83 | $1.01 | $0.17 |
| `multi_file_config_key` | $0.39 | $0.63 | $0.38 |
| `pr_escape` | $0.67 | $0.74 | $0.68 |
| `slow_regex` | $1.27 | $1.64 | $1.14 |
| `java` | $0.73 | $1.15 | $0.97 |
| `question_safe` | $0.40 | $0.00 | $0.00 |
| `question_reports` | $0.37 | $0.01 | $0.01 |
| All ten | $5.58 | $5.64 | $3.50 |
| Without the questions | $4.82 | $5.63 | $3.48 |

What to know before quoting it:

- Two runs a task is few. The same task can cost twice as much the next time, so small differences mean nothing.
- `verify_json` and `bug_duration` were run again after a last fix, because of what they showed ($0.60 and $0.10 before it). The
  other tasks are from just before that fix.
- Six tasks were also used while building 0.69.0. `money_negative`, `slow_regex`, `verify_json` and `question_reports` weren't,
  until that last fix for `verify_json`.
- Most of the saving is work that goes to a cheaper model. Where Opus does it, the cost is about Claude Code's, and more when a
  review follows (`java`: about $0.26 of it). A long, open-ended job saves less than this table.
- A check can pass bad work. An earlier version sent `multi_file_config_key` to the quick model for $0.10. It passed, and one of
  three had a field in the wrong form, and none had a test. Read the diffs, not only the table.
