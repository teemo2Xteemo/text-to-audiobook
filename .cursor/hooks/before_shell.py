#!/usr/bin/env python3
"""beforeShellExecution: block unsafe shell, FFmpeg interpolation, and force-push."""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import emit, load_stdin  # noqa: E402

FORCE_PUSH_MESSAGE = (
    "Force-push is blocked by project hooks. Ask the user explicitly if it is required."
)
# Used only when the command cannot be tokenized (e.g. an unclosed quote): the old
# text match, which may over-block but never under-blocks.
FORCE_PUSH_FALLBACK = re.compile(r"\bgit\s+push\b.*(?:--force\b|\s-f\b)")

PUNCTUATION = ";&|()<>\n"
SHELLS = {"sh", "bash", "zsh", "dash", "ssh"}
COMMAND_PREFIXES = {"sudo", "env", "command", "time", "nohup", "exec", "xargs"}
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SUBSTITUTION = re.compile(r"\$\(|`")
SINGLE_QUOTED = re.compile(r"'[^']*'")
BACKTICK_OR_DOLLAR_PAREN = re.compile(r"`([^`]*)`|\$\(([^()]*)\)")
HEREDOC = re.compile(
    r"^(?P<head>[^\n]*?)<<-?[ \t]*(?P<q>['\"]?)(?P<tag>[A-Za-z_][A-Za-z0-9_]*)(?P=q)"
    r"(?P<rest>[^\n]*)\n(?P<body>.*?)^[ \t]*(?P=tag)[ \t]*$",
    re.DOTALL | re.MULTILINE,
)

DENY: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\brm\s+(-rf|-fr)\s+/\s*$"),
        "Refusing recursive delete of /.",
    ),
)

ASK: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"""(sh\s+-c|bash\s+-c|zsh\s+-c).*\bffmpeg\b""", re.I),
        "ffmpeg via sh -c can interpolate untrusted paths. Prefer subprocess argv lists.",
    ),
    (
        re.compile(r"""ffmpeg[^;\n]*[`$]"""),
        "ffmpeg command appears to expand shell values. "
        "Confirm paths are job-scoped, not user-interpolated.",
    ),
    (
        re.compile(r"""\becho\s+\$\{?(OPENAI|ELEVEN|AZURE|API|SECRET|TOKEN)""", re.I),
        "This may print a secret. Confirm it is necessary.",
    ),
)


def _program(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _expand_heredocs(command: str) -> str:
    """A heredoc body is data, unless it is fed to a shell: then its lines are commands."""

    def replace(match: re.Match[str]) -> str:
        head = match.group("head") + match.group("rest")
        if any(_program(word) in SHELLS for word in head.split()):
            return f"{head}\n{match.group('body')}"
        return f"{head}\n"

    return HEREDOC.sub(replace, command)


def _simple_commands(command: str) -> list[list[str]]:
    """Split a command line into simple commands (word lists), respecting quotes."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace = " \t\r"  # "\n" separates commands, like ";"
    lexer.whitespace_split = True
    commands: list[list[str]] = [[]]
    for token in lexer:
        if token and set(token) <= set(PUNCTUATION):
            commands.append([])
        else:
            commands[-1].append(token)
    return [words for words in commands if words]


def _argv(words: list[str]) -> list[str]:
    """Skip env assignments and wrappers like `sudo` to reach the real program."""
    i = 0
    while i < len(words) and (ASSIGNMENT.match(words[i]) or words[i] in COMMAND_PREFIXES):
        i += 1
    return words[i:]


def _git_push_is_forced(argv: list[str]) -> bool:
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        i += 2 if argv[i] in GIT_OPTIONS_WITH_VALUE else 1
    if i >= len(argv) or argv[i] != "push":
        return False
    for arg in argv[i + 1 :]:
        if arg.startswith("--force"):  # --force, --force-with-lease, --force-if-includes
            return True
        if arg.startswith("-") and not arg.startswith("--") and "f" in arg[1:]:
            return True  # -f, -uf, ...
        if arg.startswith("+") and len(arg) > 1:
            return True  # +refspec force-updates that ref
    return False


def _is_force_push(command: str, depth: int = 0) -> bool:
    if depth > 3:
        return False
    expanded = _expand_heredocs(command)
    try:
        commands = _simple_commands(expanded)
    except ValueError:
        return bool(FORCE_PUSH_FALLBACK.search(command))

    # Unquoted `...` / $(...) split into several words, so check them on the raw text.
    # Single-quoted text is literal in the shell, so drop it first.
    unquoted = SINGLE_QUOTED.sub("''", expanded)
    for inner in BACKTICK_OR_DOLLAR_PAREN.findall(unquoted):
        if _is_force_push("".join(inner), depth + 1):
            return True

    for words in commands:
        # $(...) and backticks run even inside double quotes: check what follows them.
        for word in words:
            for match in SUBSTITUTION.finditer(word):
                if _is_force_push(word[match.end() :].rstrip(")`"), depth + 1):
                    return True
        argv = _argv(words)
        if not argv:
            continue
        program = _program(argv[0])
        if program == "git" and _git_push_is_forced(argv):
            return True
        if program == "eval" and _is_force_push(" ".join(argv[1:]), depth + 1):
            return True
        if program in SHELLS:
            for i, flag in enumerate(argv[1:-1], start=1):
                if flag.startswith("-") and "c" in flag[1:]:
                    if _is_force_push(argv[i + 1], depth + 1):
                        return True
                    break
    return False


def classify(command: str) -> tuple[str, str]:
    """Return (permission, message) for a shell command: allow, ask, or deny.

    Shared by the Cursor hook below and the Claude Code adapter in .claude/hooks/.
    """
    if not command.strip():
        return "allow", ""
    if _is_force_push(command):
        return "deny", FORCE_PUSH_MESSAGE
    for pattern, message in DENY:
        if pattern.search(command):
            return "deny", message
    for pattern, message in ASK:
        if pattern.search(command):
            return "ask", message
    return "allow", ""


def main() -> int:
    payload = load_stdin()
    permission, message = classify(str(payload.get("command") or ""))
    if permission == "allow":
        emit({"permission": "allow"})
        return 0
    emit({"permission": permission, "user_message": message, "agent_message": message})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
