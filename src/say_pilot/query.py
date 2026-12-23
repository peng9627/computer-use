"""在已采集的树上做定向查找（``query``），只把命中的节点交回给模型。

为什么需要：一次全量采集在活动监视器这类界面上是 3000 节点，序列化后几十万
token 全塞进上下文，模型既读不完也找不到重点。真正的需求通常只有一句
「那个『确定』按钮在哪」。所以把「找到它」留给服务端做，输出只保留命中节点
与它们的祖先链。

刻意**只裁剪输出、不裁剪采集**：采集是一次深度优先遍历，中途停下要判断
「哪些子树不可能包含命中」，而标题不一定挂在节点自己身上（表格单元格的文本
在子节点里、由 ``select`` 折叠上来）。首次仍需采集整棵树，后续查询可以
在同一份有效的 AX 快照上完成。区域筛选只保留中心在区域内的节点和祖先路径。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from .types import Rect, TreeNode

#: 单次查询最多返回多少个命中节点。超过就截断并置 ``truncated``。
#: 50 是个经验值：再多的命中已经不是「找一个控件」，而是「浏览整页」，
#: 那种场景该用全量树，而不是让模型在一片命中里挑。
MAX_QUERY_MATCHES = 50

#: ``key=value`` 形式的字段限定。
_FIELDS = ("role", "label", "value", "id", "subrole")


@dataclass(frozen=True)
class Spec:
    """解析后的查询条件。空 spec 表示「不筛」。"""

    terms: tuple[str, ...] = ()
    fields: tuple[tuple[str, str], ...] = ()

    def is_empty(self) -> bool:
        return not self.terms and not self.fields


@dataclass
class QueryResult:
    roots: list[TreeNode]
    #: 命中节点数（截断前的真实值）
    matched: int = 0
    #: 实际输出到 ``roots`` 的节点数（含为保留路径而带上的祖先）
    returned: int = 0
    #: 遍历过的节点数，便于判断这次查询扫了多大一棵树
    scanned: int = 0
    truncated: bool = False

    def to_dict(self) -> dict:
        return {
            "matched": self.matched,
            "returned": self.returned,
            "scanned": self.scanned,
            "truncated": self.truncated,
        }


def _unquote(value: str) -> str:
    pairs = {'"': '"', "'": "'", "[": "]", "(": ")"}
    if len(value) >= 2 and value[0] in pairs and value[-1] == pairs[value[0]]:
        return value[1:-1].strip()
    return value


def parse(query: str | None) -> Spec:
    """把 ``query`` 解析成「自由词 + 字段限定」，全部按 AND 生效。

    * 自由词：``确定`` —— 在 label / value / 角色名里找子串
    * 字段限定：``role=button label=[保存草稿]`` —— 方括号/引号包住带空格的值

    不做正则：``query`` 直接来自模型，正则失控（灾难性回溯）比查不准更糟。
    """
    text = (query or "").strip()
    if not text:
        return Spec()

    terms: list[str] = []
    fields: list[tuple[str, str]] = []
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        closer = ""
        while i < n:
            ch = text[i]
            if closer:
                if ch == closer:
                    closer = ""
            elif ch in "\"'[(":
                closer = {"[": "]", "(": ")"}.get(ch, ch)
            elif ch.isspace():
                break
            i += 1
        token = text[start:i].strip()
        if not token:
            continue
        key, sep, value = token.partition("=")
        key_l = key.strip().lower()
        if sep and key_l in _FIELDS and value.strip():
            fields.append((key_l, _unquote(value.strip())))
        else:
            terms.append(token.lower())
    return Spec(terms=tuple(terms), fields=tuple(fields))


def _field_text(node: TreeNode, field: str) -> str:
    if field == "role":
        return f"{node.role} {node.real_role or ''}"
    if field == "label":
        return node.label or ""
    if field == "value":
        return "" if node.password else node.value or ""
    if field == "subrole":
        return node.subrole or ""
    if field == "id":
        return node.element_id
    return ""


def matches(node: TreeNode, spec: Spec) -> bool:
    """大小写无关的子串匹配；自由词在全部可读文本里找。"""
    haystack = (
        node.label or "",
        "" if node.password else node.value or "",
        str(node.role),
        node.real_role or "",
        node.subrole or "",
    )
    low = tuple(h.lower() for h in haystack if h)
    if any(not any(term in h for h in low) for term in spec.terms):
        return False
    return all(
        want.lower() in _field_text(node, field).lower() for field, want in spec.fields
    )


def filter_tree(roots: list[TreeNode], query: str | Spec,
                limit: int = MAX_QUERY_MATCHES, *, area: Rect | None = None) -> QueryResult:
    """保留命中节点及其祖先链，其余剪掉。

    三条规则，都是为了「输出的树能被模型顺着读下去」：

    * 命中节点的**祖先**必须保留，否则节点成了没有路径的孤儿；
      祖先只保留通向命中的那些子节点，不整棵带出。
    * 命中节点自身的子树里，只有也命中的子节点会被留下。
    * 编号原样保留（``e*`` 是句柄，稀疏是正常的）。重新编号会让调用方
      手上的旧编号集体失效，而查询本身不该有这种副作用。
    """
    spec = query if isinstance(query, Spec) else parse(query)
    if spec.is_empty() and area is None:
        return QueryResult(roots=list(roots))

    scanned = 0
    matched = 0
    truncated = False

    def walk(node: TreeNode, remaining: int) -> tuple[TreeNode | None, int]:
        nonlocal scanned, matched, truncated
        scanned += 1
        inside = area is None or (node.bounds is not None and area.contains(node.bounds.center))
        hit = inside and matches(node, spec)
        if hit:
            matched += 1
            if remaining < 1:
                truncated = True
        # 先给祖先预留位置，避免宽树在叶子耗尽预算后连根一起消失。
        used = 1
        kept: list[TreeNode] = []
        for child in node.children:
            sub, count = walk(child, remaining - used)
            if sub is not None:
                kept.append(sub)
                used += count
        if remaining < 1 or not (hit or kept):
            return None, 0
        if not inside:
            return replace(node, children=kept, label="", value=None, actions=()), used
        return replace(node, children=kept), used

    out: list[TreeNode] = []
    emitted = 0
    for root in roots:
        node, count = walk(root, limit - emitted)
        emitted += count
        if node is not None:
            out.append(node)
    return QueryResult(
        roots=out, matched=matched, returned=emitted, scanned=scanned, truncated=truncated
    )
