"""FastAPI 入口：BGP Graceful Shutdown 演练台。

提供：
- 网页（/）与 REST API（/api/...）；
- 两端 GSHUT 降权通告的采纳 / 解除（可先后操作）；
- 按网段撤回 / 恢复备用通告（主用线始终保持接通）；
- 从两端向对端业务网段发真实 UDP 试包，支持回执延迟；
- 逐包展示实收线路 / 超时 / 旧代数作废，聚合停线判定。
"""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import topology as topo
from .engine import BgpEngine
from .prober import Prober


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    prober.close()


app = FastAPI(title="BGP Graceful Shutdown 演练台", version="1.0.0", lifespan=lifespan)
engine = BgpEngine()
prober = Prober(engine)


class GshutBody(BaseModel):
    router: Literal["A", "B"]
    enabled: bool


class BackupBody(BaseModel):
    router: Literal["A", "B"]
    prefix: str
    active: bool  # False=撤回备用通告, True=恢复


class ProbeBody(BaseModel):
    router: Literal["A", "B"]
    prefix: str
    reply_delay_ms: int = Field(default=0, ge=0, le=30000)


@app.get("/api/state")
def get_state():
    return {
        "engine": engine.snapshot(),
        "probes": prober.snapshot(),
    }


@app.post("/api/gshut")
def post_gshut(body: GshutBody):
    try:
        result = engine.set_gshut(body.router, body.enabled)
    except KeyError:
        raise HTTPException(404, "未知路由器")
    return {"ok": True, **result, "route_generations": dict(engine.route_generation)}


@app.post("/api/backup-route")
def post_backup_route(body: BackupBody):
    if body.prefix not in topo.PREFIX_RECV_PORT or topo.PREFIX_OWNER[body.prefix] == body.router:
        raise HTTPException(400, "前缀不属于该路由器的对端业务网段")
    try:
        result = engine.set_backup_route(body.router, body.prefix, body.active)
    except KeyError:
        raise HTTPException(404, "未知路由表项")
    return {"ok": True, **result, "route_generations": dict(engine.route_generation)}


@app.post("/api/probe")
def post_probe(body: ProbeBody):
    if body.prefix not in topo.PREFIX_RECV_PORT or topo.PREFIX_OWNER[body.prefix] == body.router:
        raise HTTPException(400, "只能向对端业务网段试包")
    try:
        rec = prober.send_probe(body.router, body.prefix, body.reply_delay_ms)
    except KeyError:
        raise HTTPException(404, "未知方向")
    return {"ok": True, "record": rec}


@app.get("/api/readiness")
def get_readiness():
    return prober.readiness()


@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")
