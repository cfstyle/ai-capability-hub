# -*- coding: utf-8 -*-
"""
如E查企业族谱 (002023) 与受益所有人 (002011) 图谱压缩模块。
使用纯 Python collections.deque BFS 最短路径算法（零 networkx 依赖），
适配 2026-12-07 实测结构：edge["type"] 位于顶层而非 properties 内。
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
import re
from typing import Any

_SHANGHAI_TZ = timezone(timedelta(hours=8))

EDGE_TYPE_MAP = {
    "1": "投资",
    "2": "任职",
    "3": "疑似同电话",
    "4": "疑似同地址",
}


def _format_edge_label(edge: dict[str, Any]) -> str:
    props = edge.get("properties") if isinstance(edge.get("properties"), dict) else {}
    etype = str(edge.get("type") or props.get("type") or "").strip()
    base = EDGE_TYPE_MAP.get(etype, "关联")
    if etype == "1":
        conprop = props.get("conprop")
        if conprop not in (None, "", "-"):
            try:
                pct = round(float(str(conprop)) * 100.0, 2)
                return f"{base} {pct}%"
            except ValueError:
                pass
    elif etype == "2":
        pos = str(props.get("position_desc") or "").strip()
        if pos and pos != "-":
            return f"{base}:{pos}"
    return base


def build_genealogy_summary(
    root_name: str,
    tdata: dict[str, Any],
    *,
    root_credit_code: str = "",
    top_n: int = 30,
) -> dict[str, Any]:
    """
    将 002023 返回的 TDATA {nodes, edges} 压缩为企业级最短关联路径文本列表。
    """
    raw_nodes = tdata.get("nodes") or []
    raw_edges = tdata.get("edges") or []
    if not raw_nodes:
        return {
            "total_nodes": 0,
            "total_edges": 0,
            "total_enterprise_paths": 0,
            "enterprise_paths": [],
            "truncated": False,
        }

    node_meta: dict[str, dict[str, Any]] = {}
    adj: dict[str, list[tuple[str, str]]] = {}

    for node in raw_nodes:
        if not isinstance(node, dict) or not node.get("id"):
            continue
        nid = str(node["id"])
        props = node.get("properties") if isinstance(node.get("properties"), dict) else {}
        merged = {**props, **node}
        display_name = str(
            merged.get("name") or props.get("name") or props.get("creditcode") or nid
        ).strip()
        merged["_display_name"] = display_name
        node_meta[nid] = merged
        adj.setdefault(nid, [])

    for edge in raw_edges:
        if not isinstance(edge, dict):
            continue
        src = str(edge.get("source") or "").strip()
        dst = str(edge.get("target") or "").strip()
        if not src or not dst or src not in node_meta or dst not in node_meta:
            continue
        label = _format_edge_label(edge)
        adj[src].append((dst, label))
        adj[dst].append((src, label))

    root_id = None
    clean_root = (root_name or "").strip()
    clean_cc = (root_credit_code or "").strip().upper()
    for nid, meta in node_meta.items():
        props = meta.get("properties") if isinstance(meta.get("properties"), dict) else {}
        if clean_cc and str(props.get("creditcode") or "").strip().upper() == clean_cc:
            root_id = nid
            break
    if root_id is None and clean_root:
        for nid, meta in node_meta.items():
            if meta["_display_name"] == clean_root:
                root_id = nid
                break
    if root_id is None:
        # 兜底：选 innode=="true" 的企业节点
        for nid, meta in node_meta.items():
            if str(meta.get("innode") or "").lower() == "true":
                root_id = nid
                break

    if root_id is None:
        return {
            "total_nodes": len(node_meta),
            "total_edges": len(raw_edges),
            "total_enterprise_paths": 0,
            "enterprise_paths": [],
            "truncated": False,
            "note": "图谱中未定位到查询主体节点",
        }

    # 纯 Python BFS 计算 root_id 到所有节点的最短路径
    parent: dict[str, tuple[str, str] | None] = {root_id: None}
    depth_map: dict[str, int] = {root_id: 0}
    q: deque[str] = deque([root_id])
    while q:
        cur = q.popleft()
        cur_d = depth_map[cur]
        for nxt, rel in adj.get(cur, ()):
            if nxt not in parent:
                parent[nxt] = (cur, rel)
                depth_map[nxt] = cur_d + 1
                q.append(nxt)

    paths: list[dict[str, Any]] = []
    for nid, meta in node_meta.items():
        if nid == root_id or nid not in parent:
            continue
        if str(meta.get("type") or "").strip() != "1":
            continue
        # 回溯路径
        chain: list[tuple[str, str | None]] = []
        cursor: str | None = nid
        while cursor is not None:
            p_info = parent.get(cursor)
            if p_info is None:
                chain.append((node_meta[cursor]["_display_name"], None))
                cursor = None
            else:
                prev_id, rel = p_info
                chain.append((node_meta[cursor]["_display_name"], rel))
                cursor = prev_id
        chain.reverse()
        seg = [chain[0][0]]
        segments: list[dict[str, str]] = []
        for idx_node, (node_name, rel) in enumerate(chain[1:], start=1):
            rel_text = rel or "关联"
            seg.append(f"-({rel_text})-{node_name}")
            segments.append(
                {
                    "source": chain[idx_node - 1][0],
                    "relation": rel_text,
                    "target": node_name,
                }
            )

        props = meta.get("properties") if isinstance(meta.get("properties"), dict) else {}
        paths.append(
            {
                "target_ent": meta["_display_name"],
                "credit_code": props.get("creditcode") or meta.get("creditcode"),
                "ent_status": props.get("entstatus") or meta.get("entstatus"),
                "hops": depth_map[nid],
                "path": "".join(seg),
                "segments": segments,
            }
        )

    paths.sort(key=lambda item: (item["hops"], item["target_ent"]))
    return {
        "total_nodes": len(node_meta),
        "total_edges": len(raw_edges),
        "total_enterprise_paths": len(paths),
        "enterprise_paths": paths[:top_n],
        "truncated": len(paths) > top_n,
    }


def extract_beneficial_owners(tdata: dict[str, Any]) -> list[dict[str, Any]]:
    """从 002011 受益所有人 TDATA 中提取自然人/受益所有人清单。"""
    raw_nodes = tdata.get("nodes") or []
    raw_edges = tdata.get("edges") or []
    positions_by_node: dict[str, list[str]] = {}
    for edge in raw_edges:
        if not isinstance(edge, dict):
            continue
        src = str(edge.get("source") or "").strip()
        props = edge.get("properties") if isinstance(edge.get("properties"), dict) else {}
        pos = str(props.get("position_desc") or "").strip()
        if src and pos and pos != "-":
            positions_by_node.setdefault(src, [])
            if pos not in positions_by_node[src]:
                positions_by_node[src].append(pos)

    owners: list[dict[str, Any]] = []
    for node in raw_nodes:
        if not isinstance(node, dict):
            continue
        props = node.get("properties") if isinstance(node.get("properties"), dict) else {}
        is_syr = str(props.get("isSYR") or "").strip().lower() == "true"
        if not is_syr:
            continue
        nid = str(node.get("id") or "")
        owners.append(
            {
                "name": str(props.get("name") or node.get("name") or "").strip(),
                "syr_type": props.get("SYRtype"),
                "share_ratio": props.get("cgzb"),
                "positions": positions_by_node.get(nid, []),
            }
        )
    return owners


_PATH_SEGMENT_RE = re.compile(r"-\(([^()]+)\)-")

_ECHARTS_CATEGORIES: list[dict[str, Any]] = [
    {"name": "核心企业", "itemStyle": {"color": "#1d4ed8"}},
    {"name": "投资关联", "itemStyle": {"color": "#059669"}},
    {"name": "任职关联", "itemStyle": {"color": "#d97706"}},
    {"name": "疑似同电话", "itemStyle": {"color": "#7c3aed"}},
    {"name": "疑似同地址", "itemStyle": {"color": "#dc2626"}},
]


def _classify_relation_category(rel_label: str) -> int:
    if "疑似同电话" in rel_label:
        return 3
    if "疑似同地址" in rel_label:
        return 4
    if "任职" in rel_label:
        return 2
    return 1


def build_echarts_graph_option(
    root_name: str,
    genealogy: dict[str, Any],
    max_nodes: int = 40,
    layer: int = 2,
) -> dict[str, Any]:
    """基于 build_genealogy_summary 结果生成标准 ECharts 力导向关系图配置。"""
    safe_max = max(2, int(max_nodes))
    root_display = (root_name or "").strip() or "核心企业"
    paths = genealogy.get("enterprise_paths") or []
    # 确保按层数升序，节点超限时优先保留近层节点
    sorted_paths = sorted(paths, key=lambda p: (int(p.get("hops") or 1), str(p.get("target_ent") or "")))

    nodes_map: dict[str, dict[str, Any]] = {}
    links: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str]] = set()

    def _ensure_node(name: str, category_idx: int, hop_depth: int) -> bool:
        if name in nodes_map:
            return True
        if len(nodes_map) >= safe_max:
            return False
        size = 48 if category_idx == 0 else (34 if hop_depth <= 1 else 26)
        nodes_map[name] = {
            "name": name,
            "category": category_idx,
            "symbolSize": size,
            "draggable": True,
        }
        return True

    _ensure_node(root_display, 0, 0)

    for item in sorted_paths:
        if len(nodes_map) >= safe_max:
            break
        raw_segments = item.get("segments")
        triples: list[tuple[str, str, str]] = []
        if isinstance(raw_segments, list) and raw_segments:
            for seg_item in raw_segments:
                if not isinstance(seg_item, dict):
                    continue
                s_name = str(seg_item.get("source") or "").strip()
                r_label = str(seg_item.get("relation") or "关联").strip() or "关联"
                t_name = str(seg_item.get("target") or "").strip()
                if s_name and t_name:
                    triples.append((s_name, r_label, t_name))
        else:
            path_str = str(item.get("path") or "").strip()
            if path_str:
                parts = _PATH_SEGMENT_RE.split(path_str)
                if len(parts) >= 3 and len(parts) % 2 == 1:
                    for idx in range(1, len(parts), 2):
                        s_name = parts[idx - 1].strip()
                        r_label = parts[idx].strip() or "关联"
                        t_name = parts[idx + 1].strip()
                        if s_name and t_name:
                            triples.append((s_name, r_label, t_name))

        if not triples:
            continue
        start_name = triples[0][0] or root_display
        if start_name not in nodes_map and not _ensure_node(start_name, 0 if start_name == root_display else 1, 0):
            continue

        for hop_depth, (src_name, rel_label, dst_name) in enumerate(triples, start=1):
            if src_name not in nodes_map:
                break
            cat_idx = _classify_relation_category(rel_label)
            if not _ensure_node(dst_name, cat_idx, hop_depth):
                break
            edge_key = (src_name, dst_name, rel_label)
            if edge_key not in seen_edges:
                seen_edges.add(edge_key)
                links.append(
                    {
                        "source": src_name,
                        "target": dst_name,
                        "value": rel_label,
                        "label": {"show": True, "formatter": rel_label},
                    }
                )

    total_nodes = int(genealogy.get("total_nodes") or len(nodes_map))
    total_edges = int(genealogy.get("total_edges") or len(links))
    date_str = datetime.now(_SHANGHAI_TZ).strftime("%Y-%m-%d")

    return {
        "title": {
            "text": f"{root_display} 企业关系图谱",
            "subtext": f"{layer}层穿透 · {total_nodes}节点/{total_edges}条边 | 数据来源：如E查 | 制表：{date_str}",
            "left": "center",
            "top": 8,
            "itemGap": 6,
        },
        "tooltip": {"trigger": "item"},
        "legend": [{"data": [c["name"] for c in _ECHARTS_CATEGORIES], "bottom": 0}],
        "series": [
            {
                "type": "graph",
                "layout": "force",
                "top": 72,
                "roam": True,
                "draggable": True,
                "layoutAnimation": False,
                "edgeSymbol": ["circle", "arrow"],
                "edgeSymbolSize": [4, 8],
                "label": {"show": True, "position": "right"},
                "edgeLabel": {"show": True, "fontSize": 11, "formatter": "{c}"},
                "force": {"repulsion": 180, "gravity": 0.18, "edgeLength": [70, 130]},
                "categories": _ECHARTS_CATEGORIES,
                "data": list(nodes_map.values()),
                "links": links,
            }
        ],
    }
