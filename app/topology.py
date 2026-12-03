"""演练拓扑定义（两台 PE 路由器 + 双专线 + 两侧业务网段）。

这是一个在单机上模拟的 BGP 演练环境：
- 两台路由器 PE-A / PE-B，各自挂两个业务网段；
- 两条专线：primary（待修主用线）与 backup（备用线），两链路均全程保持接通；
- 业务网段用本机 loopback 上的 UDP 端口模拟，试包是真实的 UDP 数据报。
"""

# 两条链路：metric 越小越优，本地优先级相同时主用线胜出（基线流量走主用）
LINKS = ("primary", "backup")

LINK_META = {
    "primary": {"label": "主用专线（待修）", "metric": 10},
    "backup": {"label": "备用专线", "metric": 20},
}

# BGP 本地优先级：正常 100；采纳 Graceful Shutdown 后降为 20
BASE_LOCAL_PREF = 100
GSHUT_LOCAL_PREF = 20

# 试包超时（毫秒）与回执轮询间隔
PROBE_TIMEOUT_MS = 1000
SWEEPER_INTERVAL_S = 0.05

# UDP 端口规划（均绑定 127.0.0.1，容器内闭环）
COLLECTOR_PORTS = {"A": 39100, "B": 39101}
RECV_PORT_BASE = 39000

SITES = {
    "A": {
        "name": "PE-A",
        "collector_port": COLLECTOR_PORTS["A"],
        "subnets": [
            {"prefix": "10.10.1.0/24", "name": "A-NET1", "recv_port": RECV_PORT_BASE + 0},
            {"prefix": "10.10.2.0/24", "name": "A-NET2", "recv_port": RECV_PORT_BASE + 1},
        ],
    },
    "B": {
        "name": "PE-B",
        "collector_port": COLLECTOR_PORTS["B"],
        "subnets": [
            {"prefix": "10.11.1.0/24", "name": "B-NET1", "recv_port": RECV_PORT_BASE + 2},
            {"prefix": "10.11.2.0/24", "name": "B-NET2", "recv_port": RECV_PORT_BASE + 3},
        ],
    },
}

# 反向索引：前缀 -> 所属路由器 / 接收端口 / 名称
PREFIX_OWNER = {}
PREFIX_RECV_PORT = {}
PREFIX_LABEL = {}
for _site, _cfg in SITES.items():
    for _sub in _cfg["subnets"]:
        PREFIX_OWNER[_sub["prefix"]] = _site
        PREFIX_RECV_PORT[_sub["prefix"]] = _sub["recv_port"]
        PREFIX_LABEL[_sub["prefix"]] = _sub["name"]


def remote_prefixes(router: str):
    """某台路由器需要经专线学习的对端业务网段。"""
    other = "B" if router == "A" else "A"
    return [s["prefix"] for s in SITES[other]["subnets"]]


def all_directions():
    """全部 4 个试包方向：(源路由器, 对端业务前缀)。"""
    out = []
    for router in SITES:
        for prefix in remote_prefixes(router):
            out.append((router, prefix))
    return out
