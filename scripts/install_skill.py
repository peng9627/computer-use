#!/usr/bin/env python3
"""把 computer-use-mcp 技能装到各 agent 的 skills 目录，并可注册 MCP 服务。

只做两件事，都能用 ``--dry-run`` 预演：

1. 把 ``skills/computer-use-mcp/`` 复制到目标 skills 目录（默认探测已有 agent 目录）；
2. ``--register-mcp`` 时调用 ``claude`` / ``codex`` 官方 CLI 注册用户级 MCP。

用法::

    python scripts/install_skill.py                    # 自动探测
    python scripts/install_skill.py --all              # 三个约定目录全装
    python scripts/install_skill.py --dir ~/.claude/skills
    python scripts/install_skill.py --register-mcp
    python scripts/install_skill.py --print-mcp        # 只看各客户端配置
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_NAME = "computer-use-mcp"
SKILL_SRC = REPO_ROOT / "skills" / SKILL_NAME

#: (agent 名, 探测目录, skills 目录) —— 探测目录存在就认为装了该 agent。
_AGENT_SKILL_DIRS: tuple[tuple[str, str, str], ...] = (
    ("claude", ".claude", ".claude/skills"),
    ("codex", ".codex", ".codex/skills"),
    ("agents", ".agents", ".agents/skills"),
)

MCP_COMMANDS: tuple[tuple[str, list[str]], ...] = (
    ("claude", ["mcp", "add", "--scope", "user", "computer-use-mcp", "--", "computer-use"]),
    ("codex", ["mcp", "add", "computer-use-mcp", "--", "computer-use"]),
)


def default_targets(home: Path | None = None) -> list[Path]:
    base = Path.home() if home is None else home
    out = [base / rel for _, probe, rel in _AGENT_SKILL_DIRS if (base / probe).is_dir()]
    if not out:
        out.append(base / ".agents" / "skills")
    return out


def install_skill(
    targets: list[Path], *, src: Path = SKILL_SRC, dry_run: bool = False
) -> list[dict[str, object]]:
    results: list[dict[str, object]] = []
    for target in targets:
        dest = Path(target).expanduser() / SKILL_NAME
        entry: dict[str, object] = {"dest": str(dest), "dry_run": dry_run}
        if dry_run:
            entry["would_install"] = True
            results.append(entry)
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dest, dirs_exist_ok=True)
            entry["ok"] = (dest / "SKILL.md").is_file()
            entry["files"] = sorted(p.name for p in dest.iterdir())
        except OSError as e:
            entry["ok"] = False
            entry["error"] = str(e)
        results.append(entry)
    return results


def register_mcp(*, dry_run: bool = False) -> list[dict[str, object]]:
    results: list[dict[str, object]] = []
    for agent, args in MCP_COMMANDS:
        exe = shutil.which(agent)
        entry: dict[str, object] = {"agent": agent, "command": [agent, *args]}
        if exe is None:
            entry["registered"] = False
            entry["why"] = f"PATH 里没有 {agent} 命令"
            results.append(entry)
            continue
        if dry_run:
            entry["registered"] = False
            entry["dry_run"] = True
            results.append(entry)
            continue
        try:
            done = subprocess.run([exe, *args], capture_output=True, text=True, timeout=60)
            entry["registered"] = done.returncode == 0
            if done.stdout.strip():
                entry["stdout"] = done.stdout.strip()[-500:]
            if done.stderr.strip():
                entry["stderr"] = done.stderr.strip()[-500:]
            if done.returncode != 0:
                entry["returncode"] = done.returncode
        except (OSError, subprocess.SubprocessError) as e:
            entry["registered"] = False
            entry["error"] = str(e)
        results.append(entry)
    return results


def mcp_snippets() -> dict[str, object]:
    return {
        "claude_code": "claude mcp add --scope user computer-use-mcp -- computer-use",
        "codex": "codex mcp add computer-use-mcp -- computer-use",
        "json": {"mcpServers": {"computer-use-mcp": {"command": "computer-use", "args": []}}},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="install-skill",
        description="把 computer-use-mcp 技能装到各 agent 的 skills 目录，并可注册 MCP。",
    )
    parser.add_argument("--dir", action="append", default=[], metavar="DIR",
                        help="目标 skills 目录（可多次）；不给时自动探测")
    parser.add_argument("--all", action="store_true",
                        help="装到 ~/.claude/skills、~/.codex/skills、~/.agents/skills")
    parser.add_argument("--register-mcp", action="store_true",
                        help="调用 claude / codex CLI 注册用户级 MCP")
    parser.add_argument("--print-mcp", action="store_true", help="只打印各客户端的 MCP 配置")
    parser.add_argument("--dry-run", action="store_true", help="只显示会做什么，不写文件")
    args = parser.parse_args(argv)

    if not (SKILL_SRC / "SKILL.md").is_file():
        print(json.dumps({"ok": False, "error": "SKILL_SRC_MISSING", "skill_src": str(SKILL_SRC)},
                         ensure_ascii=False, indent=2))
        return 1

    targets = [Path(d).expanduser() for d in args.dir]
    if args.all:
        targets += [Path.home() / rel for _, _, rel in _AGENT_SKILL_DIRS]
    if not targets and not args.print_mcp:
        targets = default_targets()

    seen: set[str] = set()
    unique: list[Path] = []
    for target in targets:
        key = str(target)
        if key not in seen:
            seen.add(key)
            unique.append(target)

    out: dict[str, object] = {"ok": True, "skill_src": str(SKILL_SRC)}
    if unique:
        out["installed"] = install_skill(unique, dry_run=args.dry_run)
    if args.print_mcp:
        out["mcp"] = mcp_snippets()
    if args.register_mcp:
        out["mcp_registration"] = register_mcp(dry_run=args.dry_run)

    print(json.dumps(out, ensure_ascii=False, indent=2))
    failed = [r for r in out.get("installed", []) if r.get("ok") is False]
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
