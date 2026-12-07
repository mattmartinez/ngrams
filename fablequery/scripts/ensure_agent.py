#!/usr/bin/env python3
"""Install the Fable 5.2 review agent if it is not already pinned.

Prints the subagent name to call on stdout. Logs each step to stderr.
Never overwrites an agent file that names a different model.

Usage: python3 -I scripts/ensure_agent.py [agents-dir]
Default agents-dir is ~/.claude/agents.
"""

import sys
from pathlib import Path
from typing import Optional, Tuple

PREFIX = "[ensure_agent]"
PIN = "claude-fable-5-2"
PRIMARY = "fablequery"
FALLBACK = "fablequery-52"
SOURCE = Path(__file__).resolve().parent.parent / "agent.md"


def log(msg: str) -> None:
    print(f"{PREFIX} {msg}", file=sys.stderr, flush=True)


def frontmatter(text: str) -> Optional[str]:
    if not text.startswith("---"):
        return None
    rest = text[3:]
    if rest.startswith("\n"):
        rest = rest[1:]
    end = rest.find("\n---")
    if end < 0:
        return None
    return rest[:end]


def field(text: str, key: str) -> Optional[str]:
    block = frontmatter(text)
    if block is None:
        return None
    prefix = key + ":"
    for line in block.splitlines():
        if line.startswith(prefix):
            value = line[len(prefix):].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value
    return None


def set_name(text: str, name: str) -> str:
    lines = text.splitlines(keepends=True)
    in_fm = False
    started = False
    replaced = False
    out = []
    for line in lines:
        stripped = line.strip()
        if not started and stripped == "---":
            started = True
            in_fm = True
            out.append(line)
            continue
        if in_fm and stripped == "---":
            in_fm = False
            out.append(line)
            continue
        if in_fm and line.startswith("name:") and not replaced:
            nl = "\n" if line.endswith("\n") else ""
            out.append(f"name: {name}{nl}")
            replaced = True
            continue
        out.append(line)
    if not replaced:
        raise ValueError("agent.md has no name field")
    return "".join(out)


def read_agent(path: Path) -> Tuple[Optional[str], Optional[str]]:
    text = path.read_text(encoding="utf-8")
    return field(text, "name"), field(text, "model")


def install(dest: Path, source: str) -> Tuple[str, int]:
    dest.mkdir(parents=True, exist_ok=True)
    primary = dest / f"{PRIMARY}.md"
    if not primary.exists():
        primary.write_text(source, encoding="utf-8")
        log(f"wrote {primary}")
        return PRIMARY, 0

    name, model = read_agent(primary)
    if model == PIN:
        if not name:
            log(f"{primary} pins {PIN} but has no name")
            return "", 2
        log(f"{primary} already pins {PIN}; left in place")
        return name, 0

    log(f"{primary} model is {model or 'unset'}; not overwriting")
    fallback = dest / f"{FALLBACK}.md"
    if not fallback.exists():
        fallback.write_text(set_name(source, FALLBACK), encoding="utf-8")
        log(f"wrote {fallback}")
        return FALLBACK, 0

    fb_name, fb_model = read_agent(fallback)
    if fb_model == PIN and fb_name:
        log(f"{fallback} already pins {PIN}; left in place")
        return fb_name, 0
    log(f"refusing to overwrite {fallback} (model is {fb_model or 'unset'})")
    return "", 2


def main(argv: list) -> int:
    if len(argv) > 2:
        log("usage: ensure_agent.py [agents-dir]")
        return 2
    if not SOURCE.is_file():
        log(f"missing source {SOURCE}")
        return 1
    dest = Path(argv[1]).expanduser() if len(argv) == 2 else Path.home() / ".claude" / "agents"
    if dest.exists() and not dest.is_dir():
        log(f"not a directory: {dest}")
        return 1
    source = SOURCE.read_text(encoding="utf-8")
    if field(source, "model") != PIN or field(source, "name") != PRIMARY:
        log(f"{SOURCE} must set name: {PRIMARY} and model: {PIN}")
        return 1
    log(f"agents dir {dest}")
    name, code = install(dest, source)
    if code == 0:
        print(name)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
