"""工具注解（ToolAnnotations）的单测。

注解是给**宿主**看的：它决定客户端要不要在调用前弹确认、能不给自动放行。
写错方向比不写更危险——把 act 标成只读，客户端就再也不会拦它了。
所以这里锁的是「哪类工具被标成了什么」，不是真实协议往返。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

pytest.importorskip("mcp.server.mcpserver")

from computer_use.mcp_server import build_server  # noqa: E402

#: 只读观察类：不会改变界面，重复调用无副作用。
_READ_ONLY = ("permissions", "list_windows", "get_ui_tree")


def _tools() -> dict:
    app = build_server()
    return {t.name: t for t in asyncio.run(app.list_tools())}


def test_all_tools_declare_annotations():
    """一个都不许漏：没有注解的工具在客户端看来就是「行为未知」。"""
    tools = _tools()
    missing = [name for name, t in tools.items() if t.annotations is None]
    assert not missing, f"缺少注解：{missing}"


def test_read_only_tools_are_marked_read_only_and_idempotent():
    tools = _tools()
    for name in _READ_ONLY:
        a = tools[name].annotations
        assert a.read_only_hint is True, name
        assert a.idempotent_hint is True, name


def test_act_is_destructive_and_not_idempotent():
    """act 会真的把键鼠事件投进系统：标错方向等于绕过宿主的确认闸门。"""
    a = _tools()["act"].annotations
    assert a.read_only_hint is False
    assert a.destructive_hint is True
    # 同一串点击做两次跟一次不一样
    assert a.idempotent_hint is False


def test_register_points_is_writable_but_not_destructive():
    """它往 resolver 里写 v* 编号，所以不是只读；但不投事件，不具破坏性。"""
    a = _tools()["register_points"].annotations
    assert a.read_only_hint is False
    assert a.destructive_hint is False


def test_voice_speak_is_non_destructive():
    a = _tools()["voice_speak"].annotations
    assert a.read_only_hint is False
    assert a.destructive_hint is False
    assert a.idempotent_hint is False


def test_voice_next_waits_for_speech_without_being_destructive():
    a = _tools()["voice_next"].annotations
    assert a.read_only_hint is False
    assert a.destructive_hint is False
    assert a.open_world_hint is True


def test_observing_the_screen_is_open_world():
    """截图与等待的结果取决于当时的界面状态，两次调用未必一致。"""
    tools = _tools()
    for name in ("screenshot", "wait_change"):
        assert tools[name].annotations.open_world_hint is True, name


def test_only_action_tools_may_be_destructive():
    """破坏性标记必须如实且只给会投键鼠事件的工具。

    quick 与 act_sequence 底层就是 act 的同一条执行链（能点击、能键入），
    标成非破坏性等于给宿主绕开确认闸门；只读工具一个都不许混进来。
    """
    tools = _tools()
    destructive = {
        name for name, t in tools.items()
        if t.annotations and t.annotations.destructive_hint
    }
    assert destructive == {"act", "act_sequence", "quick", "voice_listen"}
