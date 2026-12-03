"""真实 UDP 试包器。

数据流（全部绑定 127.0.0.1，容器内闭环）：

    源端发送 socket ──请求包──▶ 对端 collector 端口
                                   │ collector 线程按 payload 中的目标
                                   │ 业务网段转发到该网段的 receiver 端口
                                   ▼
                          receiver 端口（模拟业务网段主机）
                                   │ 模拟回执延迟后回送应答包
                                   ▼
    源端 collector 端口 ◀──应答包──┘
    （collector 线程核对 probe_id 与该方向的选路代数，逐包判定实收线路/超时/作废）

关键正确性规则：
- 发出试包的瞬间向 BgpEngine 查询最优路由，包上记录当时**该方向**的选路代数
  generation；
- 只有该方向实际换线（最优路由变化）时其代数才自增；别的方向换线不影响本
  方向在途/已收的结果。回执返回时若包代数 ≠ 该方向当前代数，标记为 stale
  （旧路由作废的迟到回执），不能算通过，该方向必须重测；
- 同代数但回执晚于 1000ms 超时阈值到达，先判 timeout，回执到后改判 late，
  同样不算通过；
- 超过 timeout 未收到应答标记 timeout；无有效路由则根本不发包（no_route）。

结果保存分两层：
- `records`：逐包明细，内部最多保留 MAX_RECORDS 条，页面只展示最近 100 条；
- `_latest`：按方向单独维护的最新结果，不随明细滚动而丢失。即使某方向的
  最新试包已滚出明细表，停线判定仍按它的真实状态计算，也不会因为反复测试
  其它方向而被挤成“未测”。
"""

import json
import threading
import time
import uuid
from typing import Dict, List, Optional

from . import topology as topo
from .engine import BgpEngine

LOOPBACK = "127.0.0.1"
MAX_RECORDS = 200
DETAIL_PAGE_SIZE = 100
# 超时记录在在途表中的保留时长（毫秒）：期间收到的迟到回执可被标记为 late/stale
LATE_PURGE_MS = 60000


class Prober:
    def __init__(self, engine: BgpEngine):
        self.engine = engine
        self._lock = threading.RLock()
        self.records: List[dict] = []
        self._flight: Dict[str, dict] = {}
        # 按方向（"router:prefix"）维护的最新结果，独立于 records 的滚动裁剪
        self._latest: Dict[str, dict] = {}
        self._sockets = []
        self._timers = []
        self._closed = False
        self._open_sockets()
        self._start_threads()

    # ---------------- socket 初始化 ----------------

    def _make_socket(self, port: int, role: str):
        import socket

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((LOOPBACK, port))
        self._sockets.append(sock)
        thread = threading.Thread(
            target=self._recv_loop, args=(sock, role), daemon=True, name=f"udp-{role}-{port}"
        )
        thread.start()

    def _open_sockets(self):
        # 每个业务网段一个 receiver 端口（模拟网段主机）
        for prefix, port in topo.PREFIX_RECV_PORT.items():
            self._make_socket(port, f"recv:{prefix}")
        # 每台路由器一个 collector 端口（试包请求与应答的入口）
        for site, cfg in topo.SITES.items():
            self._make_socket(cfg["collector_port"], f"collector:{site}")

    def _start_threads(self):
        threading.Thread(target=self._sweeper_loop, daemon=True, name="probe-sweeper").start()

    def close(self):
        self._closed = True
        for sock in self._sockets:
            try:
                sock.close()
            except OSError:
                pass

    # ---------------- 收发线程 ----------------

    def _recv_loop(self, sock, role: str):
        while not self._closed:
            try:
                data, _addr = sock.recvfrom(4096)
            except OSError:
                return
            try:
                msg = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if role.startswith("collector:"):
                self._handle_collector(sock, role.split(":", 1)[1], msg)
            else:
                self._handle_receiver(sock, role.split(":", 1)[1], msg)

    def _handle_collector(self, sock, site: str, msg: dict):
        phase = msg.get("phase")
        if phase == "request":
            # 入站请求：按目标业务网段转发到对应 receiver 端口（模拟入线后送到主机）
            target_port = topo.PREFIX_RECV_PORT.get(msg.get("prefix", ""))
            if target_port is not None:
                sock.sendto(json.dumps(msg).encode("utf-8"), (LOOPBACK, target_port))
        elif phase == "reply":
            probe_id = msg.get("probe_id")
            with self._lock:
                rec = self._flight.get(probe_id)
                if rec is None:
                    return  # 已清理的超老记录，回执丢弃
                # 只与该方向自己的选路代数比对：其它方向换线不影响本回执
                current_gen = self.engine.generation_of(rec["router"], rec["prefix"])
                rec["recv_ts"] = time.time()
                rec["rtt_ms"] = round((rec["recv_ts"] - rec["send_ts"]) * 1000, 1)
                if rec["gen"] != current_gen:
                    # 该方向选路已变化（哪怕又切了回来）：旧路由时代发出的
                    # 迟到回执不能算通过
                    rec["status"] = "stale"
                elif rec.get("timed_out"):
                    # 同代数但回执在超时之后才到：保留超时结论，标注迟到
                    rec["status"] = "late"
                else:
                    rec["status"] = "received"
                # 终态后离开在途表
                if rec["status"] in ("received", "stale", "late"):
                    self._flight.pop(probe_id, None)

    def _handle_receiver(self, sock, prefix: str, msg: dict):
        if msg.get("phase") != "request" or msg.get("prefix") != prefix:
            return
        # 模拟业务网段主机：延迟后回送应答包到源端 collector
        delay = float(msg.get("reply_delay_ms", 0)) / 1000.0
        reply = dict(msg)
        reply["phase"] = "reply"
        target_port = topo.SITES[msg["router"]]["collector_port"]

        def _send():
            if self._closed:
                return
            try:
                sock.sendto(json.dumps(reply).encode("utf-8"), (LOOPBACK, target_port))
            except OSError:
                pass

        if delay > 0:
            timer = threading.Timer(delay, _send)
            timer.daemon = True
            with self._lock:
                # 顺带清理已完成的定时器，避免列表无限增长
                self._timers = [t for t in self._timers if t.is_alive()]
                self._timers.append(timer)
            timer.start()
        else:
            _send()

    def _sweeper_loop(self):
        while not self._closed:
            time.sleep(topo.SWEEPER_INTERVAL_S)
            now = time.time()
            with self._lock:
                for rec in list(self._flight.values()):
                    age_ms = (now - rec["send_ts"]) * 1000
                    if rec["status"] == "inflight" and age_ms >= rec["timeout_ms"]:
                        # 先落超时结论，但保留在途表一段时间以接住迟到回执
                        rec["status"] = "timeout"
                        rec["timed_out"] = True
                        rec["recv_ts"] = now
                    elif rec.get("timed_out") and age_ms >= LATE_PURGE_MS:
                        self._flight.pop(rec["id"], None)

    # ---------------- 发起试包 ----------------

    def send_probe(self, router: str, prefix: str, reply_delay_ms: int = 0) -> dict:
        import socket

        if prefix not in topo.PREFIX_RECV_PORT:
            raise KeyError(prefix)
        if router not in topo.SITES:
            raise KeyError(router)

        route = self.engine.best_route(router, prefix)
        base = {
            "id": uuid.uuid4().hex,
            "router": router,
            "prefix": prefix,
            "delay_ms": reply_delay_ms,
            "timeout_ms": topo.PROBE_TIMEOUT_MS,
            "send_ts": time.time(),
            "recv_ts": None,
            "rtt_ms": None,
        }
        if route is None:
            # 无有效路由：不发任何包，直接记录失败
            rec = dict(
                base, line=None,
                gen=self.engine.generation_of(router, prefix),
                status="no_route",
            )
            with self._lock:
                self._append(rec)
            return rec

        rec = dict(base, line=route["link"], gen=route["generation"], status="inflight")
        msg = {
            "probe_id": rec["id"],
            "phase": "request",
            "router": router,
            "prefix": prefix,
            "gen": rec["gen"],
            "line": rec["line"],
            "reply_delay_ms": reply_delay_ms,
        }
        with self._lock:
            self._flight[rec["id"]] = rec
            self._append(rec)

        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sender.sendto(
                json.dumps(msg).encode("utf-8"),
                (LOOPBACK, topo.SITES[topo.PREFIX_OWNER[prefix]]["collector_port"]),
            )
        finally:
            sender.close()
        return dict(rec)

    def _append(self, rec: dict):
        """同时写入滚动明细与按方向最新结果表。

        两者独立保存：明细裁剪只影响 `records`，`_latest` 始终保留每个方向
        最近一次试包（含在途/超时后等待迟到回执的记录），停线判定永远基于
        真实最新状态，而不是明细里还能看到的记录。
        """
        self.records.append(rec)
        if len(self.records) > MAX_RECORDS:
            self.records = self.records[-MAX_RECORDS:]
        self._latest[f"{rec['router']}:{rec['prefix']}"] = rec

    # ---------------- 结果汇总 ----------------

    def latest_by_direction(self) -> dict:
        with self._lock:
            return dict(self._latest)

    def readiness(self) -> dict:
        """逐方向判定：最新结果必须是该方向当前选路代数下、经备用线实收。"""
        latest = self.latest_by_direction()
        items = []
        all_ok = True
        for router, prefix in topo.all_directions():
            key = f"{router}:{prefix}"
            rec = latest.get(key)
            current_gen = self.engine.generation_of(router, prefix)
            ok = bool(
                rec
                and rec["status"] == "received"
                and rec["gen"] == current_gen
                and rec["line"] == "backup"
            )
            all_ok &= ok
            if rec is None:
                reason = "尚未试包"
            elif rec["gen"] != current_gen:
                reason = "该方向选路已变化，旧结果作废，须重测"
            elif rec["status"] == "inflight":
                reason = "试包进行中"
            elif rec["status"] == "timeout":
                reason = "回执超时，须重测"
            elif rec["status"] == "late":
                reason = "回执在超时后才到达，不算通过，须重测"
            elif rec["status"] == "stale":
                reason = "迟到的旧路由回执，须重测"
            elif rec["status"] == "no_route":
                reason = "无有效路由"
            elif rec["line"] != "backup":
                reason = f"实收线路为{topo.LINK_META[rec['line']]['label']}，未切到备用线"
            else:
                reason = "经备用线实收"
            items.append(
                {
                    "router": router,
                    "prefix": prefix,
                    "label": topo.PREFIX_LABEL[prefix],
                    "ok": ok,
                    "reason": reason,
                    "generation": current_gen,
                    "record": rec,
                }
            )
        return {
            "can_shut": all_ok,
            "items": items,
            "summary": "所有网段最新有效结果均经备用线实收，可停主用线检修"
            if all_ok
            else "仍有网段未满足停线条件，禁止停线",
        }

    def snapshot(self) -> dict:
        with self._lock:
            return {
                # 明细表始终只列全局最近 100 条；判定用的最新结果另存于 latest
                "records": list(self.records[-DETAIL_PAGE_SIZE:]),
                "latest": self.latest_by_direction(),
                "readiness": self.readiness(),
                "timeout_ms": topo.PROBE_TIMEOUT_MS,
            }
