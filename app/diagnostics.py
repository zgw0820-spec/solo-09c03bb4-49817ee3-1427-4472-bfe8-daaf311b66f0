"""Version-negotiation diagnostics: one round = two real client attempts.

Each round is independent and can run at the same time as any other round and
as normal upload drills. A round never touches the UDP relay or the upload
drill state; it opens fresh client sockets directly against the QUIC server's
dedicated per-policy diagnostic listeners.

Two client profiles are exercised per round:

* ``v1_only``       - client only offers QUIC v1;
* ``v2_prefer_v1``  - client prefers QUIC v2 but also offers v1.

For each attempt the raw evidence is shown: the version of the first Initial
packet actually sent, the version list from the Version Negotiation packet
received during that same attempt, and the final handshake version.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from .quic_versions import (
    SERVER_POLICY_ENV,
    SERVER_POLICY_LABELS,
    SERVER_POLICY_VERSIONS,
    VERSION_1,
    VERSION_2,
    ProbeObservation,
    SilentTarget,
    classify_observation,
    run_probe,
    version_label,
    version_labels,
    version_spec_text,
)

DIAG_HOST = os.getenv("QUIC_DIAG_HOST", os.getenv("QUIC_SERVER_HOST", "127.0.0.1"))
DIAG_V1_PORT = int(os.getenv("QUIC_DIAG_V1_PORT", os.getenv("SERVER_DIAG_V1_PORT", "4443")))
DIAG_V2_PORT = int(os.getenv("QUIC_DIAG_V2_PORT", os.getenv("SERVER_DIAG_V2_PORT", "4444")))
DIAG_PORTS = {"v1_only": DIAG_V1_PORT, "v2_only": DIAG_V2_PORT}
MAX_ROUNDS = 12

OUTCOME_TEXT = {
    "negotiated": "协商完成",
    "reselect": "同次连接内改选版本后完成",
    "no_common_version": "无共同版本",
    "unverified": "未核实",
    "incomplete": "握手未完成",
}

CLIENT_PROFILES: List[Dict[str, Any]] = [
    {
        "key": "v1_only",
        "label": "客户端仅支持 v1",
        "versions": [VERSION_1],
    },
    {
        "key": "v2_prefer_v1",
        "label": "客户端首选 v2、兼容 v1",
        "versions": [VERSION_2, VERSION_1],
    },
]


class StartVersionDiagRequest(BaseModel):
    server_policy: str = Field(default="v1_only", pattern="^(v1_only|v2_only)$")
    target: str = Field(default="server", pattern="^(server|silent)$")
    attempt_timeout_ms: int = Field(default=2500, ge=300, le=30000)
    label: Optional[str] = Field(default=None, max_length=200)


def policy_endpoint(policy: str) -> Dict[str, Any]:
    port = DIAG_PORTS[policy]
    return {
        "policy": policy,
        "label": SERVER_POLICY_LABELS[policy],
        "host": DIAG_HOST,
        "port": port,
        "supported_versions": SERVER_POLICY_VERSIONS[policy],
        "supported_versions_text": version_spec_text(
            SERVER_POLICY_VERSIONS[policy]
        ),
        "env": SERVER_POLICY_ENV[policy],
    }


def describe_policies() -> List[Dict[str, Any]]:
    return [policy_endpoint("v1_only"), policy_endpoint("v2_only")]


def attempt_snapshot(profile: Dict[str, Any], observation: ProbeObservation) -> Dict[str, Any]:
    verdict = classify_observation(observation)
    outcome = verdict["outcome"]
    if outcome == "negotiated" and verdict["reselect_observed"]:
        outcome = "reselect"

    version_negotiation_versions = (
        list(observation.version_negotiation_versions)
        if observation.version_negotiation_received
        else []
    )

    return {
        "key": profile["key"],
        "label": profile["label"],
        "client_versions": list(observation.client_versions),
        "client_versions_text": version_spec_text(observation.client_versions),
        "first_initial_version": observation.first_initial_version,
        "first_initial_version_label": version_label(
            observation.first_initial_version
        ),
        "initial_versions": list(observation.initial_versions),
        "version_negotiation_received": observation.version_negotiation_received,
        "version_negotiation_versions": version_negotiation_versions,
        "version_negotiation_labels": version_labels(version_negotiation_versions),
        "handshake_completed": observation.handshake_completed,
        "final_handshake_version": observation.final_handshake_version,
        "final_handshake_version_label": version_label(
            observation.final_handshake_version
        ),
        "outcome": outcome,
        "outcome_text": OUTCOME_TEXT[outcome],
        "no_common_version": verdict["no_common_version"],
        # Version reselection is only counted when it happened after a VN
        # packet received on this very connection attempt.
        "reselect_within_attempt": verdict["reselect_within_attempt"],
        "odcid": observation.odcid,
        "local_port": observation.local_port,
        "connection_attempts": observation.connection_attempts,
        "timed_out": observation.timed_out,
        "duration_ms": observation.duration_ms,
        "error": observation.error,
    }


@dataclass
class VersionDiagRound:
    diag_id: str
    params: Dict[str, Any]
    created_at: float = field(default_factory=time.time)
    status: str = "queued"  # queued | running | completed | failed
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    endpoint: Dict[str, Any] = field(default_factory=dict)
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    reselect_within_attempt_observed: bool = False
    error: Optional[str] = None
    events: List[Dict[str, Any]] = field(default_factory=list)

    def add_event(self, kind: str, message: str, **extra: Any) -> None:
        item = {"ts": time.time(), "kind": kind, "message": message}
        item.update(extra)
        self.events.append(item)
        self.events[:] = self.events[-80:]

    def snapshot(self) -> Dict[str, Any]:
        return {
            "diag_id": self.diag_id,
            "params": self.params,
            "label": self.params.get("label"),
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "status": self.status,
            "endpoint": self.endpoint,
            "attempts": self.attempts,
            "reselect_within_attempt_observed": self.reselect_within_attempt_observed,
            "error": self.error,
            "events": self.events,
        }


class VersionDiagManager:
    def __init__(self) -> None:
        self.rounds: Dict[str, VersionDiagRound] = {}
        self.tasks: Dict[str, asyncio.Task[None]] = {}
        self.active_rounds = 0
        self.peak_concurrent_rounds = 0

    def create(self, req: StartVersionDiagRequest) -> VersionDiagRound:
        diag_id = "vnd_" + uuid.uuid4().hex[:12]
        params = req.model_dump()
        params["resolved_label"] = req.label or (
            f"{SERVER_POLICY_LABELS[req.server_policy]} / "
            + ("无响应目标（超时演示）" if req.target == "silent" else "真实服务端监听")
        )
        round_record = VersionDiagRound(diag_id=diag_id, params=params)
        round_record.add_event("created", params["resolved_label"])
        self.rounds[diag_id] = round_record
        self.tasks[diag_id] = asyncio.create_task(self._run_safely(round_record))
        self._trim()
        return round_record

    def _trim(self) -> None:
        if len(self.rounds) <= MAX_ROUNDS:
            return
        finished = [
            record
            for record in self.rounds.values()
            if record.status in {"completed", "failed"}
        ]
        finished.sort(key=lambda record: record.created_at)
        for record in finished[: max(0, len(self.rounds) - MAX_ROUNDS)]:
            self.rounds.pop(record.diag_id, None)
            self.tasks.pop(record.diag_id, None)

    def get(self, diag_id: str) -> VersionDiagRound:
        if diag_id not in self.rounds:
            raise KeyError(diag_id)
        return self.rounds[diag_id]

    def list(self) -> List[VersionDiagRound]:
        return sorted(self.rounds.values(), key=lambda record: record.created_at, reverse=True)

    async def shutdown(self) -> None:
        tasks = [task for task in self.tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_safely(self, record: VersionDiagRound) -> None:
        self.active_rounds += 1
        self.peak_concurrent_rounds = max(
            self.peak_concurrent_rounds, self.active_rounds
        )
        try:
            await self.run_round(record)
        except asyncio.CancelledError:
            record.status = "failed"
            record.error = "cancelled"
            record.completed_at = time.time()
            raise
        except Exception as exc:
            record.status = "failed"
            record.error = f"{type(exc).__name__}: {exc}"
            record.completed_at = time.time()
            record.add_event("failed", record.error)
        finally:
            self.active_rounds -= 1

    async def run_round(self, record: VersionDiagRound) -> None:
        req = StartVersionDiagRequest(**record.params)
        record.status = "running"
        record.started_at = time.time()
        endpoint = policy_endpoint(req.server_policy)
        record.endpoint = endpoint
        timeout_s = req.attempt_timeout_ms / 1000.0

        if req.target == "silent":
            record.add_event(
                "silent_target",
                "本轮使用无响应 UDP 目标：真实发出 Initial，但收不到任何服务端报文",
            )
            async with SilentTarget() as silent:
                # SilentTarget is bound in this very process, so it must be
                # reached over loopback regardless of the composed hostname.
                records = await self._run_probes(
                    record,
                    [silent.port],
                    timeout_s,
                    target_label="无响应目标",
                    host_override="127.0.0.1",
                )
        else:
            record.add_event(
                "target_policy",
                f"本轮连接真实服务端监听 {endpoint['host']}:{endpoint['port']} "
                f"（{endpoint['label']}，VN 列表={endpoint['supported_versions_text']}）",
                host=endpoint["host"],
                port=endpoint["port"],
                policy=req.server_policy,
            )
            records = await self._run_probes(
                record,
                [endpoint["port"]],
                timeout_s,
                target_label=f"{endpoint['host']}:{endpoint['port']}",
            )

        record.attempts = records
        record.reselect_within_attempt_observed = any(
            attempt["reselect_within_attempt"] for attempt in records
        )
        record.status = "completed"
        record.completed_at = time.time()
        record.add_event(
            "completed",
            "；".join(f"{attempt['label']}：{attempt['outcome_text']}" for attempt in records),
        )

    async def _run_probes(
        self,
        record: VersionDiagRound,
        ports: List[int],
        timeout_s: float,
        *,
        target_label: str,
        host_override: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        endpoint = record.endpoint
        host = host_override or str(endpoint.get("host") or DIAG_HOST)

        async def one(profile: Dict[str, Any]) -> Dict[str, Any]:
            record.add_event(
                "attempt_started",
                f"{profile['label']} 发起一次真实连接尝试（{target_label}）",
                client_versions=profile["versions"],
            )
            observation = await run_probe(
                host,
                ports[0],
                list(profile["versions"]),
                timeout_s,
            )
            attempt = attempt_snapshot(profile, observation)
            record.add_event(
                "attempt_finished",
                f"{profile['label']}：首包 {attempt['first_initial_version_label']}，"
                f"VN {attempt['version_negotiation_labels'] or '未收到'}，"
                f"最终 {attempt['final_handshake_version_label']}，{attempt['outcome_text']}",
                attempt=profile["key"],
                outcome=attempt["outcome"],
            )
            return attempt

        # Both profiles of one round run at the same time; separate UDP sockets,
        # separate QuicConnection objects, separate connection attempts.
        results = await asyncio.gather(
            *(one(profile) for profile in CLIENT_PROFILES),
            return_exceptions=True,
        )
        attempts: List[Dict[str, Any]] = []
        for profile, result in zip(CLIENT_PROFILES, results):
            if isinstance(result, BaseException):
                attempts.append(
                    {
                        "key": profile["key"],
                        "label": profile["label"],
                        "client_versions": profile["versions"],
                        "client_versions_text": version_spec_text(profile["versions"]),
                        "outcome": "unverified",
                        "outcome_text": OUTCOME_TEXT["unverified"],
                        "version_negotiation_received": False,
                        "version_negotiation_versions": [],
                        "version_negotiation_labels": [],
                        "handshake_completed": False,
                        "first_initial_version": None,
                        "first_initial_version_label": "—",
                        "final_handshake_version": None,
                        "final_handshake_version_label": "—",
                        "no_common_version": False,
                        "reselect_within_attempt": False,
                        "timed_out": False,
                        "duration_ms": 0,
                        "error": f"{type(result).__name__}: {result}",
                    }
                )
            else:
                attempts.append(result)
        return attempts


version_diag_manager = VersionDiagManager()
