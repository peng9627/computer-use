"""审计日志单测：写入、脱敏约定、轮转、只读容错。

审计的失败模式很特殊——它**不能**让动作失败。因此这里除了正向断言，
还专门测「路径不可写时静默跳过」。
"""

from __future__ import annotations

import json

import pytest

from computer_use import audit


@pytest.fixture
def audit_file(tmp_path, monkeypatch):
    p = tmp_path / "sub" / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(p))
    monkeypatch.delenv(audit.ENV_DISABLE, raising=False)
    return p


def test_record_writes_one_jsonl_line(audit_file):
    audit.record("attempt", action="click", element_id="e3")
    lines = audit_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["event"] == "attempt"
    assert row["action"] == "click"
    assert row["element_id"] == "e3"
    # 时间戳既要有机器可算的秒，也要有人肉可读的 ISO
    assert isinstance(row["ts"], float) and "T" in row["iso"]


def test_record_creates_parent_directory(audit_file):
    assert not audit_file.parent.exists()
    audit.record("done", ok=True)
    assert audit_file.parent.is_dir() and audit_file.exists()


def test_multiple_records_append_in_order(audit_file):
    for i in range(3):
        audit.record("attempt", n=i)
    assert [r["n"] for r in audit.tail(3)] == [0, 1, 2]


def test_tail_returns_last_n(audit_file):
    for i in range(30):
        audit.record("attempt", n=i)
    rows = audit.tail(5)
    assert len(rows) == 5 and rows[-1]["n"] == 29


def test_tail_survives_corrupted_line(audit_file):
    """断电/并发写入可能留下半行。一条坏行不能让整个审计不可读。"""
    audit_file.parent.mkdir(parents=True, exist_ok=True)
    audit_file.write_text('{"event": "done", "ok": true}\n{"event": "att\n', encoding="utf-8")
    rows = audit.tail(10)
    assert len(rows) == 1 and rows[0]["event"] == "done"


def test_tail_returns_empty_when_file_missing(audit_file):
    assert audit.tail(5) == []


def test_record_never_raises_on_unwritable_path(tmp_path, monkeypatch):
    """磁盘满 / 目录只读时，动作必须照常执行。"""
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv(audit.ENV_PATH, str(blocker / "nested" / "audit.jsonl"))
    audit.record("attempt", action="click")  # 不抛异常即通过


def test_disable_switch_writes_nothing(audit_file, monkeypatch):
    monkeypatch.setenv(audit.ENV_DISABLE, "1")
    audit.record("attempt", action="click")
    assert not audit_file.exists()


def test_rotate_keeps_one_generation(audit_file, monkeypatch):
    monkeypatch.setattr(audit, "MAX_BYTES", 200)
    for i in range(20):
        audit.record("attempt", n=i, pad="x" * 40)
    backup = audit_file.with_suffix(audit_file.suffix + ".1")
    assert backup.exists(), "超过上限必须轮转，否则长期运行会无限增长"
    # 轮转后当前文件仍可读，且内容是新的一代
    assert audit.tail(5)
