"""端到端自测：启动 uvicorn 子进程后，通过 HTTP API 演练全部要求场景。

运行：python3 tests/self_test.py
仅使用标准库；默认端口 8011，可用 BGP_DRILL_PORT 环境变量覆盖。

覆盖场景：
1. 基线：两端四个方向试包均经主用线 primary 实收，停线判定为不允许；
2. 两端先后采纳 GSHUT：先 A 后 B，每次切换后受影响网段的旧结果代数作废，
   全部重测后四方向均经备用线 backup 实收，停线判定放行；
3. 撤回 / 恢复备用通告：撤回后最优路由回到主用线，恢复后回到备用线，主用线始终接通；
4. 迟到回执：回执延迟 1500ms（>1000ms 超时阈值），先判超时，回执到后标记 late；
5. 旧代数回执：发出 1500ms 延迟包后立刻切换选路，回执到达时标记 stale，
   迟到的旧回包不能算通过，网段须重测后才重新满足停线条件。
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PORT = int(os.environ.get("BGP_DRILL_PORT", "8011"))
BASE = f"http://127.0.0.1:{PORT}"
ROOT = Path(__file__).resolve().parent.parent

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" —— {detail}" if detail else ""))
    (PASSED if cond else FAILED).append(name)


def api(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path, data=data, headers={"Content-Type": "application/json"},
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def wait_state(predicate, timeout=8.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = api("/api/state")
        if predicate(last):
            return last
        time.sleep(0.15)
    raise AssertionError("等待条件超时: " + json.dumps(last, ensure_ascii=False)[:400])


def wait_probe(prefix_router, statuses, timeout=8.0):
    key = f"{prefix_router[0]}:{prefix_router[1]}"

    def pred(st):
        rec = st["probes"]["latest"].get(key)
        return rec is not None and rec["status"] in statuses

    return wait_state(pred, timeout)["probes"]["latest"][key]


def dirs(st):
    return [(r, p) for r in ("A", "B") for p in st["engine"]["rib"][r]]


def probe_all(delay=0):
    st = api("/api/state")
    for r, p in dirs(st):
        api("/api/probe", {"router": r, "prefix": p, "reply_delay_ms": delay})


def best_links(st):
    return {f"{r}->{p}": st["engine"]["rib"][r][p]["best_link"] for r, p in dirs(st)}


def main():
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        # 等待服务起来
        for _ in range(50):
            try:
                api("/api/state")
                break
            except (urllib.error.URLError, ConnectionRefusedError):
                time.sleep(0.2)
        else:
            raise RuntimeError("uvicorn 启动失败")

        st = api("/api/state")
        check("初始 generation 为 0", st["engine"]["generation"] == 0)
        check("初始两端均未采纳 GSHUT",
              st["engine"]["gshut"] == {"A": False, "B": False})
        check("初始四方向最优路由均为 primary",
              all(v == "primary" for v in best_links(st).values()), str(best_links(st)))

        # ---------- 场景 1：基线试包 ----------
        probe_all()
        wait_state(lambda s: all(
            r["status"] == "received" for r in s["probes"]["latest"].values()))
        st = api("/api/state")
        check("基线四方向全部实收",
              all(r["status"] == "received" for r in st["probes"]["latest"].values()))
        check("基线实收线路均为 primary",
              all(r["line"] == "primary" for r in st["probes"]["latest"].values()))
        check("基线停线判定为不允许", st["probes"]["readiness"]["can_shut"] is False)
        check("基线各记录代数与当前代数一致(0)",
              all(r["gen"] == 0 for r in st["probes"]["latest"].values()))

        # ---------- 场景 2：两端先后采纳 GSHUT ----------
        api("/api/gshut", {"router": "A", "enabled": True})
        st = wait_state(lambda s: s["engine"]["generation"] == 1)
        check("PE-A 采纳 GSHUT 后 generation=1", st["engine"]["generation"] == 1)
        check("PE-A 出口最优路由全部切到 backup",
              all(st["engine"]["rib"]["A"][p]["best_link"] == "backup"
                  for p in st["engine"]["rib"]["A"]))
        check("PE-B 未采纳前仍走 primary",
              all(st["engine"]["rib"]["B"][p]["best_link"] == "primary"
                  for p in st["engine"]["rib"]["B"]))
        rd = api("/api/readiness")
        check("切换后 A 方向旧结果代数作废，判定原因提示须重测",
              all(it["reason"].endswith("须重测") for it in rd["items"] if it["router"] == "A"))
        check("切换后仍不允许停线", rd["can_shut"] is False)

        api("/api/gshut", {"router": "B", "enabled": True})
        st = wait_state(lambda s: s["engine"]["generation"] == 2)
        check("PE-B 随后采纳 GSHUT，generation=2", st["engine"]["generation"] == 2)
        check("两端最优路由全部切到 backup",
              all(v == "backup" for v in best_links(st).values()), str(best_links(st)))

        # 重测：所有方向重新试包
        probe_all()
        wait_state(lambda s: s["engine"]["generation"] == 2 and all(
            r["status"] == "received" and r["gen"] == 2 and r["line"] == "backup"
            for r in s["probes"]["latest"].values()))
        rd = api("/api/readiness")
        check("重测后四方向均经备用线实收(代数2)",
              all(it["ok"] for it in rd["items"]), rd["summary"])
        check("停线判定放行 can_shut=True", rd["can_shut"] is True)

        # ---------- 场景 3：撤回 / 恢复备用通告 ----------
        prefix_b1 = "10.11.1.0/24"
        api("/api/backup-route", {"router": "A", "prefix": prefix_b1, "active": False})
        st = wait_state(lambda s: s["engine"]["generation"] == 3)
        check("撤回 PE-A 到 B-NET1 的备用通告后 generation=3",
              st["engine"]["generation"] == 3)
        check("该方向最优路由回落到 primary（主用线保持接通）",
              st["engine"]["rib"]["A"][prefix_b1]["best_link"] == "primary")
        backup_entry = next(e for e in st["engine"]["rib"]["A"][prefix_b1]["entries"]
                            if e["link"] == "backup")
        check("RIB 中备用表项标记为 inactive", backup_entry["active"] is False)
        other = st["engine"]["rib"]["A"]["10.11.2.0/24"]["best_link"]
        check("其它方向不受影响仍为 backup", other == "backup", other)

        api("/api/probe", {"router": "A", "prefix": prefix_b1, "reply_delay_ms": 0})
        rec = wait_probe(("A", prefix_b1), {"received"})
        check("撤通告后试包仍可经主用线实收", rec["line"] == "primary" and rec["status"] == "received")
        check("撤通告后停线判定重新变为不允许",
              api("/api/readiness")["can_shut"] is False)

        api("/api/backup-route", {"router": "A", "prefix": prefix_b1, "active": True})
        st = wait_state(lambda s: s["engine"]["generation"] == 4)
        check("恢复备用通告后 generation=4 且最优路由回到 backup",
              st["engine"]["rib"]["A"][prefix_b1]["best_link"] == "backup")

        # ---------- 场景 4：迟到回执（同代数，超时后才到） ----------
        api("/api/probe", {"router": "A", "prefix": prefix_b1, "reply_delay_ms": 1500})
        rec = wait_probe(("A", prefix_b1), {"timeout"})
        check("延迟1500ms 先判定为 timeout", rec["status"] == "timeout")
        rec = wait_probe(("A", prefix_b1), {"late"})
        check("回执到达后改判 late（超时后迟到，不算通过）", rec["status"] == "late")
        check("迟到包记录的发出线路仍可追溯", rec["line"] == "backup")

        # ---------- 场景 5：旧代数迟到回执（stale） ----------
        api("/api/probe", {"router": "B", "prefix": "10.10.1.0/24", "reply_delay_ms": 1500})
        # 包还在途时立刻改变选路：解除 PE-B 的 GSHUT
        api("/api/gshut", {"router": "B", "enabled": False})
        st = wait_state(lambda s: s["engine"]["generation"] == 5)
        check("在途期间切换选路 generation=5", st["engine"]["generation"] == 5)
        rec = wait_probe(("B", "10.10.1.0/24"), {"stale", "timeout"}, timeout=9)
        # 回执 1.5s 到，超时阈值 1s：若先超时再到且代数不符，最终应为 stale
        rec = wait_probe(("B", "10.10.1.0/24"), {"stale"}, timeout=9)
        check("旧路由时代发出的迟到回执最终标记 stale", rec["status"] == "stale")
        check("stale 包代数(4)落后于当前代数(5)", rec["gen"] == 4)
        rd = api("/api/readiness")
        check("存在 stale 结果时不允许停线", rd["can_shut"] is False)

        # 恢复 GSHUT 并重测，停线条件重新满足
        api("/api/gshut", {"router": "B", "enabled": True})
        wait_state(lambda s: s["engine"]["generation"] == 6)
        probe_all()
        wait_state(lambda s: s["engine"]["generation"] == 6 and all(
            r["status"] == "received" and r["gen"] == 6 and r["line"] == "backup"
            for r in s["probes"]["latest"].values()))
        check("重测后停线条件重新满足", api("/api/readiness")["can_shut"] is True)

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    print("\n================ 自测汇总 ================")
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("失败项: " + "、".join(FAILED))
        sys.exit(1)
    print("全部通过 ✅")


if __name__ == "__main__":
    main()
