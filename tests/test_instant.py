"""本地快命令解析：只锁语义与边界，不碰系统 API。"""

from __future__ import annotations

import pytest

from computer_use.instant import parse_command


@pytest.mark.parametrize(
    "text,platform,value",
    [
        ("scroll down", "mac", "down:3"),
        ("scroll up 5", "win", "up:5"),
        ("scroll down a page", "mac", "down:10"),
        ("向下滚动三行", "mac", "down:3"),
        ("往下滚", "win", "down:3"),
        ("往上滚动 2 次", "mac", "up:2"),
        ("下一页", "mac", "down:10"),
        ("滚到底", "win", "down:20"),
        ("please scroll down", "mac", "down:3"),
    ],
)
def test_scroll_phrases(text, platform, value):
    intent = parse_command(text, platform=platform)
    assert intent is not None
    assert (intent.kind, intent.action, intent.value) == ("scroll", "scroll", value)


def test_scroll_count_is_clamped():
    intent = parse_command("scroll down 999", platform="mac")
    assert intent is not None and intent.value == "down:50"


@pytest.mark.parametrize(
    "text,action",
    [
        ("click", "click"),
        ("双击", "double_click"),
        ("right click", "right_click"),
        ("右键点击", "right_click"),
    ],
)
def test_click_phrases(text, action):
    intent = parse_command(text, platform="win")
    assert intent is not None
    assert (intent.kind, intent.action) == ("click", action)


@pytest.mark.parametrize(
    "text,platform,chord",
    [
        ("press cmd+shift+t", "mac", "cmd+shift+t"),
        ("press ctrl+c", "win", "ctrl+c"),
        ("按回车", "mac", "enter"),
        ("按 cmd+空格", "mac", "cmd+space"),
        ("按下 ctrl+下页", "win", "ctrl+pagedown"),
    ],
)
def test_key_chords(text, platform, chord):
    intent = parse_command(text, platform=platform)
    assert intent is not None
    assert (intent.kind, intent.action, intent.value) == ("key", "key_press", chord)


def test_modifiers_are_platform_specific():
    assert parse_command("press win+r", platform="win") is not None
    assert parse_command("press win+r", platform="mac") is None
    assert parse_command("press cmd+c", platform="win") is None


def test_browser_shortcuts_need_a_browser():
    assert parse_command("find", platform="mac") is None
    intent = parse_command("find", platform="mac", browser=True)
    assert intent is not None and intent.value == "cmd+f"
    win = parse_command("go back", platform="win", browser=True)
    assert win is not None and win.value == "alt+left"
    undo = parse_command("undo", platform="win")
    assert undo is not None and undo.value == "ctrl+z"


def test_type_takes_literal_text_but_not_a_task():
    intent = parse_command('type "hello world"', platform="mac")
    assert intent is not None and intent.value == "hello world"
    zh = parse_command("输入：你好", platform="win")
    assert zh is not None and zh.value == "你好"
    assert parse_command("type a reply to Anna", platform="mac") is None
    assert parse_command("输入你好并发送", platform="mac") is None


def test_repeat_and_more_are_flagged():
    again = parse_command("再来一次", platform="mac")
    assert again is not None and again.kind == "repeat" and again.amount == 1.0
    more = parse_command("a little more", platform="win")
    assert more is not None and more.kind == "repeat" and more.amount == 0.5


@pytest.mark.parametrize(
    "text",
    [
        "打开设置并关闭深色模式",
        "open settings and turn on dark mode",
        "press the button",
        "",
        "   ",
        "scroll down and click",
    ],
)
def test_non_instant_requests_fall_through(text):
    assert parse_command(text, platform="mac", browser=True) is None
