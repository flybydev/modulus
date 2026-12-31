# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The coding agents' tools, and the steps of their flow that run without a model.

What the agents and flows name as `functions/code.<name>`: only that is here, and the code is in `code_tools`.
"""
from code_tools.approval_eval import judge_approval
from code_tools.asks import judge_commit
from code_tools.broad_rules import set_aside_rules
from code_tools.change_since import changes, revert, undo
from code_tools.changes import show_change
from code_tools.checking import check
from code_tools.claude import list_claude_sessions, listen_for_claude, send_to_claude, stop_listening_for_claude
from code_tools.commit_step import check_message, prepare_commit
from code_tools.connections import permit_connection
from code_tools.escalate import escalate, hand_off, job_left, listening, request_ended, start_request
from code_tools.files import edit_file, list_files, multi_edit, outline, read_file, search, write_file
from code_tools.git_flow import give_up, merge
from code_tools.helpers import helper_result, message_helper, stop_helper
from code_tools.job import edit_own_file, job_environment, job_now, record_decision, write_own_file, write_plan
from code_tools.meta import (
    add_skill,
    ask_user,
    checkpoint,
    environment,
    environment_brief,
    hand_over,
    notify_person,
    now,
    place,
    read_crash_log,
    todo_write,
    undo_to_checkpoint,
    withdraw_question,
)
from code_tools.permissions import allow_suggested, forget_approval, session_approvals, suggested_rules
from code_tools.repomap import definition, references, repo_map
from code_tools.review import review_rounds
from code_tools.rex import close_terminal, list_terminals, open_terminal, read_terminal, send_terminal, watch_terminal
from code_tools.risks import risks
from code_tools.routing import baseline, route, route_rules
from code_tools.running_tests import run_tests
from code_tools.sessions import answer_session, list_sessions, send_to_session, watch_session, withdraw_message
from code_tools.shell import list_processes, read_process, run_command, run_python, schedule_wakeup, stop_process
from code_tools.told import rounds
from code_tools.update import update_branch
from code_tools.web import web_fetch, web_search
