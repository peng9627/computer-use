"""AST 扫描：源码里是否存在只导入、从未使用的名字。

为什么需要：死导入不影响运行，但会让人误以为某条通道/某个常量还在被使用。
历史上已经清过一轮（`dispatcher` 的 `INJECTION_ACTIONS`、`provider` 的 `Channel`、
`mcp_server` 的 `json`），手动 grep 又会漏，索性固化成测试。

只做「名字级」判断：`foo.bar` 形式的属性访问也算用到了 `foo`；`__all__`
里的字符串常量算「导出即用途」；`from __future__ import annotations` 永远放行。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"


def _imported_names(tree: ast.Module) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((alias.asname or alias.name.split(".")[0], node.lineno))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    out.append((alias.asname or alias.name, node.lineno))
    return out


def _used_names(tree: ast.Module) -> set[str]:
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    used |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    used |= {
        n.value for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }
    return used


def _unused_source(label: Path, source: str) -> list[str]:
    tree = ast.parse(source)
    used = _used_names(tree)
    return [
        f"{label}:{line} {name}"
        for name, line in _imported_names(tree)
        if name not in used and name not in {"annotations", "__future__"}
    ]


def test_no_unused_imports_in_src():
    bad: list[str] = []
    for p in sorted(SRC.rglob("*.py")):
        bad.extend(_unused_source(p.relative_to(SRC.parent), p.read_text(encoding="utf-8")))
    assert bad == [], "存在只导入未使用的名字：\n" + "\n".join(bad)


@pytest.mark.parametrize(
    "source,expect",
    [
        ("from __future__ import annotations\n", []),
        ("import json\n", ["probe.py:1 json"]),
        ("import json\njson.dumps({})\n", []),
        ("from typing import Any\n", ["probe.py:1 Any"]),
        ("from typing import Any\ndef f(x: 'Any') -> None: ...\n", []),
        ("from typing import Any\n__all__ = ['Any']\n", []),
        ("from pkg import a as b\nb\n", []),
        ("from pkg import a as b\n", ["probe.py:1 b"]),
    ],
)
def test_detector_behaviour(source, expect):
    """扫描器自身也要可信：别把「用了」误判成「没用」。"""
    assert _unused_source(Path("probe.py"), source) == expect
