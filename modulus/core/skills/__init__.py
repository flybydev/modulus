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
    _HTML_COMMENT_RE as _HTML_COMMENT_RE,
)
from modulus.core.skills.audit import (
    _INVISIBLE_CHARS as _INVISIBLE_CHARS,
)
from modulus.core.skills.audit import (
    _MAX_AUDIT_BYTES as _MAX_AUDIT_BYTES,
)
from modulus.core.skills.audit import (
    _SUSPICIOUS_COMMENT_RE as _SUSPICIOUS_COMMENT_RE,
)
from modulus.core.skills.audit import (
    _TEXT_RULES as _TEXT_RULES,
)
from modulus.core.skills.audit import (
    SecurityFinding,
    SkillAudit,
    audit_skill,
)
from modulus.core.skills.audit import (
    _has_invisible_unicode as _has_invisible_unicode,
)
from modulus.core.skills.audit import (
    _scan_text as _scan_text,
)
from modulus.core.skills.audit import (
    _symlink_escapes as _symlink_escapes,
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
    available,
    expand,
    load_skill_tool,
    read_skill,
    scan,
    search_path,
)
from modulus.core.skills.loader import (
    _cache as _cache,
)
from modulus.core.skills.loader import (
    _frontmatter as _frontmatter,
)
from modulus.core.skills.loader import (
    _simple_yaml as _simple_yaml,
)
from modulus.core.skills.registry import (
    _IGNORE_DIRS as _IGNORE_DIRS,
)
from modulus.core.skills.registry import (
    SCRIPT_EXTENSIONS,
    SOURCE_FILE,
    FetchedSkill,
    FetchResult,
    fetch_skills,
    install_skill,
    list_installed_skills,
    parse_source,
    read_source,
    remove_skill,
    update_skill,
)
from modulus.core.skills.registry import (
    _discover_skills as _discover_skills,
)
from modulus.core.skills.registry import (
    _find_scripts as _find_scripts,
)
from modulus.core.skills.registry import (
    _git_head as _git_head,
)
from modulus.core.skills.registry import (
    _inspect_marketplace as _inspect_marketplace,
)
from modulus.core.skills.registry import (
    _is_script as _is_script,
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
