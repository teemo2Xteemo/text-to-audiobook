#!/usr/bin/env python3
"""Generate Claude Code rules (.claude/rules/*.md) from Cursor rules (.cursor/rules/*.mdc).

`.cursor/rules/` is the single source of truth. Claude Code reads `.claude/rules/`
with a different frontmatter (`paths:` instead of `globs:` / `alwaysApply:`), so this
script translates each rule and writes a generated copy.

    python3 .github/scripts/sync_claude_rules.py          # write
    python3 .github/scripts/sync_claude_rules.py --check  # fail if out of date (CI)

Stdlib only, deterministic, no network.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE_DIR = ROOT / ".cursor" / "rules"
TARGET_DIR = ROOT / ".claude" / "rules"
MARKER = "GENERATED from .cursor/rules/"


@dataclass(frozen=True)
class CursorRule:
    name: str
    always_apply: bool
    globs: tuple[str, ...]
    body: str


def split_globs(value: str) -> tuple[str, ...]:
    """Split a Cursor `globs` value on commas that are not inside `{...}`."""
    value = value.strip().strip("\"'")
    parts: list[str] = []
    depth = 0
    current = ""
    for char in value:
        if char == "{":
            depth += 1
        elif char == "}":
            depth = max(depth - 1, 0)
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
            continue
        current += char
    parts.append(current)
    return tuple(p.strip() for p in parts if p.strip())


def parse_rule(path: Path) -> CursorRule:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"{path.name}: missing frontmatter")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration as exc:
        raise ValueError(f"{path.name}: unterminated frontmatter") from exc

    meta: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()

    always_apply = meta.get("alwaysApply", "false").lower() == "true"
    globs = split_globs(meta.get("globs", ""))
    if not always_apply and not globs:
        raise ValueError(f"{path.name}: neither alwaysApply nor globs is set")

    body = "\n".join(lines[end + 1 :]).strip("\n")
    return CursorRule(name=path.stem, always_apply=always_apply, globs=globs, body=body)


def render(rule: CursorRule) -> str:
    out: list[str] = []
    if not rule.always_apply:
        out.append("---")
        out.append("paths:")
        out.extend(f'  - "{glob}"' for glob in rule.globs)
        out.append("---")
        out.append("")
    out.append(
        f"<!-- {MARKER}{rule.name}.mdc by .github/scripts/sync_claude_rules.py. "
        "Do not edit: change the .mdc, then run `make sync-claude-rules`. -->"
    )
    out.append("")
    out.append(rule.body)
    return "\n".join(out) + "\n"


def expected_files() -> dict[Path, str]:
    return {
        TARGET_DIR / f"{src.stem}.md": render(parse_rule(src))
        for src in sorted(SOURCE_DIR.glob("*.mdc"))
    }


def stale_generated(expected: dict[Path, str]) -> list[Path]:
    """Generated files whose source rule no longer exists. Hand-written rules are kept."""
    if not TARGET_DIR.is_dir():
        return []
    return [
        path
        for path in sorted(TARGET_DIR.glob("*.md"))
        if path not in expected and MARKER in path.read_text(encoding="utf-8")
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if files are out of date")
    args = parser.parse_args()

    expected = expected_files()
    stale = stale_generated(expected)
    outdated = [
        path
        for path, content in expected.items()
        if not path.is_file() or path.read_text(encoding="utf-8") != content
    ]

    if args.check:
        if not outdated and not stale:
            print("claude rules in sync")
            return 0
        print("claude rules out of date; run `make sync-claude-rules`:", file=sys.stderr)
        for path in outdated + stale:
            print(f"  {path.relative_to(ROOT).as_posix()}", file=sys.stderr)
        return 1

    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    for path in outdated:
        path.write_text(expected[path], encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT).as_posix()}")
    for path in stale:
        path.unlink()
        print(f"removed {path.relative_to(ROOT).as_posix()}")
    if not outdated and not stale:
        print("claude rules already in sync")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
