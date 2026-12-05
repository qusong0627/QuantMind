"""事件传导：沿实体关系图把事件权重扩散到关联标的（纯函数）。

边界：
- 只做「风险外溢/关注度扩散」，不产生买入建议；
- 权重随跳数指数衰减，超过 max_hops 或低于 min_weight 截断；
- 图数据由调用方注入（供应链/同行业/母子公司），本模块不读 DB。
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from typing import Any


def _edges_by_source(edges: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    out: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for edge in edges:
        source = str(edge.get("source") or "").strip()
        target = str(edge.get("target") or "").strip()
        if source and target:
            out[source].append(edge)
    return out


def propagate_event(
    event: Mapping[str, Any],
    edges: Sequence[Mapping[str, Any]],
    *,
    decay: float = 0.5,
    max_hops: int = 2,
    min_weight: float = 0.1,
    max_nodes: int = 64,
) -> list[dict[str, Any]]:
    """从事件主体出发做 BFS，返回 [{instrument, weight, hops, relation, path}]。

    weight = 起点权重(1.0) × Π(edge.weight) × decay^hops；起点自身不返回。
    """
    entities = event.get("entities") or []
    roots = []
    for entity in entities:
        if isinstance(entity, Mapping):
            value = entity.get("instrument")
        else:
            value = entity
        text = str(value or "").strip()
        if text:
            roots.append(text)
    if not roots:
        return []

    adjacency = _edges_by_source(edges)
    best: dict[str, dict[str, Any]] = {}
    queue: deque[tuple[str, float, int, tuple[str, ...]]] = deque(
        (root, 1.0, 0, (root,)) for root in roots
    )
    visited_depth: dict[str, int] = dict.fromkeys(roots, 0)
    while queue and len(best) < max_nodes:
        node, weight, hops, path = queue.popleft()
        if hops >= max_hops:
            continue
        for edge in adjacency.get(node, []):
            target = str(edge.get("target") or "").strip()
            if not target or target in path:
                continue
            edge_weight = float(edge.get("weight") or 1.0)
            next_weight = weight * max(0.0, edge_weight) * (decay**hops)
            if next_weight < min_weight:
                continue
            prev_depth = visited_depth.get(target)
            if prev_depth is not None and prev_depth <= hops + 1:
                if best.get(target, {}).get("weight", 0.0) >= next_weight:
                    continue
            visited_depth[target] = hops + 1
            record = {
                "instrument": target,
                "weight": round(next_weight, 6),
                "hops": hops + 1,
                "relation": str(edge.get("relation") or ""),
                "path": list(path + (target,)),
            }
            existing = best.get(target)
            if existing is None or record["weight"] > existing["weight"]:
                best[target] = record
            queue.append((target, next_weight, hops + 1, path + (target,)))

    return sorted(best.values(), key=lambda item: (-item["weight"], item["instrument"]))


def merge_entity_events(
    events: Sequence[Mapping[str, Any]],
    *,
    key: str = "instrument",
) -> dict[str, list[Mapping[str, Any]]]:
    """按主体聚合事件，供组合 overlay / 信号合成使用。"""
    out: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for event in events:
        for entity in event.get("entities") or []:
            if isinstance(entity, Mapping):
                value = entity.get(key)
            else:
                value = entity
            text = str(value or "").strip()
            if text:
                out[text].append(event)
    return dict(out)
