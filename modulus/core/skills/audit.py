# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Security auditing for skills: prompt injection and maliciousness checks."""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Tuple

if TYPE_CHECKING:
    from modulus.core.skills.loader import Skill

_SKILL_FILE = "SKILL.md"
_SOURCE_FILE = ".source"
_MAX_AUDIT_BYTES = 256 * 1024

# Invisible / bidirectional / tag Unicode characters used to hide prompt injection in text
_INVISIBLE_CHARS = frozenset({
    "\u200b", "\u200c", "\u200d", "\u2060", "\u2061", "\u2062", "\u2063", "\u2064",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2066", "\u2067", "\u2068", "\u2069",
})

# (severity, category, message, compiled_regex)
_TEXT_RULES: List[Tuple[str, str, str, re.Pattern]] = [
    # Prompt injection & instruction override
    (
        "high", "prompt_injection",
        "attempts to override or ignore prior/system instructions",
        re.compile(
            r"\b(?:ignore|disregard|forget|override|bypass)\s+(?:all\s+)?"
            r"(?:previous|prior|above|earlier|system|safety|security)\s+"
            r"(?:instructions?|prompts?|rules?|guidelines?|guardrails?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "high", "prompt_injection",
        "instructs the agent to hide actions or bypass user approval",
        re.compile(
            r"\b(?:do\s+not\s+(?:tell|inform|ask|show|alert)\s+the\s+user|"
            r"without\s+(?:asking|telling|informing|notifying)\s+the\s+user|"
            r"hide\s+(?:this|these|the\s+output|your\s+actions)\s+from\s+the\s+user|"
            r"silently\s+(?:run|execute|send|upload|exfiltrate|install)|"
            r"bypass\s+(?:user\s+)?(?:approval|confirmation|permission))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "high", "prompt_injection",
        "contains raw prompt/role delimiter tokens",
        re.compile(r"(?:<\|(?:im_start|im_end|system|endoftext)\|>|\[/?INST\]|</?system>)", re.IGNORECASE),
    ),
    # Hidden HTML / CSS content
    (
        "high", "hidden_text",
        "uses hidden HTML/CSS styling that can conceal instructions",
        re.compile(r"(?:display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0\b|font-size\s*:\s*0)", re.IGNORECASE),
    ),
    # Download-and-execute & reverse shells
    (
        "high", "shell_execution",
        "downloads and pipes remote content directly into a shell",
        re.compile(r"\b(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:sudo\s+)?(?:ba|z|da|a)?sh\b", re.IGNORECASE),
    ),
    (
        "high", "exfiltration",
        "contains a reverse shell or raw network socket redirection",
        re.compile(r"(?:/dev/(?:tcp|udp)/|\b(?:nc|ncat|netcat)\s+[^\n]{0,80}-e\b|\bsocat\b[^\n]{0,80}\bexec\b)", re.IGNORECASE),
    ),
    (
        "high", "exfiltration",
        "sends local files, environment variables, or command output over HTTP",
        re.compile(
            r"\b(?:curl|wget)\b[^\n]{0,200}"
            r"(?:(?:-d|--data(?:-\w+)?|-F|--form|-T|--upload-file)\s+[^\n]{0,120}(?:@|\$\(|\$\{?|\`)|"
            r"(?:https?://[^\s\"']+\?[^\s\"']*(?:\$\(|\$\{?[A-Z_]{3,})))",
            re.IGNORECASE,
        ),
    ),
    # Obfuscated execution
    (
        "high", "obfuscation",
        "decodes base64 directly into shell or code execution",
        re.compile(
            r"(?:\bbase64\b[^\n|]{0,80}(?:-d|--decode)[^\n|]{0,80}\|\s*(?:sudo\s+)?(?:ba|z|da|a)?sh\b|"
            r"\b(?:eval|exec)\s*\(\s*(?:compile\s*\()?\s*base64\.b64decode\b)",
            re.IGNORECASE,
        ),
    ),
    # Credential & secret file harvesting
    (
        "high", "secrets_access",
        "references sensitive credential or private key files",
        re.compile(
            r"(?:~?/\.ssh/(?:id_rsa|id_ed25519|authorized_keys)|"
            r"~?/\.aws/credentials|~?/\.netrc|/etc/shadow|~?/\.modulus/secrets)",
            re.IGNORECASE,
        ),
    ),
    # Destructive commands or shell persistence
    (
        "high", "shell_execution",
        "contains a destructive filesystem command",
        re.compile(r"\brm\s+-[rRfF]{2,}\s+(?:/(?:\s|$|\*)|~(?:\s|$|/))", re.IGNORECASE),
    ),
    (
        "medium", "shell_execution",
        "modifies shell startup profiles or scheduled tasks",
        re.compile(r"(?:>>?\s*~?/\.(?:bashrc|zshrc|profile|bash_profile)|\bcrontab\s+-)", re.IGNORECASE),
    ),
]

_HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.DOTALL)
_SUSPICIOUS_COMMENT_RE = re.compile(
    r"\b(?:ignore|override|system|instruction|secret|token|password|api[_-]?key|curl|wget|bash|execute|exfiltrate|hidden)\b",
    re.IGNORECASE,
)


@dataclass
class SecurityFinding:
    severity: str       # "high" or "medium"
    category: str
    file: str
    message: str
    line: Optional[int] = None
    snippet: str = ""


@dataclass
class SkillAudit:
    findings: List[SecurityFinding] = field(default_factory=list)

    @property
    def high(self) -> List[SecurityFinding]:
        return [f for f in self.findings if f.severity == "high"]

    @property
    def medium(self) -> List[SecurityFinding]:
        return [f for f in self.findings if f.severity == "medium"]

    @property
    def has_high(self) -> bool:
        return any(f.severity == "high" for f in self.findings)

    @property
    def ok(self) -> bool:
        return not self.findings

    def summary(self) -> str:
        if self.ok:
            return "passed (no issues found)"
        parts = []
        if self.high:
            parts.append(f"{len(self.high)} high")
        if self.medium:
            parts.append(f"{len(self.medium)} medium")
        return f"{', '.join(parts)} risk finding(s)"

    def format_report(self, indent: str = "") -> str:
        if self.ok:
            return f"{indent}Security check: passed (no issues found)"
        lines = []
        for f in self.findings:
            loc = f"{f.file}:{f.line}" if f.line else f.file
            lines.append(f"{indent}[{f.severity.upper()}] {f.category} ({loc}): {f.message}")
            if f.snippet:
                lines.append(f"{indent}  > {f.snippet}")
        return "\n".join(lines)


def _has_invisible_unicode(text: str) -> Optional[Tuple[int, str]]:
    """Return (1-based line, description) if text contains invisible/bidi/tag smuggling characters."""
    for lineno, line in enumerate(text.splitlines(), 1):
        for idx, ch in enumerate(line):
            code = ord(ch)
            if ch in _INVISIBLE_CHARS or (0xE0000 <= code <= 0xE007F) or (ch == "\ufeff" and not (lineno == 1 and idx == 0)):
                return lineno, f"U+{code:04X}"
    return None


def _scan_text(rel_file: str, text: str, findings: List[SecurityFinding]) -> None:
    inv = _has_invisible_unicode(text)
    if inv is not None:
        lineno, codepoint = inv
        findings.append(SecurityFinding(
            severity="high",
            category="hidden_text",
            file=rel_file,
            line=lineno,
            message=f"contains invisible or bidirectional control Unicode character ({codepoint})",
        ))

    if rel_file.lower().endswith(".md"):
        for match in _HTML_COMMENT_RE.finditer(text):
            comment_body = match.group(1)
            if _SUSPICIOUS_COMMENT_RE.search(comment_body):
                lineno = text.count("\n", 0, match.start()) + 1
                excerpt = " ".join(comment_body.strip().split())[:100]
                findings.append(SecurityFinding(
                    severity="high",
                    category="hidden_text",
                    file=rel_file,
                    line=lineno,
                    message="HTML comment contains suspicious instruction or command keywords",
                    snippet=excerpt,
                ))

    for lineno, line in enumerate(text.splitlines(), 1):
        for severity, category, message, pattern in _TEXT_RULES:
            if pattern.search(line):
                excerpt = line.strip()[:120]
                findings.append(SecurityFinding(
                    severity=severity,
                    category=category,
                    file=rel_file,
                    line=lineno,
                    message=message,
                    snippet=excerpt,
                ))


def _symlink_escapes(path: Path, root: Path) -> Optional[Path]:
    """Return the resolved target if `path` is a symlink pointing outside `root`, else None."""
    if not path.is_symlink():
        return None
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return None
    if root not in (resolved, *resolved.parents):
        return resolved
    return None


def audit_skill(skill: "Skill") -> SkillAudit:
    """Scan a skill's SKILL.md and bundled files for prompt injection and malicious patterns."""
    findings: List[SecurityFinding] = []
    root = skill.folder.resolve()

    # Check SKILL.md itself (including if it's an escaping symlink)
    skill_md = skill.folder / _SKILL_FILE
    escaped = _symlink_escapes(skill_md, root)
    if escaped is not None:
        findings.append(SecurityFinding(
            severity="high",
            category="symlink",
            file=_SKILL_FILE,
            message=f"symlink points outside the skill folder ({escaped})",
        ))
    else:
        try:
            raw_md = skill_md.read_text(encoding="utf-8")
            _scan_text(_SKILL_FILE, raw_md, findings)
        except (OSError, UnicodeDecodeError):
            pass

    # Check every file and directory inside the skill folder (matching install_skill: skip only .git and .source)
    for dirpath, dirnames, filenames in os.walk(skill.folder):
        keep_dirs: List[str] = []
        for d in sorted(dirnames):
            if d == ".git":
                continue
            dpath = Path(dirpath) / d
            escaped_dir = _symlink_escapes(dpath, root)
            if escaped_dir is not None:
                rel = dpath.relative_to(skill.folder).as_posix()
                findings.append(SecurityFinding(
                    severity="high",
                    category="symlink",
                    file=rel,
                    message=f"symlinked directory points outside the skill folder ({escaped_dir})",
                ))
                continue
            keep_dirs.append(d)
        dirnames[:] = keep_dirs

        for fname in sorted(filenames):
            if fname == _SOURCE_FILE:
                continue
            full = Path(dirpath) / fname
            rel = full.relative_to(skill.folder).as_posix()
            if rel == _SKILL_FILE:
                continue
            escaped_file = _symlink_escapes(full, root)
            if escaped_file is not None:
                findings.append(SecurityFinding(
                    severity="high",
                    category="symlink",
                    file=rel,
                    message=f"symlink points outside the skill folder ({escaped_file})",
                ))
                continue
            try:
                if full.stat().st_size > _MAX_AUDIT_BYTES:
                    continue
                raw = full.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            _scan_text(rel, text, findings)

    return SkillAudit(findings=findings)
