#!/usr/bin/env python3
"""Claude Code PreToolUse(Bash): reuse the Cursor shell policy (.cursor/hooks/before_shell.py).

Emits a decision only for `deny` and `ask`. For `allow` it emits nothing, so Claude Code's
own permission rules still apply: a hook `allow` would skip them.
Fails open: any internal error lets the command through to the normal permission flow.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".cursor" / "hooks"))


def main() -> int:
    try:
        from before_shell import classify
        from lib import emit, load_stdin

        payload = load_stdin()
        tool_input = payload.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(command, str):
            return 0
        permission, message = classify(command)
        if permission == "allow":
            return 0
        emit(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": permission,
                    "permissionDecisionReason": message,
                }
            }
        )
    except Exception as exc:  # noqa: BLE001 - a hook bug must not block the session
        print(f"pre_bash hook error (ignored): {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
