"""BGP 状态引擎：维护两台路由器的 RIB、Graceful Shutdown 状态与备用通告。

选路规则（确定性的简化 BGP best-path）：
1. 只看有效表项（备用通告被撤回的表项直接剔除）；
2. 比本地优先级 local_pref，越大越优（GSHUT 会把本端转发表中
   主用线路径的 local_pref 降到 20）；
3. local_pref 相同则比链路 metric，越小越优（基线 primary=10 < backup=20）。

关键正确性机制：按方向独立的选路代数 `route_generation`。

- 每个试包方向（源路由器 × 对端前缀）各自持有一个单调递增代数；
- 任何操作（采纳/解除 GSHUT、撤回/恢复备用通告）之后，**只有最优路由
  实际发生变化（换了线，或变为无有效路由）的方向**，其代数才 +1；
- 未受影响的方向代数不变，其已收到和仍在途的试包结果继续有效，
  不会因为别的方向换线而被要求重测；
- 同一方向先换线再切回，也会经历两次代数递增，切换前发出的旧结果
  代数落后，依旧作废，不能被复用。
"""

import threading
from typing import Dict, List, Optional, Tuple

from . import topology as topo


class RibEntry:
    def __init__(self, router: str, prefix: str, link: str):
        self.router = router
        self.prefix = prefix
        self.link = link
        self.backup_active = True  # 备用通告是否有效（仅 backup 表项可被撤回）

    def local_pref(self, gshut: bool) -> int:
        # GSHUT 是本端出口策略：降的是本端转发表里主用线的优先级
        if gshut and self.link == "primary":
            return topo.GSHUT_LOCAL_PREF
        return topo.BASE_LOCAL_PREF

    def as_dict(self, gshut: bool) -> dict:
        return {
            "link": self.link,
            "link_label": topo.LINK_META[self.link]["label"],
            "local_pref": self.local_pref(gshut),
            "metric": topo.LINK_META[self.link]["metric"],
            "active": self.backup_active,
        }


class BgpEngine:
    def __init__(self):
        self._lock = threading.RLock()
        # 每台路由器对每个对端前缀持有 primary / backup 两条表项
        self.rib: Dict[str, Dict[str, Dict[str, RibEntry]]] = {}
        self.gshut: Dict[str, bool] = {"A": False, "B": False}
        # 按方向独立的选路代数与当前最优线路：key = "router:prefix"
        self.route_generation: Dict[str, int] = {}
        self._best_links: Dict[str, Optional[str]] = {}
        self._build_initial_rib()

    def _build_initial_rib(self):
        for router in topo.SITES:
            self.rib[router] = {}
            for prefix in topo.remote_prefixes(router):
                self.rib[router][prefix] = {
                    link: RibEntry(router, prefix, link) for link in topo.LINKS
                }
                key = self._key(router, prefix)
                # 基线最优路由为 primary，代数从 0 起
                self._best_links[key] = "primary"
                self.route_generation[key] = 0

    @staticmethod
    def _key(router: str, prefix: str) -> str:
        return f"{router}:{prefix}"

    def _refresh_directions(self, directions: List[Tuple[str, str]]) -> List[str]:
        """重新计算受影响方向的最优路由；实际换线的方向代数 +1。

        返回代数发生递增的方向 key 列表。
        """
        bumped: List[str] = []
        for router, prefix in directions:
            key = self._key(router, prefix)
            route = self._best_route_locked(router, prefix)
            new_link = route["link"] if route is not None else None
            if self._best_links.get(key) != new_link:
                self._best_links[key] = new_link
                self.route_generation[key] += 1
                bumped.append(key)
        return bumped

    # ---------------- Graceful Shutdown ----------------

    def set_gshut(self, router: str, enabled: bool) -> dict:
        with self._lock:
            if router not in self.gshut:
                raise KeyError(router)
            if self.gshut[router] == enabled:
                return {"changed": False, "bumped_directions": []}
            self.gshut[router] = enabled
            # GSHUT 是本端出口策略，只影响本路由器发出的方向
            directions = [(router, p) for p in topo.remote_prefixes(router)]
            bumped = self._refresh_directions(directions)
            return {"changed": True, "bumped_directions": bumped}

    # ---------------- 备用通告撤回 / 恢复 ----------------

    def set_backup_route(self, router: str, prefix: str, active: bool) -> dict:
        # 主用线不提供撤回入口，因此这里的备用通告始终只是“降级为备份”，
        # 撤回后流量回到主用线，不会产生无路由黑洞
        with self._lock:
            entry = self.rib[router][prefix]["backup"]
            if entry.backup_active == active:
                return {"changed": False, "bumped_directions": []}
            entry.backup_active = active
            # 只可能影响这一个方向
            bumped = self._refresh_directions([(router, prefix)])
            return {"changed": True, "bumped_directions": bumped}

    # ---------------- 选路 ----------------

    def _effective_entries(self, router: str, prefix: str) -> List[RibEntry]:
        return [e for e in self.rib[router][prefix].values() if e.backup_active]

    def _best_route_locked(self, router: str, prefix: str) -> Optional[dict]:
        candidates = self._effective_entries(router, prefix)
        if not candidates:
            return None
        gshut = self.gshut[router]
        best = min(
            candidates,
            key=lambda e: (-e.local_pref(gshut), topo.LINK_META[e.link]["metric"]),
        )
        return {
            "router": router,
            "prefix": prefix,
            "link": best.link,
            "local_pref": best.local_pref(gshut),
            "generation": self.route_generation[self._key(router, prefix)],
        }

    def best_route(self, router: str, prefix: str) -> Optional[dict]:
        """返回该路由器到指定前缀当前最优路由；无有效表项时返回 None。"""
        with self._lock:
            return self._best_route_locked(router, prefix)

    def generation_of(self, router: str, prefix: str) -> int:
        """某个试包方向当前的选路代数（仅该方向换线时才会递增）。"""
        with self._lock:
            return self.route_generation[self._key(router, prefix)]

    def snapshot(self) -> dict:
        """供网页 / API 使用的全量状态快照。"""
        with self._lock:
            return {
                "route_generations": dict(self.route_generation),
                "gshut": dict(self.gshut),
                "links": topo.LINK_META,
                "sites": {
                    r: {
                        "name": cfg["name"],
                        "subnets": [dict(s) for s in cfg["subnets"]],
                        "collector_port": cfg["collector_port"],
                    }
                    for r, cfg in topo.SITES.items()
                },
                "rib": {
                    router: {
                        prefix: {
                            "entries": [e.as_dict(self.gshut[router]) for e in entries.values()],
                            "best_link": self._best_links[self._key(router, prefix)],
                            "generation": self.route_generation[self._key(router, prefix)],
                        }
                        for prefix, entries in prefixes.items()
                    }
                    for router, prefixes in self.rib.items()
                },
            }
