"""危险动作清单（policy）单测：匹配语义、配置叠加、失败模式。"""

from __future__ import annotations

import json

import pytest

from computer_use import policy
from computer_use.types import ComputerUseError, ErrorCode


def _rules(explicit=None, paths=None):
    return policy.load_rules(explicit=explicit, paths=paths or [])


# --------------------------------------------------------------------------
# 匹配语义
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label,hit",
    [
        ("Delete", "delete"),
        ("删除此文件", "删除"),
        ("Submit Order", "submit"),
        ("提交", "提交"),
        ("Pay now", "pay"),
        ("购买", "购买"),
    ],
)
def test_default_rules_catch_dangerous_labels(label, hit):
    assert _rules().match(label) == hit


@pytest.mark.parametrize(
    "label",
    [
        "Search",
        "保存文件",  # 保存可撤销，不在破坏性清单里
        "Settings",
        "Cancel",
    ],
)
def test_benign_labels_are_not_blocked(label):
    # 「取消删除」这类含危险词但语义是撤销的复合词由 allow 白名单处理，
    # 默认表按子串匹配宁可多拦，这里只断言真正的良性词不命中。
    assert _rules().match(label) is None


def test_chinese_substring_matches_inside_phrase():
    """中文没有词边界，子串匹配是刻意的：宁可多拦也不要漏拦。

    注意返回的是**先命中的那条规则**（按清单顺序），不是最长匹配：
    「确认删除所有记录」会先命中列表靠前的「删除」。
    """
    r = _rules()
    hit = r.match("确认删除所有记录")
    assert hit is not None
    assert hit in ("删除", "清空") or "删除" in hit


def test_cancel_delete_is_blocked_by_default_and_can_be_allowed():
    """「取消删除」被默认拦截是已知取舍，靠 allow 白名单精确放行。"""
    assert _rules().match("取消删除") is not None
    allowed = _rules({"allow": ["取消删除"]})
    assert allowed.match("取消删除") is None
    # 白名单是子串匹配，只放行它自己，不影响别的危险词
    assert allowed.match("删除") == "删除"


@pytest.mark.parametrize("label", ["sender address", "resender", "forward", "sent mail"])
def test_english_word_boundary_avoids_false_positive(label):
    """`send` 不能命中 `sender`：这是老实现用子串匹配的典型误伤。"""
    assert _rules().match(label) is None


def test_word_boundary_still_catches_exact_word():
    assert _rules().match("Send message") == "send"
    assert _rules().match("Send") == "send"


def test_pattern_rule_matches_batch_delete():
    r = _rules()
    assert r.match("Delete All") is not None
    assert r.match("删除全部文件") is not None


def test_empty_label_never_matches():
    r = _rules()
    assert r.match("") is None
    assert r.match("   ") is None


def test_case_insensitive():
    r = _rules()
    assert r.match("DELETE") == "delete"
    assert r.match("Delete") == "delete"


# --------------------------------------------------------------------------
# 配置叠加
# --------------------------------------------------------------------------


def test_explicit_words_merge_with_defaults():
    r = _rules({"words": ["清空缓存"]})
    # 新词生效（可能先命中更靠前的内置词，但必须能拦住）
    assert r.match("清空缓存") is not None
    assert r.match("Delete") == "delete"  # 默认词仍在
    assert "explicit" in r.sources


def test_custom_regex_is_compiled_and_used():
    r = _rules({"patterns": [r"^danger:\s*\w+$"]})
    assert r.match("danger: wipe_db") is not None


def test_bad_regex_fails_loudly():
    """正则写错必须报错。静默退化成「只有内置表」是最危险的失败模式。"""
    with pytest.raises(ComputerUseError) as ei:
        _rules({"patterns": ["([unclosed"]})
    assert ei.value.code == ErrorCode.INTERNAL
    assert "正则" in ei.value.message


def test_explicit_words_are_reachable_and_merged():
    """自定义词必须能命中，并且不挤掉内置词。

    用一个内置表里没有的词，避免被更靠前的内置规则抢先命中。
    """
    r = _rules({"words": ["archive-and-destroy"]})
    assert r.match("Archive-And-Destroy") == "archive-and-destroy"
    assert r.match("Delete") == "delete"
    assert "archive-and-destroy" in r.words


def test_config_file_is_loaded(tmp_path):
    f = tmp_path / "risky.json"
    f.write_text(json.dumps({"words": ["清库"]}), encoding="utf-8")
    r = _rules(paths=[f])
    assert r.match("清库") == "清库"
    assert str(f) in r.sources


def test_missing_config_file_is_tolerated(tmp_path):
    r = _rules(paths=[tmp_path / "nope.json"])
    assert r.match("delete") == "delete"
    assert str(tmp_path / "nope.json") not in r.sources


def test_malformed_json_fails_loudly(tmp_path):
    f = tmp_path / "risky.json"
    f.write_text("{not json", encoding="utf-8")
    with pytest.raises(ComputerUseError) as ei:
        _rules(paths=[f])
    assert ei.value.code == ErrorCode.INTERNAL
    assert "JSON" in ei.value.message


def test_non_object_json_fails_loudly(tmp_path):
    f = tmp_path / "risky.json"
    f.write_text("[]", encoding="utf-8")
    with pytest.raises(ComputerUseError) as ei:
        _rules(paths=[f])
    assert "顶层必须是对象" in ei.value.message


def test_include_defaults_can_be_disabled():
    r = policy.load_rules(paths=[], include_defaults=False)
    assert r.match("delete") is None
    assert r.sources == []


def test_to_dict_reports_rule_counts():
    d = _rules().to_dict()
    assert d["words"] > 20
    assert isinstance(d["patterns"], list)
    assert "builtin" in d["sources"]


def test_default_rules_cover_both_languages():
    r = _rules()
    en = [w for w in r.words if w.isascii()]
    zh = [w for w in r.words if not w.isascii()]
    assert en and zh, "中英文都必须在基线表里，否则等于少拦一半"
