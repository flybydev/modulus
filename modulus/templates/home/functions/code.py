# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The coding agents' tools, and the steps of their flow that run without a model.

What the agents and flows name as `functions/code.<name>`: only that is here, and the code is in `code_tools`.
"""
from code_tools.adding_skills import add_skill
from code_tools.approvals.approval_eval import judge_approval
from code_tools.approvals.ask_rules import propose_ask_rule, rules_note
from code_tools.approvals.connections import permit_connection
from code_tools.approvals.rule_commands import allow_suggested, forget_approval, session_approvals, suggested_rules
from code_tools.background_helpers import helper_result, message_helper, stop_helper
from code_tools.checks.check_step import check
from code_tools.checks.review import review_rounds
from code_tools.checks.risks import risks
from code_tools.checks.running_tests import run_tests
from code_tools.coordination.claude_sessions import (
    list_claude_sessions,
    listen_for_claude,
    send_to_claude,
    stop_listening_for_claude,
)
from code_tools.coordination.escalate import escalate, hand_off, job_left, listening, request_ended, start_request
from code_tools.coordination.job import (
    current_plan,
    edit_own_file,
    job_environment,
    job_now,
    record_decision,
    write_own_file,
    write_plan,
)
from code_tools.coordination.rex import (
    close_terminal,
    list_terminals,
    open_terminal,
    read_terminal,
    send_terminal,
    watch_terminal,
)
from code_tools.coordination.sending import send_to_session, withdraw_message
from code_tools.coordination.sessions import answer_session, list_sessions, watch_session
from code_tools.editing.files import edit_file, list_files, multi_edit, outline, read_file, search, write_file
from code_tools.editing.symbols import definition, references
from code_tools.environment import environment, environment_brief, now, place
from code_tools.git.change_report import rounds
from code_tools.git.change_since import changes, revert, undo
from code_tools.git.commit_intent import judge_commit
from code_tools.git.commit_step import check_message, prepare_commit
from code_tools.git.give_up import give_up
from code_tools.git.merge_step import merge
from code_tools.git.show_change import show_change
from code_tools.git.update_branch import update_branch
from code_tools.routing import baseline, route, route_rules
from code_tools.session_tools import (
    ask_user,
    checkpoint,
    hand_over,
    notify_person,
    read_crash_log,
    undo_to_checkpoint,
    withdraw_question,
)
from code_tools.shell.commands import (
    list_processes,
    read_process,
    run_command,
    run_python,
    schedule_wakeup,
    stop_process,
)
from code_tools.todos import todo_write
from code_tools.web import web_fetch, web_search
