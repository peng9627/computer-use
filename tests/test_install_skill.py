"""技能 / 插件清单与安装器：frontmatter、清单 JSON、复制与探测。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_installer():
    spec = importlib.util.spec_from_file_location(
        "install_skill", REPO_ROOT / "scripts" / "install_skill.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


install_skill = _load_installer()


def test_skill_frontmatter_matches_agent_skills_spec():
    skill_dir = REPO_ROOT / "skills" / "computer-use-mcp"
    text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\n")
    front = text.split("---", 2)[1]
    assert "name: computer-use-mcp" in front
    assert "description:" in front and "license: MIT" in front
    assert "references/tools.md" in text and "references/setup.md" in text
    for rel in ("references/tools.md", "references/setup.md"):
        assert (skill_dir / rel).is_file(), rel
    # Agent Skills 规范：description <= 1024 字符、name <= 64 字符
    assert len("computer-use-mcp") <= 64


def test_default_targets_detects_existing_agents(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".agents").mkdir()
    targets = install_skill.default_targets(tmp_path)
    assert targets == [tmp_path / ".claude" / "skills", tmp_path / ".agents" / "skills"]


def test_default_targets_falls_back_to_agents_dir(tmp_path):
    assert install_skill.default_targets(tmp_path) == [tmp_path / ".agents" / "skills"]


def test_install_copies_the_whole_skill_tree(tmp_path):
    results = install_skill.install_skill([tmp_path / "skills"])
    assert results[0]["ok"] is True
    dest = tmp_path / "skills" / "computer-use-mcp"
    assert (dest / "SKILL.md").is_file()
    assert (dest / "references" / "tools.md").is_file()
    assert "references" in results[0]["files"]


def test_cli_dry_run_does_not_write(tmp_path, capsys):
    target = tmp_path / "skills"
    code = install_skill.main(["--dir", str(target), "--dry-run"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["ok"] is True
    assert out["installed"][0]["dry_run"] is True
    assert not target.exists()


def test_cli_installs_and_prints_mcp(tmp_path, capsys):
    target = tmp_path / "skills"
    code = install_skill.main(["--dir", str(target), "--print-mcp"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert (target / "computer-use-mcp" / "SKILL.md").is_file()
    snippet = out["mcp"]["json"]["mcpServers"]["computer-use-mcp"]
    assert snippet == {"command": "computer-use", "args": []}
    assert "mcp add" in out["mcp"]["claude_code"]


def test_plugin_and_marketplace_manifests_are_valid():
    plugin = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    market = json.loads((REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    mcp = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))
    assert plugin["name"] == "computer-use-mcp"
    assert plugin["version"] and plugin["description"] and plugin["license"]
    assert market["name"] and market["owner"]["name"]
    entry = market["plugins"][0]
    assert entry["name"] == plugin["name"]
    assert entry["source"] == "./"
    assert (REPO_ROOT / "skills" / "computer-use-mcp" / "SKILL.md").is_file()
    assert mcp["mcpServers"]["computer-use-mcp"] == {"command": "computer-use", "args": []}


def test_codex_plugin_and_marketplace_manifests_are_valid():
    plugin = json.loads(
        (REPO_ROOT / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
    )
    market = json.loads(
        (REPO_ROOT / ".agents" / "plugins" / "marketplace.json").read_text(encoding="utf-8")
    )
    assert plugin["name"] == "computer-use-mcp"
    assert plugin["version"] and plugin["description"] and plugin["license"]
    assert plugin["skills"] == "./skills/"
    assert plugin["mcpServers"] == "./.mcp.json"
    assert (REPO_ROOT / "skills" / "computer-use-mcp" / "SKILL.md").is_file()
    mcp = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))
    assert mcp["mcpServers"]["computer-use-mcp"] == {"command": "computer-use", "args": []}
    entry = market["plugins"][0]
    assert market["name"] == "computer-use-mcp"
    assert entry["name"] == plugin["name"]
    assert entry["source"] == {"source": "local", "path": "./"}
