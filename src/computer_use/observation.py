"""给模型的节点摘要与观察成本估计。估值仅用于选路，不作为账单。"""

from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass
from typing import Any

from .types import Rect


def compact_tree(result: dict[str, Any]) -> tuple[bool, bool]:
    """缩进保留父子关系。用 JSON 字符串转义换行，防止控件文本伪造成新节点。"""
    lines: list[str] = []
    actionable = sensitive = False

    def walk(nodes: list[dict], depth: int) -> None:
        nonlocal actionable, sensitive
        for node in nodes:
            fields = [node.get("id") or "-", node["role"]]
            label = node.get("label")
            if label:
                fields.append(json.dumps(label, ensure_ascii=False))
            if node.get("password"):
                fields.append("password")
                sensitive = True
            elif node.get("value") is not None:
                fields.append("value=" + json.dumps(node["value"], ensure_ascii=False))
            if node.get("focused"):
                fields.append("focused")
            if not node.get("enabled", True):
                fields.append("disabled")
            if node.get("actions"):
                fields.append("actions=" + ",".join(node["actions"]))
                actionable |= node.get("enabled", True)
            lines.append("  " * depth + " ".join(fields))
            if node.get("children"):
                walk(node["children"], depth + 1)

    walk(result.pop("roots", []), 0)
    result["tree"] = "\n".join(lines)
    return actionable, sensitive


def _positive_setting(name: str, fallback: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return fallback
    return value if math.isfinite(value) and value > 0 else fallback


def image_tokens(bounds: Rect, max_dimension: int, windows: bool) -> int:
    """未知供应商用 32 像素分块近似，并预留图片坐标说明。支持指定固定单图预算。"""
    scale = 1.0 if windows else 2.0
    if max_dimension and not windows:
        scale = min(scale, max_dimension / max(bounds.width, bounds.height, 1))
    patches = math.ceil(bounds.width * scale / 32) * math.ceil(bounds.height * scale / 32)
    return 180 + math.ceil(_positive_setting("COMPUTER_USE_IMAGE_TOKENS", patches * 1.5))


@dataclass
class Costs:
    tree_tokens: int
    image_tokens: int
    tree_ms: float
    image_ms: float
    image_extra_calls: int
    round_ms: float
    tree_extra_calls: int = 0

    def prefer_image(self, strategy: str) -> bool:
        # 权重是每节省一个输入 token 愿意付出的毫秒数。留出 20% 余量减少抖动。
        weight = {"balanced": 0.2, "speed": 0.04, "economy": 0.8}[strategy]
        tree = self.tree_ms + weight * self.tree_tokens + self.tree_extra_calls * self.round_ms
        image = self.image_ms + weight * self.image_tokens + self.image_extra_calls * self.round_ms
        return image < tree * 0.8

    def summary(self) -> dict[str, Any]:
        return {"tree_tokens": self.tree_tokens, "image_tokens": self.image_tokens,
                "tree_ms": round(self.tree_ms), "image_ms": round(self.image_ms),
                "tree_extra_calls": self.tree_extra_calls, "image_extra_calls": self.image_extra_calls,
                "round_ms": round(self.round_ms)}


@dataclass
class ObservationHistory:
    """仅保留上一个范围的数字，过期重新采样。绝不缓存像素。"""

    key: tuple | None = None
    tree_chars: int = 0
    tree_tokens: int = 0
    tree_ms: float = 0.0
    image_ms: float = 0.0
    expires: float = 0.0
    actionable: bool = False
    sensitive: bool = False

    def record_tree(self, tree: str, ms: float, cached: bool, actionable: bool, sensitive: bool) -> None:
        self.tree_chars = len(tree)
        self.tree_tokens = math.ceil(len(tree.encode("utf-8")) / 3) + 60
        if not cached:
            self.tree_ms = ms
            self.expires = time.monotonic() + 10
        self.actionable, self.sensitive = actionable, sensitive

    def costs(self, tokens: int, for_action: bool, round_ms: float | None, *,
              collected: bool, result_limit: int | None) -> Costs:
        # 只计尚未付出的成本。树正文就已超限时预留一次收窄查询，图片操作则可能需要登记坐标。
        return Costs(
            tree_tokens=self.tree_tokens,
            image_tokens=tokens,
            tree_ms=0.0 if collected else self.tree_ms,
            image_ms=self.image_ms or 120.0,
            image_extra_calls=int(for_action and self.actionable),
            tree_extra_calls=int(result_limit is not None and self.tree_chars > result_limit),
            round_ms=_positive_setting("COMPUTER_USE_MODEL_ROUND_MS", round_ms or 700.0),
        )

    def can_skip_tree(self) -> bool:
        return self.tree_tokens > 0 and not self.sensitive and time.monotonic() < self.expires
