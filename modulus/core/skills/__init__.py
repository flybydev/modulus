# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Skills: instructions an agent loads only when a task needs them.

A skill is a folder with a SKILL.md in it (the Agent Skills format, so skills written for other tools
work here too): YAML frontmatter with a `name` and a `description`, then the instructions in Markdown.
The folder can hold more files (reference material, scripts) that the instructions point to.

    skills/release/SKILL.md
    ---
    name: release
    description: Cut a release: bump the version, update the changelog, tag. Use when asked to release.
    ---
    1. Run `python {skill_dir}/bump.py` ...

An agent with `skills` set sees only each skill's name and description, in its system prompt (which
stays the same from one request to the next), and a load_skill tool that returns a skill's
instructions when it decides it needs them. Extra files are read with its other tools.

Skills are found in the home project's skills/ (every project), the project's own skills/, and the
folders an agent's `skill_dirs` names, in that order: a skill of the same name found later wins.
`@cwd` in a skill_dirs entry is the folder the command was started in (the repository the coder
works on). Folders are read again when a SKILL.md changes, so edits take effect on the next request.
"""
from modulus.core.skills.audit import (
    _HTML_COMMENT_RE,
    _INVISIBLE_CHARS,
    _MAX_AUDIT_BYTES,
    _SUSPICIOUS_COMMENT_RE,
    _TEXT_RULES,
    SecurityFinding,
    SkillAudit,
    _has_invisible_unicode,
    _scan_text,
    _symlink_escapes,
    audit_skill,
)
from modulus.core.skills.loader import (
    MAX_DESCRIPTION,
    MAX_NAME,
    NAME_PATTERN,
    SKILL_FILE,
    TOOL_NAME,
    Skill,
    SkillError,
    SkillSet,
    _cache,
    _frontmatter,
    _simple_yaml,
    available,
    expand,
    load_skill_tool,
    read_skill,
    scan,
    search_path,
)
from modulus.core.skills.registry import (
    SCRIPT_EXTENSIONS,
    SOURCE_FILE,
    FetchedSkill,
    FetchResult,
    _IGNORE_DIRS,
    _discover_skills,
    _find_scripts,
    _git_head,
    _inspect_marketplace,
    _is_script,
    fetch_skills,
    install_skill,
    list_installed_skills,
    parse_source,
    read_source,
    remove_skill,
    update_skill,
)

__all__ = [
    "MAX_DESCRIPTION",
    "MAX_NAME",
    "NAME_PATTERN",
    "SCRIPT_EXTENSIONS",
    "SKILL_FILE",
    "SOURCE_FILE",
    "TOOL_NAME",
    "FetchResult",
    "FetchedSkill",
    "SecurityFinding",
    "Skill",
    "SkillAudit",
    "SkillError",
    "SkillSet",
    "audit_skill",
    "available",
    "expand",
    "fetch_skills",
    "install_skill",
    "list_installed_skills",
    "load_skill_tool",
    "parse_source",
    "read_skill",
    "read_source",
    "remove_skill",
    "scan",
    "search_path",
    "update_skill",
]
