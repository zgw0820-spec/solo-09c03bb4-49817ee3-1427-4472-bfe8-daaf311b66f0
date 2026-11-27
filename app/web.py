from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .diagnostics import (
    CLIENT_PROFILES,
    OUTCOME_TEXT,
    StartVersionDiagRequest,
    describe_policies,
    version_diag_manager,
)
from .manager import (
    RELAY_CONTROL_URL,
    SERVER_STATUS_URL,
    StartDrillRequest,
    manager,
)
from .quic_versions import version_spec_text


HTTP_HOST = os.getenv("HTTP_HOST", "0.0.0.0")
HTTP_PORT = int(os.getenv("HTTP_PORT", "8080"))
BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await manager.startup()
    yield
    await version_diag_manager.shutdown()
    await manager.shutdown()


app = FastAPI(title="QUIC 换网续传演练台", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
@app.get("/api/health")
async def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "service": "web-orchestrator",
        "relay_control_url": RELAY_CONTROL_URL,
        "server_status_url": SERVER_STATUS_URL,
    }


@app.get("/api/version-diag/config")
async def version_diag_config() -> Dict[str, Any]:
    policies = describe_policies()
    listeners: Dict[str, Any] = {}
    listener_errors: Dict[str, Any] = {}
    listener_check_ok = False
    if manager.http is not None:
        try:
            response = await manager.http.get(f"{SERVER_STATUS_URL}/versions", timeout=1.2)
            if response.status_code == 200:
                body = response.json()
                listeners = body.get("diag_listeners") or {}
                listener_errors = body.get("diag_errors") or {}
                listener_check_ok = True
        except httpx.HTTPError:
            pass
    for policy in policies:
        listener = listeners.get(policy["policy"]) or {}
        policy["listening"] = bool(listener)
        policy["listening_port"] = listener.get("port")
        policy["listener_error"] = listener_errors.get(policy["policy"])

    return {
        "listener_check_ok": listener_check_ok,
        "server_policies": policies,
        "client_profiles": [
            {
                "key": profile["key"],
                "label": profile["label"],
                "versions": profile["versions"],
                "versions_text": version_spec_text(profile["versions"]),
            }
            for profile in CLIENT_PROFILES
        ],
        "targets": [
            {"key": "server", "label": "真实服务端监听（按所选版本策略）"},
            {"key": "silent", "label": "无响应目标（真实发首包，仅演示超时未核实）"},
        ],
        "outcome_text": OUTCOME_TEXT,
    }


@app.post("/api/version-diag")
async def create_version_diag(req: StartVersionDiagRequest) -> Dict[str, Any]:
    record = version_diag_manager.create(req)
    return record.snapshot()


@app.get("/api/version-diag")
async def list_version_diag() -> Dict[str, Any]:
    return {
        "active_rounds": version_diag_manager.active_rounds,
        "peak_concurrent_rounds": version_diag_manager.peak_concurrent_rounds,
        "rounds": [
            {
                "diag_id": record.diag_id,
                "label": record.params.get("resolved_label"),
                "status": record.status,
                "server_policy": record.params.get("server_policy"),
                "target": record.params.get("target"),
                "created_at": record.created_at,
            }
            for record in version_diag_manager.list()
        ]
    }


@app.get("/api/version-diag/{diag_id}")
async def get_version_diag(diag_id: str) -> Dict[str, Any]:
    try:
        record = version_diag_manager.get(diag_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="diag round not found")
    return record.snapshot()


@app.post("/api/drills")
async def create_drill(req: StartDrillRequest) -> Dict[str, Any]:
    record = manager.create_drill(req)
    return record.snapshot()


@app.get("/api/drills")
async def list_drills() -> Dict[str, Any]:
    return {
        "drills": [
            {
                "drill_id": record.drill_id,
                "status": record.status,
                "phase": record.phase,
                "switch_state": record.switch.state,
                "created_at": record.created_at,
            }
            for record in reversed(list(manager.records.values()))
        ]
    }


@app.get("/api/drills/{drill_id}")
async def get_drill(drill_id: str) -> Dict[str, Any]:
    try:
        record = manager.get(drill_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="drill not found")

    snapshot = record.snapshot()
    snapshot["switch_result"] = record.switch.state

    # Merge live source-of-truth views. The UI never treats the orchestrator's
    # intended port as proof: the server's observed peer port is displayed.
    if manager.http is not None:
        try:
            response = await manager.http.get(
                f"{SERVER_STATUS_URL}/drills/{drill_id}", timeout=1.2
            )
            if response.status_code == 200:
                snapshot["server"] = response.json()
                peer = snapshot["server"].get("peer") or {}
                actual_port = peer.get("active_peer_port") or peer.get(
                    "actual_peer_port"
                )
                if actual_port is not None:
                    snapshot["actual_peer_port"] = actual_port
                    snapshot["switch"]["actual_peer_port"] = actual_port
                snapshot["validated_ports"] = peer.get("validated_ports") or []
                snapshot["received_unique_bytes"] = snapshot["server"].get(
                    "unique_bytes"
                )
                snapshot["received_total_bytes"] = snapshot["server"].get(
                    "total_bytes"
                )
        except httpx.HTTPError as exc:
            snapshot["server_error"] = str(exc)

        try:
            response = await manager.http.get(
                f"{RELAY_CONTROL_URL}/relay/state", timeout=1.2
            )
            if response.status_code == 200:
                snapshot["relay"] = response.json()
        except httpx.HTTPError as exc:
            snapshot["relay_error"] = str(exc)

    return snapshot


if __name__ == "__main__":
    uvicorn.run("app.web:app", host=HTTP_HOST, port=HTTP_PORT, log_level="info")
