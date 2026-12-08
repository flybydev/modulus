"""
The coding agents' tools, and the steps of their flow that run without a model.

Thin re-export facade over `code_tools`.
"""
from code_tools.state import (
    SKIP_DIRS, MAX_READ_LINES, MAX_LINE_CHARS, MAX_OUTPUT, COMMAND_TIMEOUT, TEST_TIMEOUT, GUIDES, GUIDE_CHARS, GIT_READ, TEST_WORDS, _approved, _sites, _processes, _read, _edits_allowed, _todos, _plans, _baseline, _results, workspace, _resolve, SENSITIVE, _secrets_allowed, _rel, _run, _stop_flag, COMMIT_COAUTHOR, GIT_COMMIT, with_coauthor, _trailers, _git_has_trailers, sandboxed, _progress, _step_log, run_process, _is_git, _clip_middle, _tree_state, _rex_panes, _var, _json,
)
from code_tools.files import (
    IMAGE_TYPES, MAX_IMAGE_BYTES, read_file, _did_you_mean, _files, _glob_regex, list_files, search, _python_search, OUTLINE_PATTERNS, outline, _may_edit, _diff, _snippet, edit_file, _read_exact, _write_exact, _replace, multi_edit, write_file,
)
from code_tools.shell import (
    _git_safe, _python_safe, SAFE_COMMANDS, RISKY_TOKENS, SEPARATORS, ASSIGNMENT, SAFE_ENV, _program, SHELLS, _has_short_flag, _approval_key, PERMISSIONS, _permission_workspace, _rules, _matches, save_rule, _segments, denied_by, _segment_safe, SYSTEM_DIRS, _FORK_BOMB, _RAW_DEVICE_WRITE, _PIPE_TO_SHELL, _SUDO_ARG_FLAGS, _ENV_ARG_FLAGS, _REDIRECT_OPS, _SUBSHELL_CMD, _dangerous_delete_target, _split_for_danger, _segment_dangerous_reason, dangerous_reason, command_is_safe, _unapproved_keys, _approve, run_command, READING, _note_reads, BACKGROUND_OUTPUT, _start_background, _new_output, _process, read_process, stop_process, _stop, stop_all,
)
from code_tools.rex import (
    REX_DIRECTIONS, _rex_available, _approve_rex_open, open_terminal, read_terminal, close_terminal, _run_cancellable, send_terminal, wait_terminal,
)
from code_tools.web import (
    WEB_CHARS, WEB_BYTES, _public_host, page_text, web_fetch, _parse_search_results, web_search,
)
from code_tools.git_flow import (
    test_command, PYTEST_FAILED, OTHER_FAILED, PYTEST_SUMMARY, _test_run, _step_stopped, failures, related_tests, _run_tests_in, _before, _targeted_tests, run_tests, PREFIXES, APPROVALS, _ASK_RE, _QUICK_RE, route_rules, ROUTES, MIN_CONFIDENCE, route, _route_from, baseline, REVIEW_LINES, REVIEW_ROUNDS, REVIEW_DIFF_CHARS, _snapshot, _untracked, DOC_SUFFIXES, DOC_NAMES, is_doc_file, changed_files_since_baseline, is_test_file, code_lines_since_baseline, changes_since_baseline, undo, _review_diff, _quick_check, check, merge_to_origin,
)
from code_tools.meta import (
    TODO_LINE, todo_write, ask_user, environment, environment_brief, read_crash_log, now, add_skill,
)
