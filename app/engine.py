"""BGP 状态引擎：维护两台路由器的 RIB、Graceful Shutdown 状态与备用通告。

选路规则（确定性的简化 BGP best-path）：
1. 只看有效表项（备用通告被撤回的表项直接剔除）；
2. 比本地优先级 local_pref，越大越优（GSHUT 会把本端转发表中
   主用线路径的 local_pref 降到 20）；
3. local_pref 相同则比链路 metric，越小越优（基线 primary=10 < backup=20）。

任何影响转发结果的变化（采纳/解除 GSHUT、撤回/恢复备用通告）都会让
`route_generation` 自增：试包器据此判定在途旧包的回执已经作废。
"""

import threading
from typing import Dict, List, Optional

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
        self.route_generation = 0
        self._build_initial_rib()

    def _build_initial_rib(self):
        for router in topo.SITES:
            self.rib[router] = {}
            for prefix in topo.remote_prefixes(router):
                self.rib[router][prefix] = {
                    link: RibEntry(router, prefix, link) for link in topo.LINKS
                }

    def _bump(self):
        """选路相关状态发生变化：代数 +1。试包器在回执到达时比对代数作废在途旧包。"""
        self.route_generation += 1

    # ---------------- Graceful Shutdown ----------------

    def set_gshut(self, router: str, enabled: bool) -> dict:
        with self._lock:
            if router not in self.gshut:
                raise KeyError(router)
            if self.gshut[router] == enabled:
                return {"changed": False}
            self.gshut[router] = enabled
            self._bump()
            return {"changed": True}

    # ---------------- 备用通告撤回 / 恢复 ----------------

    def set_backup_route(self, router: str, prefix: str, active: bool) -> dict:
        # 主用线不提供撤回入口，因此这里的备用通告始终只是“降级为备份”，
        # 撤回后流量回到主用线，不会产生无路由黑洞
        with self._lock:
            entry = self.rib[router][prefix]["backup"]
            if entry.backup_active == active:
                return {"changed": False}
            entry.backup_active = active
            self._bump()
            return {"changed": True}

    # ---------------- 选路 ----------------

    def _effective_entries(self, router: str, prefix: str) -> List[RibEntry]:
        return [e for e in self.rib[router][prefix].values() if e.backup_active]

    def best_route(self, router: str, prefix: str) -> Optional[dict]:
        """返回该路由器到指定前缀当前最优路由；无有效表项时返回 None。"""
        with self._lock:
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
                "generation": self.route_generation,
            }

    def snapshot(self) -> dict:
        """供网页 / API 使用的全量状态快照。"""
        with self._lock:
            return {
                "generation": self.route_generation,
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
                            "best_link": (
                                self.best_route(router, prefix)["link"]
                                if self._effective_entries(router, prefix)
                                else None
                            ),
                        }
                        for prefix, entries in prefixes.items()
                    }
                    for router, prefixes in self.rib.items()
                },
            }
