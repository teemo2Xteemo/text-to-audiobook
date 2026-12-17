#!/usr/bin/env python3
"""Claude Code PostToolUse(Write|Edit|MultiEdit|NotebookEdit): format, then scan.

Reuses the Cursor hooks: `format_file` from after_file_edit.py (ruff / prettier when
installed) and `scan_text` from lib.py (secrets, unsafe subprocess, architecture leaks).
Findings go back to Claude as additional context; the file is never rewritten by the scan.
Fails open: any internal error is reported on stderr and ignored.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".cursor" / "hooks"))


def _edited_path(tool_input: object) -> Path | None:
    if not isinstance(tool_input, dict):
        return None
    for key in ("file_path", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return Path(value)
    return None


def main() -> int:
    try:
        from after_file_edit import format_file
        from lib import emit, format_context, load_stdin, repo_relative, scan_text

        payload = load_stdin()
        path = _edited_path(payload.get("tool_input"))
        if path is None or not path.is_file():
            return 0

        format_file(path)

        project = os.environ.get("CLAUDE_PROJECT_DIR") or str(ROOT)
        rel = repo_relative(str(path), [project])
        if rel.startswith("/"):  # outside the project (scratch files): not our policy
            return 0
        text = path.read_text(encoding="utf-8", errors="replace")
        findings = scan_text(rel, text)
        if findings:
            emit(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "additionalContext": format_context(rel, findings),
                    }
                }
            )
    except Exception as exc:  # noqa: BLE001 - a hook bug must not block the session
        print(f"post_edit hook error (ignored): {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
