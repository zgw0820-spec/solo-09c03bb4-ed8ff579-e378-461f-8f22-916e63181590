"""端到端自测：启动 uvicorn 子进程后，通过 HTTP API 演练全部要求场景。

运行：python3 tests/self_test.py
仅使用标准库；默认端口 8011，可用 BGP_DRILL_PORT 环境变量覆盖。

覆盖场景：
1. 基线：四个方向试包均经主用线 primary 实收，停线判定不允许；
2. 单端采纳 GSHUT：仅该端方向的代数 +1 并提示重测，另一端方向仍走原线、
   已收结果继续有效（不会被全局代数误伤）；
3. 单方向撤回/恢复备用通告：只有实际换线的那个方向代数 +1，其它三个方向
   判定依旧 ok，停线判定只卡住换线方向；
4. 迟到回执：同代数下 1500ms 回执先 timeout 后改判 late，不算通过；
5. 其它方向换线不影响在途包：A 方向在途时反复切换另一个方向，A 的回执
   仍判 received；只有本方向换线才会把在途/已收旧结果判 stale；
6. 先换线再切回：代数经历两次 +1，切换前的结果即使线路同名也不能复用，
   必须重测；
7. 无实际换线不增代数：备用通告已撤回（只剩主用线）时反复采纳/解除
   GSHUT，该方向最优线路不变，代数不动；
8. 明细滚动：连发 200+ 试包把其它方向的记录全部挤出明细表（页面只留
   最近 100 条），停线判定仍按各方向真实最新结果计算，不会显示“未测”。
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


def api_expect_error(path, body, expected_status):
    try:
        api(path, body)
    except urllib.error.HTTPError as e:
        return e.code == expected_status
    return False


def wait_state(predicate, timeout=8.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = api("/api/state")
        if predicate(last):
            return last
        time.sleep(0.1)
    raise AssertionError("等待条件超时: " + json.dumps(last, ensure_ascii=False)[:400])


def wait_probe(router, prefix, statuses, timeout=8.0):
    key = f"{router}:{prefix}"

    def pred(st):
        rec = st["probes"]["latest"].get(key)
        return rec is not None and rec["status"] in statuses

    return wait_state(pred, timeout)["probes"]["latest"][key]


def dirs(st):
    return [(r, p) for r in ("A", "B") for p in st["engine"]["rib"][r]]


def gen_of(st, router, prefix):
    return st["engine"]["rib"][router][prefix]["generation"]


def all_gens(st):
    return {f"{r}->{p}": gen_of(st, r, p) for r, p in dirs(st)}


def probe_all(delay=0):
    st = api("/api/state")
    for r, p in dirs(st):
        api("/api/probe", {"router": r, "prefix": p, "reply_delay_ms": delay})


def readiness_item(rd, router, prefix):
    return next(it for it in rd["items"] if it["router"] == router and it["prefix"] == prefix)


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

        b_net1 = "10.11.1.0/24"
        b_net2 = "10.11.2.0/24"
        a_net1 = "10.10.1.0/24"

        # ---------- 场景 1：基线 ----------
        st = api("/api/state")
        check("初始四方向代数均为 0", all(v == 0 for v in all_gens(st).values()),
              str(all_gens(st)))
        check("初始四方向最优路由均为 primary",
              all(st["engine"]["rib"][r][p]["best_link"] == "primary" for r, p in dirs(st)))

        probe_all()
        wait_state(lambda s: all(
            r["status"] == "received" for r in s["probes"]["latest"].values()))
        st = api("/api/state")
        check("基线四方向全部实收",
              all(r["status"] == "received" for r in st["probes"]["latest"].values()))
        check("基线实收线路均为 primary",
              all(r["line"] == "primary" for r in st["probes"]["latest"].values()))
        check("基线停线判定为不允许", st["probes"]["readiness"]["can_shut"] is False)

        # ---------- 场景 2：仅 PE-A 采纳 GSHUT，B 方向结果不应被误伤 ----------
        api("/api/gshut", {"router": "A", "enabled": True})
        st = wait_state(lambda s: gen_of(s, "A", b_net1) == 1)
        check("PE-A 两方向代数 0→1",
              all(gen_of(st, "A", p) == 1 for p in (b_net1, b_net2)), str(all_gens(st)))
        check("PE-B 两方向代数保持 0（未受影响）",
              all(gen_of(st, "B", p) == 0 for p in (a_net1, "10.10.2.0/24")),
              str(all_gens(st)))
        check("PE-A 出口全部切到 backup",
              all(st["engine"]["rib"]["A"][p]["best_link"] == "backup"
                  for p in (b_net1, b_net2)))
        check("PE-B 仍走 primary",
              all(st["engine"]["rib"]["B"][p]["best_link"] == "primary"
                  for p in (a_net1, "10.10.2.0/24")))
        rd = api("/api/readiness")
        check("A 方向提示须重测",
              all(readiness_item(rd, "A", p)["reason"].endswith("须重测")
                  for p in (b_net1, b_net2)))
        b_item = readiness_item(rd, "B", a_net1)
        check("B 方向未换线：旧结果不作废、不提示重测",
              b_item["record"]["status"] == "received" and "须重测" not in b_item["reason"],
              b_item["reason"])
        check("B 方向仅因仍走主用线而不 ok", b_item["ok"] is False and "未切到备用线" in b_item["reason"])
        check("单端切换后不允许停线", rd["can_shut"] is False)

        # ---------- PE-B 也采纳，全部走 backup 后重测放行 ----------
        api("/api/gshut", {"router": "B", "enabled": True})
        st = wait_state(lambda s: all(gen_of(s, r, p) == 1 for r, p in dirs(s)))
        check("两端采纳后四方向代数均为 1", all(v == 1 for v in all_gens(st).values()))
        probe_all()
        wait_state(lambda s: all(
            r["status"] == "received" and r["gen"] == 1 and r["line"] == "backup"
            for r in s["probes"]["latest"].values()))
        rd = api("/api/readiness")
        check("重测后四方向均经备用线实收", all(it["ok"] for it in rd["items"]))
        check("停线判定放行 can_shut=True", rd["can_shut"] is True)

        # ---------- 场景 3：单方向撤回备用通告，只卡该方向 ----------
        api("/api/backup-route", {"router": "A", "prefix": b_net1, "active": False})
        st = wait_state(lambda s: gen_of(s, "A", b_net1) == 2)
        check("撤回方向代数 1→2，其它方向代数不变",
              gen_of(st, "A", b_net1) == 2 and gen_of(st, "A", b_net2) == 1
              and gen_of(st, "B", a_net1) == 1, str(all_gens(st)))
        check("该方向回落到 primary（主用线保持接通）",
              st["engine"]["rib"]["A"][b_net1]["best_link"] == "primary")
        # 上一条记录已是 received，需按新 probe_id 等待，避免谓词命中旧记录
        resp = api("/api/probe", {"router": "A", "prefix": b_net1, "reply_delay_ms": 0})
        new_id = resp["record"]["id"]
        wait_state(lambda s: s["probes"]["latest"][f"A:{b_net1}"]["id"] == new_id
                   and s["probes"]["latest"][f"A:{b_net1}"]["status"] == "received")
        rec = api("/api/state")["probes"]["latest"][f"A:{b_net1}"]
        check("撤通告后试包仍可经主用线实收",
              rec["line"] == "primary" and rec["gen"] == 2 and rec["status"] == "received")
        rd = api("/api/readiness")
        check("仅撤回方向不 ok，其它三方向仍 ok",
              readiness_item(rd, "A", b_net1)["ok"] is False
              and all(readiness_item(rd, r, p)["ok"] for r, p in dirs(st)
                      if (r, p) != ("A", b_net1)))
        check("单方向回落後停线判定不允许", rd["can_shut"] is False)

        api("/api/backup-route", {"router": "A", "prefix": b_net1, "active": True})
        st = wait_state(lambda s: gen_of(s, "A", b_net1) == 3)
        check("恢复备用通告后该方向代数 2→3 且回到 backup",
              gen_of(st, "A", b_net1) == 3
              and st["engine"]["rib"]["A"][b_net1]["best_link"] == "backup")

        # ---------- 场景 4：同代数迟到回执（timeout → late） ----------
        api("/api/probe", {"router": "A", "prefix": b_net1, "reply_delay_ms": 1500})
        rec = wait_probe("A", b_net1, {"timeout"})
        check("延迟1500ms 先判定 timeout", rec["status"] == "timeout")
        rec = wait_probe("A", b_net1, {"late"})
        check("回执到达后改判 late（超时后迟到，不算通过）", rec["status"] == "late")
        check("迟到包发出线路与代数可追溯", rec["line"] == "backup" and rec["gen"] == 3)
        check("迟到不改变该方向代数", gen_of(api("/api/state"), "A", b_net1) == 3)

        # ---------- 场景 5：其它方向换线不影响本方向在途包 ----------
        gen_b2_before = gen_of(api("/api/state"), "A", b_net2)
        # 500ms < 1000ms 超时阈值，正常情况下回执会在超时前到达并判 received
        api("/api/probe", {"router": "A", "prefix": b_net2, "reply_delay_ms": 500})
        # 在途期间反复切换“另一个方向”的选路（两次代数变化都只作用于 B-NET1）
        api("/api/backup-route", {"router": "A", "prefix": b_net1, "active": False})
        api("/api/backup-route", {"router": "A", "prefix": b_net1, "active": True})
        wait_state(lambda s: gen_of(s, "A", b_net1) == 5)
        rec = wait_probe("A", b_net2, {"received"}, timeout=9)
        check("其它方向换线后，本方向在途回执仍判 received（非 stale）",
              rec["status"] == "received" and rec["line"] == "backup")
        check("本方向代数未受影响", gen_of(api("/api/state"), "A", b_net2) == gen_b2_before)
        check("本方向判定仍 ok", readiness_item(api("/api/readiness"), "A", b_net2)["ok"] is True)

        # ---------- 场景 6：本方向换线判 stale；先换线再切回旧结果不可复用 ----------
        # 先补一个当前代数的有效结果
        resp = api("/api/probe", {"router": "A", "prefix": b_net1, "reply_delay_ms": 0})
        new_id = resp["record"]["id"]
        wait_state(lambda s: s["probes"]["latest"][f"A:{b_net1}"]["id"] == new_id
                   and s["probes"]["latest"][f"A:{b_net1}"]["status"] == "received")
        check("重测后 B-NET1 恢复 ok",
              readiness_item(api("/api/readiness"), "A", b_net1)["ok"] is True)

        api("/api/probe", {"router": "A", "prefix": b_net1, "reply_delay_ms": 1500})
        api("/api/backup-route", {"router": "A", "prefix": b_net1, "active": False})
        st = wait_state(lambda s: gen_of(s, "A", b_net1) == 6)
        check("在途期间本方向换线，代数 5→6", gen_of(st, "A", b_net1) == 6)
        wait_probe("A", b_net1, {"timeout"}, timeout=9)
        rec = wait_probe("A", b_net1, {"stale"}, timeout=9)
        check("本方向换线后迟到回执标记 stale", rec["status"] == "stale" and rec["gen"] == 5)

        api("/api/backup-route", {"router": "A", "prefix": b_net1, "active": True})
        st = wait_state(lambda s: gen_of(s, "A", b_net1) == 7)
        check("切回 backup 后代数 6→7（共经历两次换线）",
              st["engine"]["rib"]["A"][b_net1]["best_link"] == "backup"
              and gen_of(st, "A", b_net1) == 7)
        item = readiness_item(api("/api/readiness"), "A", b_net1)
        check("线路切回后切换前的结果仍作废，提示须重测",
              item["ok"] is False and item["reason"].endswith("须重测"), item["reason"])
        api("/api/probe", {"router": "A", "prefix": b_net1, "reply_delay_ms": 0})
        wait_probe("A", b_net1, {"received"})
        check("重测后停线判定重新放行", api("/api/readiness")["can_shut"] is True)

        # ---------- 场景 7：没有实际换线时代数不递增 ----------
        api("/api/backup-route", {"router": "A", "prefix": b_net2, "active": False})
        st = wait_state(lambda s: gen_of(s, "A", b_net2) == 2)
        g_b1 = gen_of(st, "A", b_net1)
        api("/api/gshut", {"router": "A", "enabled": False})
        api("/api/gshut", {"router": "A", "enabled": True})
        st = wait_state(lambda s: gen_of(s, "A", b_net1) == g_b1 + 2)
        check("备用通告撤回期间 GSHUT 来回切换，该方向始终 primary、代数不动",
              st["engine"]["rib"]["A"][b_net2]["best_link"] == "primary"
              and gen_of(st, "A", b_net2) == 2, str(all_gens(st)))
        check("同路由器另一方向实际换了两次线，代数 +2",
              gen_of(st, "A", b_net1) == g_b1 + 2)
        api("/api/backup-route", {"router": "A", "prefix": b_net2, "active": True})
        st = wait_state(lambda s: gen_of(s, "A", b_net2) == 3)
        probe_all()
        wait_state(lambda s: all(
            r["status"] == "received" and r["line"] == "backup"
            and r["gen"] == gen_of(s, r["router"], r["prefix"])
            for r in s["probes"]["latest"].values()))
        check("全部恢复后重测放行", api("/api/readiness")["can_shut"] is True)

        # ---------- 场景 8：明细滚动，判定不依赖明细表 ----------
        st = api("/api/state")
        quiet_key = f"B:{a_net1}"
        quiet_id = st["probes"]["latest"][quiet_key]["id"]
        # 连发 230 个同方向试包：超过内部 200 条上限，安静方向的记录彻底滚出明细
        for i in range(230):
            api("/api/probe", {"router": "A", "prefix": b_net1, "reply_delay_ms": 0})
        st = wait_state(lambda s: len(s["probes"]["records"]) == 100)
        records = st["probes"]["records"]
        check("明细表始终只列全局最近 100 条", len(records) == 100)
        check("明细已被同方向试包占满，安静方向记录滚出明细",
              all(r["router"] == "A" and r["prefix"] == b_net1 for r in records)
              and quiet_id not in {r["id"] for r in records})
        quiet_latest = st["probes"]["latest"][quiet_key]
        check("latest 仍保留安静方向滚出明细前的真实最新结果",
              quiet_latest["id"] == quiet_id and quiet_latest["status"] == "received"
              and quiet_latest["line"] == "backup")
        quiet_item = readiness_item(st["probes"]["readiness"], "B", a_net1)
        check("安静方向按实际状态判定为 ok，不显示未测/须重测",
              quiet_item["ok"] is True and quiet_item["reason"] == "经备用线实收",
              quiet_item["reason"])
        check("滚动期间反复单方向试包不影响停线判定",
              st["probes"]["readiness"]["can_shut"] is True)

        # ---------- 冒烟：页面与参数校验 ----------
        with urllib.request.urlopen(BASE + "/", timeout=5) as resp:
            check("首页返回 200", resp.status == 200 and b"BGP" in resp.read())
        check("向本网段试包返回 400",
              api_expect_error("/api/probe",
                               {"router": "A", "prefix": a_net1, "reply_delay_ms": 0}, 400))
        check("非法路由器返回 422",
              api_expect_error("/api/gshut", {"router": "X", "enabled": True}, 422))
        check("超界回执延迟返回 422",
              api_expect_error("/api/probe",
                               {"router": "A", "prefix": b_net1, "reply_delay_ms": 99999}, 422))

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
