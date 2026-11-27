"""QUIC version helpers and a single-attempt version-negotiation probe.

The probe performs one real client handshake attempt against a QUIC server and
records three pieces of evidence that the drill page shows verbatim:

1. the version carried by the first Initial packet the client actually sent;
2. the version list carried by the Version Negotiation (VN) packet received
   during that same attempt, if any;
3. the version the handshake finally completed with, if it completed.

aioquic 1.2.0 performs incompatible version negotiation natively: when a VN
packet is received it discards the current flight, resets the packet number and
sends a new Initial with a common version *on the same QuicConnection object*.
The probe therefore creates exactly one connection and one UDP socket per
attempt, which is what ``reselect_within_attempt`` reports.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from aioquic.asyncio import QuicConnectionProtocol
from aioquic.buffer import Buffer
from aioquic.quic import events
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.packet import (
    QuicPacketType,
    QuicProtocolVersion,
    pull_quic_header,
)

from .framing import ALPN_PROTOCOL

VERSION_1 = int(QuicProtocolVersion.VERSION_1)
VERSION_2 = int(QuicProtocolVersion.VERSION_2)

VERSION_NAMES = {VERSION_1: "v1", VERSION_2: "v2"}

# Server policies exposed by the drill page, mapped to the environment variable
# that carries the dedicated diagnostic listener port on the QUIC server.
SERVER_POLICY_ENV = {
    "v1_only": "SERVER_DIAG_V1_PORT",
    "v2_only": "SERVER_DIAG_V2_PORT",
}
SERVER_POLICY_LABELS = {
    "v1_only": "服务端仅支持 v1",
    "v2_only": "服务端仅支持 v2",
}
SERVER_POLICY_VERSIONS = {
    "v1_only": [VERSION_1],
    "v2_only": [VERSION_2],
}


def version_name(version: Optional[int]) -> str:
    if version is None:
        return "—"
    return VERSION_NAMES.get(int(version), "未知")


def version_label(version: Optional[int]) -> str:
    if version is None:
        return "—"
    return f"{version_name(version)} (0x{int(version):08x})"


def version_labels(versions: List[int]) -> List[str]:
    return [version_label(version) for version in versions]


def parse_version_spec(spec: str) -> List[int]:
    """Parse ``"v1,v2"`` (or ``"1,2"`` / hex) into an ordered version list."""
    versions: List[int] = []
    for raw in spec.split(","):
        token = raw.strip().lower()
        if not token:
            continue
        if token in ("v1", "1"):
            version = VERSION_1
        elif token in ("v2", "2"):
            version = VERSION_2
        else:
            try:
                version = int(token, 0)
            except ValueError as exc:
                raise ValueError(f"unknown QUIC version: {raw!r}") from exc
        if version not in versions:
            versions.append(version)
    if not versions:
        raise ValueError("at least one QUIC version is required")
    return versions


def version_spec_text(versions: List[int]) -> str:
    return ",".join(version_name(version) for version in versions)


@dataclass
class ProbeObservation:
    """Everything observed during one client connection attempt."""

    client_versions: List[int]
    first_initial_version: Optional[int] = None
    initial_versions: List[int] = field(default_factory=list)
    version_negotiation_received: bool = False
    version_negotiation_versions: List[int] = field(default_factory=list)
    handshake_completed: bool = False
    final_handshake_version: Optional[int] = None
    odcid: Optional[str] = None
    local_port: Optional[int] = None
    connection_attempts: int = 1
    timed_out: bool = False
    duration_ms: float = 0.0
    error: Optional[str] = None


def classify_observation(observation: ProbeObservation) -> Dict[str, Any]:
    """Derive the drill verdict from the raw evidence.

    - handshake completed  -> ``negotiated``
    - VN received this attempt and client/server versions do not intersect
      -> ``no_common_version`` (无共同版本)
    - handshake did not complete and no VN was received this attempt
      -> ``unverified`` (未核实)
    - VN received, a common version existed, yet the handshake still failed
      -> ``incomplete``
    """

    client_versions = [int(version) for version in observation.client_versions]
    server_versions = (
        [int(version) for version in observation.version_negotiation_versions]
        if observation.version_negotiation_received
        else []
    )
    common_versions = [
        version for version in client_versions if version in server_versions
    ]

    if observation.handshake_completed:
        outcome = "negotiated"
    elif observation.version_negotiation_received and not common_versions:
        outcome = "no_common_version"
    elif not observation.version_negotiation_received:
        outcome = "unverified"
    else:
        outcome = "incomplete"

    reselect = bool(
        observation.handshake_completed
        and observation.version_negotiation_received
        and observation.first_initial_version is not None
        and observation.final_handshake_version is not None
        and int(observation.first_initial_version)
        != int(observation.final_handshake_version)
    )

    return {
        "common_versions": common_versions,
        "no_common_version": bool(
            observation.version_negotiation_received and not common_versions
        ),
        "reselect_observed": reselect,
        # One QuicConnection + one UDP socket + one connect() per attempt means
        # any version reselection necessarily happened inside this attempt.
        "reselect_within_attempt": reselect,
        "outcome": outcome,
    }


def _parse_long_header_version(data: bytes, host_cid_length: int) -> Optional[int]:
    try:
        buf = Buffer(data=data)
        header = pull_quic_header(buf, host_cid_length=host_cid_length)
    except (TypeError, ValueError):
        return None
    if header.packet_type == QuicPacketType.INITIAL and header.version is not None:
        return int(header.version)
    return None


class _TrackingConnection(QuicConnection):
    """QuicConnection that records sent Initial versions and received VN packets."""

    def __init__(
        self,
        *,
        configuration: QuicConfiguration,
        observation: ProbeObservation,
    ) -> None:
        super().__init__(configuration=configuration)
        self._observation = observation
        self._recording = True

    def stop_recording(self) -> None:
        self._recording = False

    def datagrams_to_send(self, now: float) -> List[Tuple[bytes, Any]]:
        datagrams = super().datagrams_to_send(now=now)
        if self._recording:
            for data, _addr in datagrams:
                version = _parse_long_header_version(
                    data, self._configuration.connection_id_length
                )
                if version is None:
                    continue
                if self._observation.first_initial_version is None:
                    self._observation.first_initial_version = version
                self._observation.initial_versions.append(version)
        return datagrams

    def receive_datagram(self, data: bytes, addr: Any, now: float) -> None:
        if self._recording:
            self._record_version_negotiation(data)
        super().receive_datagram(data, addr, now=now)

    def _record_version_negotiation(self, data: bytes) -> None:
        try:
            buf = Buffer(data=data)
            header = pull_quic_header(
                buf, host_cid_length=self._configuration.connection_id_length
            )
        except (TypeError, ValueError):
            return
        # A VN packet is only evidence for this attempt when it answers our
        # own connection ID (RFC 9000 section 6 / RFC 9368 section 4).
        if (
            header.packet_type == QuicPacketType.VERSION_NEGOTIATION
            and header.destination_cid == self.host_cid
        ):
            self._observation.version_negotiation_received = True
            for version in header.supported_versions:
                value = int(version)
                if value not in self._observation.version_negotiation_versions:
                    self._observation.version_negotiation_versions.append(value)


class _ProbeProtocol(QuicConnectionProtocol):
    def __init__(
        self,
        connection: QuicConnection,
        observation: ProbeObservation,
        done: "asyncio.Future[None]",
    ) -> None:
        super().__init__(connection)
        self._observation = observation
        self._done = done

    def _finish(self) -> None:
        if not self._done.done():
            self._done.set_result(None)

    def quic_event_received(self, event: events.QuicEvent) -> None:
        super().quic_event_received(event)
        if isinstance(event, events.HandshakeCompleted):
            self._observation.handshake_completed = True
            self._observation.final_handshake_version = int(self._quic._version)  # noqa: SLF001
            self._finish()
        elif isinstance(event, events.ConnectionTerminated):
            self._observation.error = (
                "connection terminated: "
                f"error_code=0x{int(event.error_code):x} "
                f"reason={event.reason_phrase!r}"
            )
            self._finish()


class SilentTarget:
    """A bound UDP endpoint that never answers (deterministic timeout target)."""

    def __init__(self) -> None:
        self.transport: Optional[asyncio.DatagramTransport] = None

    @property
    def port(self) -> int:
        assert self.transport is not None
        sock = self.transport.get_extra_info("socket")
        return int(sock.getsockname()[1])

    async def __aenter__(self) -> "SilentTarget":
        loop = asyncio.get_running_loop()
        transport, _protocol = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, local_addr=("127.0.0.1", 0)
        )
        self.transport = transport
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        if self.transport is not None:
            self.transport.close()
            self.transport = None


async def run_probe(
    host: str,
    port: int,
    client_versions: List[int],
    timeout_s: float,
) -> ProbeObservation:
    """Make one real QUIC connection attempt and return the observed evidence."""

    observation = ProbeObservation(client_versions=list(client_versions))
    started = time.monotonic()

    configuration = QuicConfiguration(
        is_client=True,
        alpn_protocols=[ALPN_PROTOCOL],
        max_data=1024 * 1024,
        max_stream_data=1024 * 1024,
    )
    configuration.supported_versions = list(client_versions)
    configuration.verify_mode = ssl.CERT_NONE
    configuration.server_name = "quic-nat-drill"

    loop = asyncio.get_running_loop()
    done: "asyncio.Future[None]" = loop.create_future()
    connection = _TrackingConnection(
        configuration=configuration, observation=observation
    )
    observation.odcid = connection._original_destination_connection_id.hex()  # noqa: SLF001

    transport: Optional[asyncio.DatagramTransport] = None
    protocol: Optional[_ProbeProtocol] = None
    try:
        infos = await loop.getaddrinfo(
            host, port, family=socket.AF_INET, type=socket.SOCK_DGRAM
        )
        if not infos:
            raise RuntimeError(f"could not resolve diagnostic target {host}:{port}")
        target = infos[0][4][:2]

        transport, protocol = await loop.create_datagram_endpoint(
            lambda: _ProbeProtocol(connection, observation, done),
            local_addr=("0.0.0.0", 0),
        )
        sock = transport.get_extra_info("socket")
        if sock is not None:
            observation.local_port = int(sock.getsockname()[1])

        # Exactly one connect() call: the aioquic handshake and any native
        # version reselection happen inside this single attempt.
        protocol.connect(target)
        try:
            await asyncio.wait_for(asyncio.shield(done), timeout=timeout_s)
        except asyncio.TimeoutError:
            observation.timed_out = True
    except Exception as exc:  # pragma: no cover - defensive
        observation.error = f"{type(exc).__name__}: {exc}"
    finally:
        observation.duration_ms = round((time.monotonic() - started) * 1000.0, 1)
        connection.stop_recording()
        if protocol is not None:
            # Best-effort CONNECTION_CLOSE, then tear the timer down before the
            # socket closes so no later callback tries to send on it.
            with contextlib.suppress(Exception):
                protocol.close()
            timer = getattr(protocol, "_timer", None)
            if timer is not None:
                with contextlib.suppress(Exception):
                    timer.cancel()
        if transport is not None:
            transport.close()

    return observation
