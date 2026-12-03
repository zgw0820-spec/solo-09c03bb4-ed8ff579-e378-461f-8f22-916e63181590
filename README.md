# BGP Graceful Shutdown 本地演练台

双专线（主用 `primary` 待检修 / 备用 `backup` 全程保持接通）场景下的 BGP 优雅停机演练。
用 FastAPI 提供网页与 API，在单机 loopback 上用**真实 UDP 数据报**模拟两端互发业务试包，
确认来回流量都切到备用线后才提示允许停线。

## 拓扑

```
 PE-A ──primary(metric 10)── PE-B
   └────backup (metric 20)────┘
 A 侧网段：10.10.1.0/24 (A-NET1)、10.10.2.0/24 (A-NET2)
 B 侧网段：10.11.1.0/24 (B-NET1)、10.11.2.0/24 (B-NET2)
```

- 每台路由器对每个对端前缀持有 primary / backup 两条 RIB 表项；
- 选路规则（简化 BGP best-path）：先比 `local_pref`（高者优），相同再比链路 metric（低者优）；
- 基线两表项 `local_pref=100`，metric 更低的 primary 胜出，流量走主用线；
- 采纳 GSHUT 后，本端转发表中主用线路径 `local_pref` 降为 20，流量切到备用线。
  A、B 两端各自独立，可**先后采纳**；
- 备用通告可按"路由器 × 网段"单独撤回/恢复。主用线没有撤回入口，因此撤回备用通告只会
  让流量回落到主用线，不会产生无路由黑洞，主用线全程保持接通。

## 关键正确性机制：路由代数 generation

`engine.route_generation` 是单调递增的代数，任何影响转发结果的操作（采纳/解除 GSHUT、
撤回/恢复备用通告）都会让它 +1。

- 每个试包在发出瞬间查询当时最优路由，并把当时的代数记录在包上；
- 回执返回时若包代数 ≠ 当前代数，标记为 **stale（旧路由作废的迟到回执）**，不能算通过；
- 同代数但回执晚于 1000ms 超时阈值到达，先判 **timeout**，回执到后改判 **late**，同样不算通过；
- 停线判定要求每个方向的**最新**记录同时满足：状态 `received`、包代数=当前代数、
  实收线路=`backup`。任一选路变化都会让受影响网段的历史结果作废，必须重测。

## 启动方式（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

UDP 试包全部在容器内 `127.0.0.1` 闭环（6 个本地端口：4 个网段 receiver + 2 个路由器 collector），
无需映射 UDP 端口，只暴露网页的 8000/TCP。

### 不用 Docker 的本地运行方式（自测用）

```bash
pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## 页面操作

1. **停线条件判定表**：四个试包方向（A→B-NET1/2、B→A-NET1/2）逐行显示最新包代数、
   状态与判定原因；顶部横幅仅在全部方向经备用线当前代数实收时显示"可以停主用线检修"；
2. **GSHUT 面板**：对 PE-A / PE-B 分别采纳或解除降权通告；
3. **备用通告面板**：按 RIB 表项撤回/恢复备用通告，并实时显示当前最优路由；
4. **UDP 试包面板**：单方向试包或全部方向试包，可设置回执延迟（0–30000ms）；
5. **逐包回执明细**：每个包一行，显示发出线路、包代数/当前代数、状态
   （进行中/实收/超时/超时后迟到/旧路由作废/无有效路由）、RTT 与设定延迟。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/state` | 引擎 + 试包全量状态（页面每秒轮询） |
| GET | `/api/readiness` | 停线判定 |
| POST | `/api/gshut` | `{router:"A"\|"B", enabled:bool}` 采纳/解除 GSHUT |
| POST | `/api/backup-route` | `{router, prefix, active:bool}` 撤回/恢复备用通告 |
| POST | `/api/probe` | `{router, prefix, reply_delay_ms}` 发真实 UDP 试包 |

## 自测

```bash
python3 tests/self_test.py
```

脚本会自行启动 uvicorn 子进程并通过 HTTP 跑完整演练（仅用标准库）。

### 实测结果（本环境 2026-12-03，Python 3.11.2 + FastAPI 0.165.0）

31 项断言全部通过，覆盖：

- **基线**：四方向试包均经 `primary` 实收，停线判定不放行；
- **两端先后切换**：PE-A 先采纳 GSHUT（generation 0→1），仅 A 出口切到 backup，
  A 方向历史结果立即作废、页面提示须重测；PE-B 随后采纳（→2），两端全部走 backup，
  重测后四方向均经备用线实收，`can_shut=True`；
- **撤回/恢复通告**：撤回 PE-A→B-NET1 的备用通告（→3），该方向回落到 primary 且仍可
  实收（主用线保持接通），其它方向不受影响，停线判定重新变为不允许；恢复后（→4）
  最优路由回到 backup；
- **迟到回执**：1500ms 延迟包先判 timeout，1.5s 后回执到达改判 `late`，不算通过；
- **旧代数回执**：发出 1500ms 延迟包后立刻解除 PE-B 的 GSHUT（→5），回执到达时标记
  `stale`（包代数 4 < 当前 5），停线判定拒绝；重新采纳并重测（→6）后才恢复放行。

另做了网页与参数校验冒烟检查：首页正常返回；向本网段试包返回 400；
非法路由器/超界延迟返回 422。

## 未完成 / 简化项

- 本环境没有 Docker daemon，`docker compose up` 未在本机实际启动验证；Dockerfile 与
  compose 文件仅做了 YAML/配置静态检查，应用本身已用相同的 uvicorn 命令在宿主实测通过；
- 这是**模拟的 BGP 演练**：RIB、local_pref、best-path 均为进程内确定性模型，没有接真实
  BGP 守护进程（如 FRR/BIRD），不会向真实网络发 BGP Update；
- "链路"由 UDP 包上的标签与选路结果体现，没有用 network namespace/tc 造真实双链路，
  也不模拟丢包（除延迟超时外）、TCP 或数据面转发性能；
- 状态只保存在内存，重启即复位；没有鉴权，定位为本机/单机演练工具；
- 试包记录保留最近 200 条（页面展示最近 100 条）。
