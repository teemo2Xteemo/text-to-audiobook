#!/usr/bin/env python3
"""Offline checks for project hooks. Run: python3 .cursor/hooks/selftest.py"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / ".cursor" / "hooks"
sys.path.insert(0, str(HOOKS))
import lib  # noqa: E402


def run(script: str, payload: dict) -> dict:
    proc = subprocess.run(
        ["python3", str(HOOKS / script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=ROOT,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError((script, proc.returncode, proc.stderr, proc.stdout))
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def run_claude(script: str, payload: dict) -> dict:
    """Run a Claude Code adapter from .claude/hooks/ the way Claude Code does."""
    proc = subprocess.run(
        ["python3", str(ROOT / ".claude" / "hooks" / script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=ROOT,
        env={**os.environ, "CLAUDE_PROJECT_DIR": str(ROOT)},
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError((script, proc.returncode, proc.stderr, proc.stdout))
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def check_claude_hooks() -> None:
    def bash(command: str) -> dict:
        return run_claude(
            "pre_bash.py",
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command},
            },
        )

    out = bash("git push --force origin main")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny", out

    out = bash("sh -c 'ffmpeg -i /tmp/a.mp3 out.mp3'")
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask", out

    # allow must stay silent so Claude Code's own permission rules still apply
    assert bash('pytest -m "not integration"') == {}
    assert run_claude("pre_bash.py", {}) == {}
    assert run_claude("pre_bash.py", {"tool_input": "not-a-dict"}) == {}

    with tempfile.TemporaryDirectory(dir=ROOT / "backend" / "app" / "domain") as tmp:
        bad = Path(tmp) / "leak.py"
        bad.write_text("from edge_tts import Communicate\n", encoding="utf-8")
        out = run_claude(
            "post_edit.py",
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "Write",
                "tool_input": {"file_path": str(bad)},
            },
        )
        context = out["hookSpecificOutput"]["additionalContext"]
        assert "vendor_import_in_domain" in context, out

        good = Path(tmp) / "ok.py"
        good.write_text("class JobStatus:\n    QUEUED = 'queued'\n", encoding="utf-8")
        assert run_claude("post_edit.py", {"tool_input": {"file_path": str(good)}}) == {}

    # files outside the project (scratch) are neither formatted nor scanned
    with tempfile.TemporaryDirectory() as tmp:
        outside = Path(tmp) / "x.py"
        source = "from edge_tts import Communicate\nx=( 1, )\n"
        outside.write_text(source, encoding="utf-8")
        assert run_claude("post_edit.py", {"tool_input": {"file_path": str(outside)}}) == {}
        assert outside.read_text(encoding="utf-8") == source

    assert run_claude("post_edit.py", {"tool_input": {"file_path": "/nonexistent.py"}}) == {}


def check_force_push() -> None:
    """Deny real force-pushes; allow commands that only mention one as text."""
    from before_shell import classify

    force = "git push --force"
    deny = [
        force + " origin main",
        "git push -f origin main",
        "git push -uf origin x",
        "git push --force-with-lease origin x",
        "git push origin +main",
        "cd repo && " + force,
        "echo hi; " + force,
        "echo hi\n" + force,
        "true || " + force,
        "git -C /repo push --force",
        "git -c core.x=1 push -f",
        "sudo GIT_TRACE=1 " + force,
        "/usr/bin/git push --force",
        "( " + force + " )",
        "bash -c '" + force + "'",
        'bash -lc "' + force + '"',
        "eval '" + force + "'",
        'echo "$(' + force + ')"',
        "echo `" + force + "`",
        "bash <<'EOF'\n" + force + "\nEOF",
        "echo 'unclosed; " + force,  # cannot tokenize: falls back to the text match
    ]
    allow = [
        "git push -u origin feat",
        "git push origin main",
        "git push origin HEAD:refs/heads/x",
        "git fetch -f origin",
        "echo '" + force + "'",
        "grep -n '" + force + "' file",
        "git commit -m 'block " + force + "'",
        'gh api x -f body="run ' + force + '"',
        "cat > f.md <<'EOF'\nrun `" + force + "`\n" + force + "\nEOF\ngh api x -F body=@f.md",
    ]
    for command in deny:
        assert classify(command)[0] == "deny", command
    for command in allow:
        assert classify(command)[0] == "allow", command


def main() -> int:
    out = run(
        "session_start.py",
        {"session_id": "x", "is_background_agent": False, "composer_mode": "agent"},
    )
    assert "additional_context" in out
    assert "job_id" in out["additional_context"]

    out = run(
        "before_shell.py",
        {"command": "git push --force origin main", "cwd": str(ROOT), "sandbox": False},
    )
    assert out["permission"] == "deny", out

    out = run(
        "before_shell.py",
        {"command": 'pytest -m "not integration"', "cwd": str(ROOT), "sandbox": False},
    )
    assert out["permission"] == "allow", out

    out = run(
        "before_shell.py",
        {
            "command": "sh -c 'ffmpeg -i /tmp/a.mp3 out.mp3'",
            "cwd": str(ROOT),
            "sandbox": False,
        },
    )
    assert out["permission"] == "ask", out

    out = run("after_file_edit.py", {"file_path": str(ROOT / "README.md"), "edits": []})
    assert out == {}

    bad_import = "from edge_tts import Communicate\n"
    findings = lib.scan_text("backend/app/domain/pipeline.py", bad_import)
    assert any(f.rule == "vendor_import_in_domain" for f in findings), findings

    torch_import = "import torch\n"
    findings = lib.scan_text("backend/app/application/pipeline/translate.py", torch_import)
    assert any(f.rule == "vendor_import_in_domain" for f in findings), findings

    findings = lib.scan_text("backend/app/providers/tts/edge.py", bad_import)
    assert not any(f.rule == "vendor_import_in_domain" for f in findings), findings

    findings = lib.scan_text(
        "frontend/src/App.tsx",
        'const VOICE = "vi-VN-NamMinhNeural";\n',
    )
    assert any(f.rule == "hardcoded_voice_id" for f in findings), findings

    findings = lib.scan_text(
        "docs/adr/0008-edge-tts-mvp-provider.md",
        'voice = "vi-VN-NamMinhNeural"\nfrom edge_tts import Communicate\n',
    )
    assert findings == [], findings

    findings = lib.scan_secrets('api_key = "sk-live-abcdefghijklmnopqrstuvwxyz0123"\n')
    assert findings, findings

    out = run(
        "post_tool_use.py",
        {
            "tool_name": "Write",
            "tool_input": {
                "path": str(ROOT / "backend/app/domain/jobs.py"),
                "contents": bad_import,
            },
            "workspace_roots": [str(ROOT)],
        },
    )
    assert "additional_context" in out
    assert "vendor_import_in_domain" in out["additional_context"], out

    out = run(
        "post_tool_use.py",
        {
            "tool_name": "write_file",
            "tool_input": {
                "Path": str(ROOT / "backend/app/domain/jobs.py"),
                "Content": bad_import,
            },
            "workspace_roots": [str(ROOT)],
        },
    )
    assert "additional_context" in out
    assert "vendor_import_in_domain" in out["additional_context"], out

    out = run(
        "post_tool_use.py",
        {
            "tool_name": "Write",
            "tool_input": {
                "path": str(ROOT / "backend/app/domain/jobs.py"),
                "contents": "class JobStatus:\n    QUEUED = 'queued'\n",
            },
            "workspace_roots": [str(ROOT)],
        },
    )
    assert out == {}, out

    unsafe = 'subprocess.run("ffmpeg -i " + path, shell=True)\n'
    findings = lib.scan_unsafe_code(unsafe)
    assert any(f.rule == "shell_true" for f in findings), findings

    check_force_push()
    check_claude_hooks()

    print("all hook checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
