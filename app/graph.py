"""闭环搜索：从发起人玩具出发，在“还能参加征询”的玩具构成的有向图中，
找人数（节点数）最少的闭环。

图的边：玩具 T 属于某户，该户登记的愿收编号为 W，则有有向边 T -> W。
每户只登记一个愿收编号，因此每个节点出度至多 1；这里仍按邻接表 + BFS
实现通用的“经过指定起点的最短有向环”搜索，保证“人数最少”的语义成立。

返回的环节点顺序即交换顺序（position 0 为发起人带来的玩具）：
    cycle = [T0, T1, ..., Tk-1]，其中 T_i 的愿收 = T_{(i+1) mod k}。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass


@dataclass
class CycleSearchResult:
    found: bool
    cycle: list[str] | None = None          # 最短闭环上的玩具编号（含起点，不含重复的回到起点）
    reason: str | None = None               # 找不到时的人话原因
    trace: list[str] | None = None          # 从起点沿愿收链走过的轨迹，便于解释


def build_adjacency(rows: list[dict]) -> tuple[dict[str, list[str]], dict[str, dict]]:
    """从玩具行构造邻接表。

    只把 ``status == 'available'`` 的玩具视为“还能参加征询”的节点；
    目标玩具若不存在或不可参加，则不生成边（链路在该处断开）。
    """
    by_no = {r["toy_no"]: r for r in rows}
    adj: dict[str, list[str]] = {r["toy_no"]: [] for r in rows if r["status"] == "available"}
    for r in rows:
        if r["status"] != "available":
            continue
        target = r["wanted_toy_no"]
        target_row = by_no.get(target)
        if target_row is not None and target_row["status"] == "available":
            adj[r["toy_no"]].append(target)
    return adj, by_no


def _reconstruct_path(parent: dict[str, str | None], start: str, end: str) -> list[str]:
    path = [end]
    cur = end
    while cur != start:
        cur = parent[cur]  # type: ignore[assignment]
        path.append(cur)
    path.reverse()
    return path


def shortest_cycle_through(start: str, adj: dict[str, list[str]]) -> list[str] | None:
    """BFS 求经过 ``start`` 的最短有向环。

    做法：从 start 做 BFS，若在扩展节点 u 时发现边 u -> start，
    则 ``start -> ... -> u -> start`` 构成一个环。BFS 按距离递增扩展，
    第一次遇到的闭合边对应边数最少（即人数最少）的环。
    自环（start -> start）按“不是真实交换”排除（至少 2 户）。
    """
    if start not in adj:
        return None

    dist = {start: 0}
    parent: dict[str, str | None] = {start: None}
    queue: deque[str] = deque([start])

    while queue:
        u = queue.popleft()
        for v in adj.get(u, []):
            if v == start:
                cycle_nodes = _reconstruct_path(parent, start, u)  # [start, ..., u]
                if len(cycle_nodes) >= 2:  # 排除一户自环
                    return cycle_nodes
                # 自环：跳过，继续找更长的环
                continue
            if v not in dist:
                dist[v] = dist[u] + 1
                parent[v] = u
                queue.append(v)
    return None


def explain_chain(start: str, adj: dict[str, list[str]], by_no: dict[str, dict]) -> tuple[list[str], str]:
    """沿唯一出边追踪，给出“为什么凑不成”的解释和轨迹。"""
    trace: list[str] = []
    seen: dict[str, int] = {}
    cur: str | None = start
    while cur is not None and cur not in seen:
        seen[cur] = len(trace)
        trace.append(cur)
        nxts = adj.get(cur, [])
        cur = nxts[0] if nxts else None

    if cur is None:
        last = trace[-1]
        last_row = by_no.get(last)
        wanted = last_row["wanted_toy_no"] if last_row else "?"
        target = by_no.get(wanted)
        if target is None:
            reason = (
                f"从发起人玩具 {start} 沿愿收链走到 {last}（{last_row['name'] if last_row else ''}），"
                f"但其愿收编号 {wanted} 尚未在本站登记，链路断开，无法闭合。"
            )
        elif target["status"] == "held":
            reason = (
                f"从发起人玩具 {start} 沿愿收链走到 {last}，其愿收的 {wanted}（{target['name']}）"
                f"正被征询 {target['held_by_inquiry_no']} 暂留，暂时不能参加新征询，链路断开。"
            )
        elif target["status"] == "exchanged":
            reason = (
                f"从发起人玩具 {start} 沿愿收链走到 {last}，其愿收的 {wanted}（{target['name']}）"
                f"已被征询 {target['exchanged_by_inquiry_no']} 换走，链路断开。"
            )
        else:
            reason = f"从发起人玩具 {start} 的愿收链在 {last} 之后没有可继续的玩具，无法闭合。"
        return trace, reason

    # 轨迹进入了一个重复节点 cur（非起点）：进入了不经过发起人的环
    if cur != start:
        loop = trace[seen[cur]:] + [cur]
        reason = (
            f"从发起人玩具 {start} 沿愿收链为 {' -> '.join(trace)}，"
            f"随后进入由 {' -> '.join(loop)} 组成的闭环；该闭环不经过发起人 {start}，"
            f"因此无法组成“从发起人出发”的交换闭环。"
        )
        return trace, reason

    # 理论上 shortest_cycle_through 应已找到；兜底
    return trace, f"从发起人玩具 {start} 可以回到起点，但未找到满足条件的多人闭环。"


def find_cycle_for_initiator(initiator_toy_no: str, rows: list[dict]) -> CycleSearchResult:
    """对外主入口：给定发起人玩具编号与全部玩具行，返回最短闭环或失败解释。"""
    adj, by_no = build_adjacency(rows)
    start_row = by_no.get(initiator_toy_no)
    if start_row is None:
        return CycleSearchResult(False, reason=f"发起人玩具编号 {initiator_toy_no} 不存在。")
    if start_row["status"] == "held":
        return CycleSearchResult(
            False,
            reason=f"发起人玩具 {initiator_toy_no}（{start_row['name']}）正被征询 "
                   f"{start_row['held_by_inquiry_no']} 暂留，不能再发起新的征询。",
            trace=[initiator_toy_no],
        )
    if start_row["status"] == "exchanged":
        return CycleSearchResult(
            False,
            reason=f"发起人玩具 {initiator_toy_no}（{start_row['name']}）已在征询 "
                   f"{start_row['exchanged_by_inquiry_no']} 中完成交接，不能再次发起征询。",
            trace=[initiator_toy_no],
        )

    cycle = shortest_cycle_through(initiator_toy_no, adj)
    if cycle is not None:
        return CycleSearchResult(True, cycle=cycle)

    trace, reason = explain_chain(initiator_toy_no, adj, by_no)
    return CycleSearchResult(False, reason=reason, trace=trace)
