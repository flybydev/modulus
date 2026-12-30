# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The coding agents' tools, and the steps of their flow that run without a model.

Thin re-export facade over `code_tools`.
"""
from code_tools.approval_eval import (
    judge_approval as judge_approval,
)
from code_tools.asks import (
    judge_commit as judge_commit,
)
from code_tools.broad_rules import (
    set_aside_rules as set_aside_rules,
)
from code_tools.change_since import (
    DOC_NAMES as DOC_NAMES,
)
from code_tools.change_since import (
    DOC_SUFFIXES as DOC_SUFFIXES,
)
from code_tools.change_since import (
    REVIEW_DIFF_CHARS as REVIEW_DIFF_CHARS,
)
from code_tools.change_since import (
    _review_diff as _review_diff,
)
from code_tools.change_since import (
    _snapshot as _snapshot,
)
from code_tools.change_since import (
    _untracked as _untracked,
)
from code_tools.change_since import (
    changed_files_since_baseline as changed_files_since_baseline,
)
from code_tools.change_since import (
    changes as changes,
)
from code_tools.change_since import (
    changes_since_baseline as changes_since_baseline,
)
from code_tools.change_since import (
    code_lines_since_baseline as code_lines_since_baseline,
)
from code_tools.change_since import (
    is_doc_file as is_doc_file,
)
from code_tools.change_since import (
    is_test_file as is_test_file,
)
from code_tools.change_since import (
    revert as revert,
)
from code_tools.change_since import (
    undo as undo,
)
from code_tools.changes import (
    show_change as show_change,
)
from code_tools.checking import (
    REVIEW_LINES as REVIEW_LINES,
)
from code_tools.checking import (
    REVIEW_ROUNDS as REVIEW_ROUNDS,
)
from code_tools.checking import (
    _quick_check as _quick_check,
)
from code_tools.checking import (
    check as check,
)
from code_tools.choosing_tests import (
    related_tests as related_tests,
)
from code_tools.claude import (
    list_claude_sessions as list_claude_sessions,
)
from code_tools.claude import (
    listen_for_claude as listen_for_claude,
)
from code_tools.claude import (
    send_to_claude as send_to_claude,
)
from code_tools.claude import (
    stop_listening_for_claude as stop_listening_for_claude,
)
from code_tools.commit_step import (
    check_message as check_message,
)
from code_tools.commit_step import (
    prepare_commit as prepare_commit,
)
from code_tools.connections import (
    permit_connection as permit_connection,
)
from code_tools.escalate import (
    escalate as escalate,
)
from code_tools.escalate import (
    hand_off as hand_off,
)
from code_tools.escalate import (
    job_left as job_left,
)
from code_tools.escalate import (
    listening as listening,
)
from code_tools.escalate import (
    request_ended as request_ended,
)
from code_tools.escalate import (
    start_request as start_request,
)
from code_tools.files import (
    IMAGE_TYPES as IMAGE_TYPES,
)
from code_tools.files import (
    MAX_IMAGE_BYTES as MAX_IMAGE_BYTES,
)
from code_tools.files import (
    OUTLINE_PATTERNS as OUTLINE_PATTERNS,
)
from code_tools.files import (
    _did_you_mean as _did_you_mean,
)
from code_tools.files import (
    _diff as _diff,
)
from code_tools.files import (
    _files as _files,
)
from code_tools.files import (
    _glob_regex as _glob_regex,
)
from code_tools.files import (
    _may_edit as _may_edit,
)
from code_tools.files import (
    _python_search as _python_search,
)
from code_tools.files import (
    _read_exact as _read_exact,
)
from code_tools.files import (
    _replace as _replace,
)
from code_tools.files import (
    _write_exact as _write_exact,
)
from code_tools.files import (
    edit_file as edit_file,
)
from code_tools.files import (
    list_files as list_files,
)
from code_tools.files import (
    multi_edit as multi_edit,
)
from code_tools.files import (
    outline as outline,
)
from code_tools.files import (
    read_file as read_file,
)
from code_tools.files import (
    search as search,
)
from code_tools.files import (
    write_file as write_file,
)
from code_tools.git_flow import (
    give_up as give_up,
)
from code_tools.git_flow import (
    merge as merge,
)
from code_tools.git_flow import (
    merge_to_origin as merge_to_origin,
)
from code_tools.helpers import (
    helper_result as helper_result,
)
from code_tools.helpers import (
    message_helper as message_helper,
)
from code_tools.helpers import (
    stop_helper as stop_helper,
)
from code_tools.job import (
    edit_own_file as edit_own_file,
)
from code_tools.job import (
    job_environment as job_environment,
)
from code_tools.job import (
    job_now as job_now,
)
from code_tools.job import (
    record_decision as record_decision,
)
from code_tools.job import (
    write_own_file as write_own_file,
)
from code_tools.job import (
    write_plan as write_plan,
)
from code_tools.meta import (
    TODO_LINE as TODO_LINE,
)
from code_tools.meta import (
    add_skill as add_skill,
)
from code_tools.meta import (
    ask_user as ask_user,
)
from code_tools.meta import (
    checkpoint as checkpoint,
)
from code_tools.meta import (
    environment as environment,
)
from code_tools.meta import (
    environment_brief as environment_brief,
)
from code_tools.meta import (
    hand_over as hand_over,
)
from code_tools.meta import (
    notify_person as notify_person,
)
from code_tools.meta import (
    now as now,
)
from code_tools.meta import (
    place as place,
)
from code_tools.meta import (
    read_crash_log as read_crash_log,
)
from code_tools.meta import (
    todo_write as todo_write,
)
from code_tools.meta import (
    undo_to_checkpoint as undo_to_checkpoint,
)
from code_tools.meta import (
    withdraw_question as withdraw_question,
)
from code_tools.permissions import (
    PERMISSIONS as PERMISSIONS,
)
from code_tools.permissions import (
    _permission_workspace as _permission_workspace,
)
from code_tools.permissions import (
    _rules as _rules,
)
from code_tools.permissions import (
    allow_suggested as allow_suggested,
)
from code_tools.permissions import (
    approval_mode as approval_mode,
)
from code_tools.permissions import (
    forget_approval as forget_approval,
)
from code_tools.permissions import (
    permit as permit,
)
from code_tools.permissions import (
    save_rule as save_rule,
)
from code_tools.permissions import (
    session_approvals as session_approvals,
)
from code_tools.permissions import (
    suggested_rules as suggested_rules,
)
from code_tools.repomap import (
    definition as definition,
)
from code_tools.repomap import (
    references as references,
)
from code_tools.repomap import (
    repo_map as repo_map,
)
from code_tools.review import (
    review_rounds as review_rounds,
)
from code_tools.rex import (
    REX_DIRECTIONS as REX_DIRECTIONS,
)
from code_tools.rex import (
    _approve_rex_open as _approve_rex_open,
)
from code_tools.rex import (
    _rex_available as _rex_available,
)
from code_tools.rex import (
    _run_cancellable as _run_cancellable,
)
from code_tools.rex import (
    close_terminal as close_terminal,
)
from code_tools.rex import (
    list_terminals as list_terminals,
)
from code_tools.rex import (
    open_terminal as open_terminal,
)
from code_tools.rex import (
    read_terminal as read_terminal,
)
from code_tools.rex import (
    send_terminal as send_terminal,
)
from code_tools.rex import (
    wait_terminal as wait_terminal,
)
from code_tools.rex import (
    watch_terminal as watch_terminal,
)
from code_tools.risks import (
    risks as risks,
)
from code_tools.routing import (
    _ASK_RE as _ASK_RE,
)
from code_tools.routing import (
    _QUICK_RE as _QUICK_RE,
)
from code_tools.routing import (
    APPROVALS as APPROVALS,
)
from code_tools.routing import (
    MIN_CONFIDENCE as MIN_CONFIDENCE,
)
from code_tools.routing import (
    PREFIXES as PREFIXES,
)
from code_tools.routing import (
    ROUTES as ROUTES,
)
from code_tools.routing import (
    _route_from as _route_from,
)
from code_tools.routing import (
    baseline as baseline,
)
from code_tools.routing import (
    route as route,
)
from code_tools.routing import (
    route_rules as route_rules,
)
from code_tools.running_tests import (
    OTHER_FAILED as OTHER_FAILED,
)
from code_tools.running_tests import (
    PYTEST_FAILED as PYTEST_FAILED,
)
from code_tools.running_tests import (
    PYTEST_SUMMARY as PYTEST_SUMMARY,
)
from code_tools.running_tests import (
    _before as _before,
)
from code_tools.running_tests import (
    _run_tests_in as _run_tests_in,
)
from code_tools.running_tests import (
    _targeted_tests as _targeted_tests,
)
from code_tools.running_tests import (
    _test_run as _test_run,
)
from code_tools.running_tests import (
    failures as failures,
)
from code_tools.running_tests import (
    run_tests as run_tests,
)
from code_tools.running_tests import (
    test_command as test_command,
)
from code_tools.sessions import (
    answer_session as answer_session,
)
from code_tools.sessions import (
    list_sessions as list_sessions,
)
from code_tools.sessions import (
    send_to_session as send_to_session,
)
from code_tools.sessions import (
    watch_session as watch_session,
)
from code_tools.sessions import (
    withdraw_message as withdraw_message,
)
from code_tools.shell import (
    BACKGROUND_OUTPUT as BACKGROUND_OUTPUT,
)
from code_tools.shell import (
    READING as READING,
)
from code_tools.shell import (
    _matches as _matches,
)
from code_tools.shell import (
    _new_output as _new_output,
)
from code_tools.shell import (
    _note_reads as _note_reads,
)
from code_tools.shell import (
    _process as _process,
)
from code_tools.shell import (
    _start_background as _start_background,
)
from code_tools.shell import (
    _stop as _stop,
)
from code_tools.shell import (
    list_processes as list_processes,
)
from code_tools.shell import (
    read_process as read_process,
)
from code_tools.shell import (
    run_command as run_command,
)
from code_tools.shell import (
    run_python as run_python,
)
from code_tools.shell import (
    schedule_wakeup as schedule_wakeup,
)
from code_tools.shell import (
    start_task as start_task,
)
from code_tools.shell import (
    stop_all as stop_all,
)
from code_tools.shell import (
    stop_process as stop_process,
)
from code_tools.shell_approve import (
    _approve as _approve,
)
from code_tools.shell_danger import (
    _FORK_BOMB as _FORK_BOMB,
)
from code_tools.shell_danger import (
    _PIPE_TO_SHELL as _PIPE_TO_SHELL,
)
from code_tools.shell_danger import (
    _RAW_DEVICE_WRITE as _RAW_DEVICE_WRITE,
)
from code_tools.shell_danger import (
    SYSTEM_DIRS as SYSTEM_DIRS,
)
from code_tools.shell_danger import (
    _dangerous_delete_target as _dangerous_delete_target,
)
from code_tools.shell_danger import (
    _segment_dangerous_reason as _segment_dangerous_reason,
)
from code_tools.shell_danger import (
    dangerous_reason as dangerous_reason,
)
from code_tools.shell_danger import (
    destructive_reason as destructive_reason,
)
from code_tools.shell_danger import (
    trap_reason as trap_reason,
)
from code_tools.shell_danger import (
    workaround_reason as workaround_reason,
)
from code_tools.shell_read import (
    _REDIRECT_OPS as _REDIRECT_OPS,
)
from code_tools.shell_read import (
    _SUBSHELL_CMD as _SUBSHELL_CMD,
)
from code_tools.shell_read import (
    ASSIGNMENT as ASSIGNMENT,
)
from code_tools.shell_read import (
    SAFE_ENV as SAFE_ENV,
)
from code_tools.shell_read import (
    SEPARATORS as SEPARATORS,
)
from code_tools.shell_read import (
    SHELLS as SHELLS,
)
from code_tools.shell_read import (
    _has_short_flag as _has_short_flag,
)
from code_tools.shell_read import (
    _segments as _segments,
)
from code_tools.shell_read import (
    _split_for_danger as _split_for_danger,
)
from code_tools.shell_rules import (
    SAFE_COMMANDS as SAFE_COMMANDS,
)
from code_tools.shell_rules import (
    _approval_key as _approval_key,
)
from code_tools.shell_rules import (
    _git_safe as _git_safe,
)
from code_tools.shell_rules import (
    _program as _program,
)
from code_tools.shell_rules import (
    _python_safe as _python_safe,
)
from code_tools.shell_rules import (
    _segment_safe as _segment_safe,
)
from code_tools.shell_rules import (
    command_is_safe as command_is_safe,
)
from code_tools.shell_rules import (
    denied_by as denied_by,
)
from code_tools.state import (
    COMMAND_TIMEOUT as COMMAND_TIMEOUT,
)
from code_tools.state import (
    COMMIT_COAUTHOR as COMMIT_COAUTHOR,
)
from code_tools.state import (
    GIT_COMMIT as GIT_COMMIT,
)
from code_tools.state import (
    GIT_READ as GIT_READ,
)
from code_tools.state import (
    GUIDE_CHARS as GUIDE_CHARS,
)
from code_tools.state import (
    GUIDES as GUIDES,
)
from code_tools.state import (
    MAX_LINE_CHARS as MAX_LINE_CHARS,
)
from code_tools.state import (
    MAX_OUTPUT as MAX_OUTPUT,
)
from code_tools.state import (
    MAX_READ_LINES as MAX_READ_LINES,
)
from code_tools.state import (
    SENSITIVE as SENSITIVE,
)
from code_tools.state import (
    SKIP_DIRS as SKIP_DIRS,
)
from code_tools.state import (
    TEST_TIMEOUT as TEST_TIMEOUT,
)
from code_tools.state import (
    TEST_WORDS as TEST_WORDS,
)
from code_tools.state import (
    _approved as _approved,
)
from code_tools.state import (
    _baseline as _baseline,
)
from code_tools.state import (
    _clip_middle as _clip_middle,
)
from code_tools.state import (
    _edits_allowed as _edits_allowed,
)
from code_tools.state import (
    _git_has_trailers as _git_has_trailers,
)
from code_tools.state import (
    _is_git as _is_git,
)
from code_tools.state import (
    _json as _json,
)
from code_tools.state import (
    _passed_related as _passed_related,
)
from code_tools.state import (
    _plans as _plans,
)
from code_tools.state import (
    _processes as _processes,
)
from code_tools.state import (
    _progress as _progress,
)
from code_tools.state import (
    _read as _read,
)
from code_tools.state import (
    _rel as _rel,
)
from code_tools.state import (
    _resolve as _resolve,
)
from code_tools.state import (
    _results as _results,
)
from code_tools.state import (
    _rex_panes as _rex_panes,
)
from code_tools.state import (
    _run as _run,
)
from code_tools.state import (
    _secrets_allowed as _secrets_allowed,
)
from code_tools.state import (
    _static_results as _static_results,
)
from code_tools.state import (
    _step_log as _step_log,
)
from code_tools.state import (
    _stop_flag as _stop_flag,
)
from code_tools.state import (
    _targeted_results as _targeted_results,
)
from code_tools.state import (
    _todos as _todos,
)
from code_tools.state import (
    _trailers as _trailers,
)
from code_tools.state import (
    _tree_state as _tree_state,
)
from code_tools.state import (
    _var as _var,
)
from code_tools.state import (
    run_process as run_process,
)
from code_tools.state import (
    sandboxed as sandboxed,
)
from code_tools.state import (
    with_coauthor as with_coauthor,
)
from code_tools.state import (
    workspace as workspace,
)
from code_tools.stopping import (
    _step_stopped as _step_stopped,
)
from code_tools.told import (
    rounds as rounds,
)
from code_tools.update import (
    update_branch as update_branch,
)
from code_tools.web import (
    WEB_BYTES as WEB_BYTES,
)
from code_tools.web import (
    WEB_CHARS as WEB_CHARS,
)
from code_tools.web import (
    _parse_search_results as _parse_search_results,
)
from code_tools.web import (
    _public_host as _public_host,
)
from code_tools.web import (
    page_text as page_text,
)
from code_tools.web import (
    web_fetch as web_fetch,
)
from code_tools.web import (
    web_search as web_search,
)
