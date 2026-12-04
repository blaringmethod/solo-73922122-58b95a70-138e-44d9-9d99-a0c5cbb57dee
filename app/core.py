"""校勘核心逻辑：有据判定与调卷方案规划（纯函数，不碰数据库）。"""
from __future__ import annotations

from collections import defaultdict
from itertools import combinations


def attested_readings(reading_ids, citations, matched_ids):
    """返回"有据"条目 id 集合。

    规则：亲核相符（matched）的条目有据；能沿转引链（src 转引 dst，
    即 src 以 dst 为出处）追到有据条目的，也有据。互引成圈同样适用——
    这只是在引用图上做反向可达遍历，圈自然被覆盖。
    """
    reverse = defaultdict(list)  # dst -> [src]，即"谁转引了我"
    for src, dst in citations:
        reverse[dst].append(src)
    seen = set(matched_ids)
    stack = list(matched_ids)
    while stack:
        node = stack.pop()
        for src in reverse[node]:
            if src not in seen:
                seen.add(src)
                stack.append(src)
    return seen


def _forward_closure(start, adj):
    """从 start 沿转引方向可达的全部条目（含自身）。"""
    seen = {start}
    stack = [start]
    while stack:
        node = stack.pop()
        for nxt in adj[node]:
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def build_plan(reading_ids, citations, volumes, volume_entries, matched_ids,
               max_volumes, max_minutes):
    """规划调卷方案。

    参数：
        volumes: 尚未回报的卷，元素为 dict(id, label, minutes)。
        volume_entries: {volume_id: set(reading_id)}，只需含上述卷。
        max_volumes / max_minutes: 校勘员给的卷数与总调取时间上限。

    返回：
        有解: {"feasible": True,  "assignments": {volume_id: [reading_id, ...]},
               "unattested_before": [...]}
        无解: {"feasible": False, "reason": "uncoverable" | "limits", ...}

    选优目标（字典序）：总调取分钟数 -> 卷数 -> 待核条目总数。
    卷数最多 12，直接枚举子集；每个子集内用贪心集合覆盖挑待核条目。
    """
    attested = attested_readings(reading_ids, citations, matched_ids)
    unattested = [r for r in reading_ids if r not in attested]
    if not unattested:
        return {"feasible": True, "assignments": {}, "unattested_before": []}

    adj = defaultdict(list)
    for src, dst in citations:
        adj[src].append(dst)
    reach = {r: _forward_closure(r, adj) for r in unattested}

    # 剩余未核各卷合起来也核不到的条目：任何方案都救不了
    coverable_anywhere = set()
    for v in volumes:
        coverable_anywhere |= volume_entries.get(v["id"], set())
    uncoverable = sorted(r for r in unattested if not (reach[r] & coverable_anywhere))
    if uncoverable:
        return {"feasible": False, "reason": "uncoverable",
                "uncoverable_readings": uncoverable,
                "unattested_before": sorted(unattested)}

    best_score = None
    best_assignments = None
    for size in range(min(max_volumes, len(volumes)) + 1):
        for combo in combinations(range(len(volumes)), size):
            minutes = sum(volumes[i]["minutes"] for i in combo)
            if minutes > max_minutes:
                continue
            covered = set()
            for i in combo:
                covered |= volume_entries.get(volumes[i]["id"], set())
            # 该子集必须让每条未据条目都至少有一个可核出处
            if any(not (reach[r] & covered) for r in unattested):
                continue
            chosen_vols = [volumes[i] for i in combo]
            assignments = _greedy_cover(unattested, reach, covered,
                                        chosen_vols, volume_entries)
            n_items = sum(len(items) for items in assignments.values())
            score = (minutes, size, n_items)
            if best_score is None or score < best_score:
                best_score = score
                best_assignments = assignments
    if best_assignments is None:
        return {"feasible": False, "reason": "limits",
                "unattested_before": sorted(unattested)}
    return {"feasible": True, "assignments": best_assignments,
            "unattested_before": sorted(unattested)}


def _greedy_cover(unattested, reach, covered, chosen_vols, volume_entries):
    """贪心集合覆盖：为每条未据条目挑一个可核出处，再把出处分派到卷。

    每步选"能覆盖最多剩余未据条目"的出处；并列时优先选本身就是未据条目的
    （直接核它最省事），再按 id 取小者保证确定性。分派时优先放进当前待核
    条目最少的卷。
    """
    remaining = set(unattested)
    unattested_set = set(unattested)
    candidates = set()
    for r in unattested:
        candidates |= reach[r] & covered
    cover_of = {t: frozenset(r for r in unattested if t in reach[r])
                for t in candidates}
    chosen = []
    while remaining:
        best = max(candidates,
                   key=lambda t: (len(cover_of[t] & remaining),
                                  t in unattested_set, -t))
        chosen.append(best)
        candidates.discard(best)
        remaining -= cover_of[best]

    load = {v["id"]: 0 for v in chosen_vols}
    assignments = defaultdict(list)
    for target in chosen:
        vid = min((v["id"] for v in chosen_vols
                   if target in volume_entries.get(v["id"], set())),
                  key=lambda i: (load[i], i))
        assignments[vid].append(target)
        load[vid] += 1
    return {vid: sorted(items) for vid, items in assignments.items()}
