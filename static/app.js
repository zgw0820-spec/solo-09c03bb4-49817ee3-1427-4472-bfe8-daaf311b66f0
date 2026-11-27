const $ = (id) => document.getElementById(id);

let currentDrillId = null;
let controlsDisabled = false;

// Version diagnostics can run several rounds at once, independently of uploads.
const vnRounds = new Map(); // diag_id -> latest snapshot
let vnConfig = null;

const statusText = {
  queued: "排队中",
  starting: "启动服务",
  uploading: "上传中",
  completed: "完成",
  failed: "失败",
  cancelled: "已取消",
};

const switchText = {
  idle: "尚未切换",
  verifying: "等待服务端验证…",
  success: "切换成功",
  timeout_reverting: "超时，正在退回…",
  reverted: "已超时退回旧端口",
  failed: "切换失败",
};

const segmentStatusText = {
  pending: "待发送",
  sending: "发送中",
  retrying: "重试中",
  acknowledged: "已确认",
};

function formatBytes(value) {
  const n = Number(value || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`;
  return `${(n / 1024 / 1024).toFixed(2)} MiB`;
}

function portText(value) {
  return value === null || value === undefined ? "—" : String(value);
}

function readForm() {
  return {
    segment_count: Number($("segmentCount").value),
    segment_size_kib: Number($("segmentSize").value),
    switch_after: Number($("switchAfter").value),
    segment_delay_ms: Number($("segmentDelay").value),
    validation_timeout_ms: Number($("validationTimeout").value),
    loss_rate: Number($("lossRate").value),
  };
}

function setControlsDisabled(disabled) {
  controlsDisabled = disabled;
  ["btnSuccess", "btnTimeout", "btnCustom"].forEach((id) => {
    $(id).disabled = disabled;
  });
}

async function startDrill(overrides = {}) {
  if (controlsDisabled) return;
  const payload = { ...readForm(), ...overrides };
  if (overrides.loss_rate !== undefined) $("lossRate").value = overrides.loss_rate;

  setControlsDisabled(true);
  $("drillStatus").textContent = "创建中…";
  try {
    const response = await fetch("/api/drills", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!response.ok) {
      const detail = await response.text();
      throw new Error(`HTTP ${response.status}: ${detail}`);
    }
    const drill = await response.json();
    currentDrillId = drill.drill_id;
    renderDrill(drill);
  } catch (error) {
    $("drillStatus").textContent = "启动失败";
    $("switchDetail").textContent = String(error);
    setControlsDisabled(false);
  }
}

function renderPorts(drill, server, peer, relay) {
  const sw = drill.switch || {};
  $("oldPort").textContent = portText(relay.old_port ?? sw.old_port);
  $("newPort").textContent = portText(relay.trial_port ?? relay.new_port ?? sw.new_port);
  $("activePort").textContent = portText(relay.active_port ?? sw.active_port);

  const actualPort = peer.active_peer_port ?? peer.actual_peer_port ?? sw.actual_peer_port;
  $("actualPeerPort").textContent = portText(actualPort);
  $("serverPeer").textContent = peer.last_peer_ip
    ? `实际 peer：${peer.last_peer_ip}:${portText(peer.last_peer_port)}`
    : "实际 peer：等待 QUIC 报文";

  $("activePathValidated").textContent =
    peer.active_path_validated === undefined
      ? "QUIC 路径验证状态：—"
      : `QUIC 主路径已验证：${peer.active_path_validated ? "是" : "验证中/未验证"}`;

  const observed = (peer.observed_ports || [])
    .slice(-8)
    .map((item) => `${item.ip}:${item.port}`)
    .join("、");
  $("observedPorts").textContent = observed || "—";
  $("validatedPorts").textContent = (peer.validated_ports || []).join("、") || "—";
  $("droppedC2s").textContent = relay.dropped_c2s ?? 0;
  $("droppedS2c").textContent = relay.dropped_s2c ?? 0;
}

function renderMetrics(drill, server) {
  const uniqueBytes = Number(server.unique_bytes || 0);
  const totalBytes = Number(drill.total_bytes || server.total_bytes || 0);
  const percent = totalBytes ? Math.min(100, (uniqueBytes / totalBytes) * 100) : 0;
  $("receivedBytes").textContent = `${uniqueBytes} / ${totalBytes} B`;
  $("byteProgress").style.width = `${percent}%`;
  const uniqueSegments = server.unique_segment_count ?? server.received_segment_count ?? 0;
  $("segmentProgress").textContent =
    `${uniqueSegments} / ${drill.segment_count} 段已写入 · ` +
    `${formatBytes(uniqueBytes)} / ${formatBytes(totalBytes)} · ${percent.toFixed(1)}%`;
  $("duplicateCount").textContent = server.duplicate_received ?? 0;
  $("writeCount").textContent = server.storage_write_syscalls ?? 0;
  const cid = drill.quic_connection_id || server.connection_id;
  $("quicCid").textContent = cid ? `QUIC ODCID：${cid.slice(0, 16)}…（全程不变）` : "QUIC ODCID：—";
  $("drillId").textContent = `drill_id：${drill.drill_id}`;
}

function renderSwitch(drill) {
  const sw = drill.switch || {};
  const result = $("switchResult");
  result.textContent = switchText[sw.state] || sw.state || "—";
  $("switchDetail").textContent = sw.detail || `切换段索引：${drill.switch_index}`;
  result.style.color =
    sw.state === "success"
      ? "var(--success)"
      : sw.state === "reverted" || sw.state === "timeout_reverting"
        ? "var(--warning)"
        : sw.state === "failed"
          ? "var(--danger)"
          : "var(--primary)";
}

function renderSegments(drill) {
  const grid = $("segmentGrid");
  if (!drill.segments?.length) {
    grid.innerHTML = '<p class="muted">暂无分段。</p>';
    return;
  }
  grid.innerHTML = drill.segments
    .map((segment) => {
      const classes = ["segment", segment.status];
      if (segment.duplicate_ack) classes.push("duplicate");
      const status = segmentStatusText[segment.status] || segment.status;
      const ack = segment.last_ack || segment.ack || {};
      const meta = [
        `#${segment.index} · ${formatBytes(segment.size)}`,
        `尝试 ${segment.attempts || 0} · stream ${segment.stream_id ?? "—"}`,
        ack.duplicate ? "重复 ACK，未重复写入" : ack.storage_write_performed === false ? "幂等抑制" : "首次写入一次",
      ].join("<br />");
      return `<article class="${classes.join(" ")}">
        <div class="top"><span>段 ${segment.index}</span><span class="status">${status}</span></div>
        <div class="meta">${meta}</div>
      </article>`;
    })
    .join("");
}

function renderLog(drill) {
  const lines = (drill.events || []).slice(-80);
  $("eventLog").innerHTML = lines
    .map((event) => {
      const time = new Date(event.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
      const message = String(event.message || "").replaceAll("<", "&lt;");
      return `<div class="log-line"><span class="log-time">${time}</span><span class="log-kind">${event.kind}</span><span>${message}</span></div>`;
    })
    .join("");
  $("eventLog").scrollTop = $("eventLog").scrollHeight;
}

function renderDrill(drill) {
  const badge = $("drillStatus");
  badge.textContent = statusText[drill.status] || drill.status;
  badge.className = `badge ${drill.status || "idle"}`;

  renderSwitch(drill);
  const server = drill.server || {};
  const peer = server.peer || {};
  const relay = drill.relay || {};
  renderPorts(drill, server, peer, relay);
  renderMetrics(drill, server);
  renderSegments(drill);
  renderLog(drill);

  if (["completed", "failed", "cancelled"].includes(drill.status)) {
    setControlsDisabled(false);
  }
}

async function poll() {
  if (!currentDrillId) return;
  try {
    const response = await fetch(`/api/drills/${currentDrillId}`, { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    renderDrill(await response.json());
  } catch (error) {
    $("globalHealth").textContent = `轮询失败：${error.message}`;
    $("globalHealth").className = "connection-pill bad";
  }
}

$("btnSuccess").addEventListener("click", () =>
  startDrill({ loss_rate: 0, label: "成功路径：不丢包，预期服务端验证新端口" })
);
$("btnTimeout").addEventListener("click", () =>
  startDrill({ loss_rate: 1, label: "丢包路径：试切新端口全丢包，预期超时退回" })
);
$("btnCustom").addEventListener("click", () => startDrill());

function versionName(version) {
  if (version === null || version === undefined) return "—";
  const table = { 1: "v1", 1798521807: "v2" };
  return table[version] || `未知(0x${Number(version).toString(16).padStart(8, "0")})`;
}

function versionLabel(version) {
  if (version === null || version === undefined) return "—";
  return `${versionName(version)} (0x${Number(version).toString(16).padStart(8, "0")})`;
}

function versionListText(versions) {
  if (!versions || !versions.length) return "—";
  return versions.map((version) => versionName(version)).join("、");
}

const vnOutcomeClass = {
  negotiated: "ok",
  reselect: "ok",
  no_common_version: "bad",
  unverified: "warn",
  incomplete: "warn",
};

function outcomeText(value) {
  const fallback = {
    negotiated: "协商完成",
    reselect: "同次连接内改选版本后完成",
    no_common_version: "无共同版本",
    unverified: "未核实",
    incomplete: "握手未完成",
  };
  return (vnConfig?.outcome_text || {})[value] || fallback[value] || value;
}

function renderVnPolicies() {
  const row = $("vnPolicyRow");
  if (!vnConfig) return;
  row.innerHTML = (vnConfig.server_policies || [])
    .map((policy) => {
      const versions = versionListText(policy.supported_versions);
      const status = !vnConfig.listener_check_ok
        ? '<span class="vn-chip meta">未检查服务端监听</span>'
        : policy.listening
          ? '<span class="vn-chip ok">监听就绪</span>'
          : `<span class="vn-chip bad">监听未就绪${policy.listener_error ? `：${policy.listener_error}` : ""}</span>`;
      return `<div class="vn-policy">
        <strong>${policy.label} ${status}</strong>
        <small>监听 <code>${policy.host}:${policy.port}</code> · 支持 ${versions}</small>
      </div>`;
    })
    .join("");
}

function renderVnAttempt(attempt) {
  const outcomeClass = vnOutcomeClass[attempt.outcome] || "warn";
  const vnReceived = attempt.version_negotiation_received
    ? `<span class="vn-chip ok">收到：${versionListText(attempt.version_negotiation_versions)}</span>`
    : '<span class="vn-chip none">未收到版本协商报文</span>';
  const finalVersion = attempt.handshake_completed
    ? versionLabel(attempt.final_handshake_version)
    : "未完成";
  const reselect = attempt.reselect_within_attempt
    ? '<span class="vn-chip ok">同次连接内改选</span>'
    : "";
  const timedOut = attempt.timed_out ? '<span class="vn-chip warn">等待超时</span>' : "";
  const error = attempt.error
    ? `<p class="vn-error">${String(attempt.error).replaceAll("<", "&lt;")}</p>`
    : "";

  return `<article class="vn-attempt ${outcomeClass}">
    <div class="vn-attempt-head">
      <span class="vn-attempt-label">${attempt.label}</span>
      <span class="vn-outcome ${outcomeClass}">${attempt.outcome_text || outcomeText(attempt.outcome)}</span>
    </div>
    <dl class="vn-facts">
      <div>
        <dt>客户端声明版本</dt>
        <dd>${attempt.client_versions_text || versionListText(attempt.client_versions)}</dd>
      </div>
      <div>
        <dt>实发首个 Initial 版本</dt>
        <dd class="vn-strong">${attempt.first_initial_version_label || versionLabel(attempt.first_initial_version)}</dd>
      </div>
      <div>
        <dt>收到的版本协商列表</dt>
        <dd>${vnReceived}</dd>
      </div>
      <div>
        <dt>最终握手版本</dt>
        <dd class="vn-strong">${finalVersion}</dd>
      </div>
    </dl>
    <div class="vn-tags">
      ${attempt.no_common_version ? '<span class="vn-chip bad">双方无交集</span>' : ""}
      ${reselect}
      ${timedOut}
      <span class="vn-chip meta">ODCID ${attempt.odcid ? attempt.odcid.slice(0, 12) + "…" : "—"}</span>
      <span class="vn-chip meta">本地端口 ${portText(attempt.local_port)}</span>
      <span class="vn-chip meta">连接尝试 ${attempt.connection_attempts ?? 1} 次</span>
      <span class="vn-chip meta">${Number(attempt.duration_ms || 0).toFixed(0)} ms</span>
    </div>
    ${error}
  </article>`;
}

function renderVnRound(round) {
  const endpoint = round.endpoint || {};
  const policyLine = endpoint.label
    ? `${endpoint.label} · <code>${endpoint.host}:${endpoint.port}</code> · 支持 ${versionListText(endpoint.supported_versions)}`
    : "—";
  const targetText =
    round.params?.target === "silent" ? "无响应目标（仅发首包）" : "真实服务端监听";
  const attempts = round.attempts || [];
  const statusMap = {
    queued: "排队中",
    running: "连接尝试中…",
    completed: "已完成",
    failed: "失败",
  };
  const body = attempts.length
    ? attempts.map(renderVnAttempt).join("")
    : '<p class="muted">正在进行两次真实连接尝试…</p>';
  const error = round.error
    ? `<p class="vn-error">${String(round.error).replaceAll("<", "&lt;")}</p>`
    : "";

  return `<article class="vn-round ${round.status}">
    <div class="vn-round-head">
      <div>
        <strong>${round.label || round.diag_id}</strong>
        <small>${policyLine} · ${targetText}</small>
      </div>
      <span class="badge ${round.status === "completed" ? "completed" : round.status === "failed" ? "failed" : "running"}">
        ${statusMap[round.status] || round.status}
      </span>
    </div>
    ${body}
    ${error}
  </article>`;
}

function renderVnRounds() {
  const container = $("vnRounds");
  const rounds = [...vnRounds.values()].sort((a, b) => b.created_at - a.created_at);
  if (!rounds.length) {
    container.innerHTML =
      '<p class="muted">尚未运行诊断。每轮会各发起一次“仅 v1 客户端”和“首选 v2 兼容 v1 客户端”的真实连接尝试。</p>';
    return;
  }
  container.innerHTML = rounds.map(renderVnRound).join("");

  const running = rounds.filter((round) => round.status === "running" || round.status === "queued");
  const badge = $("vnRoundBadge");
  badge.textContent = running.length
    ? `${running.length} 轮进行中`
    : `最近一轮：${rounds[0].status === "completed" ? "已完成" : "失败"}`;
  badge.className = `badge ${running.length ? "running" : rounds[0].status === "failed" ? "failed" : "completed"}`;
}

async function startVersionDiag() {
  const payload = {
    server_policy: $("vnServerPolicy").value,
    target: $("vnTarget").value,
    attempt_timeout_ms: Number($("vnTimeout").value),
  };
  const button = $("btnVersionDiag");
  button.disabled = true;
  try {
    const response = await fetch("/api/version-diag", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}: ${await response.text()}`);
    const round = await response.json();
    vnRounds.set(round.diag_id, round);
    renderVnRounds();
  } catch (error) {
    $("vnRoundBadge").textContent = `启动失败：${error.message}`;
    $("vnRoundBadge").className = "badge failed";
  } finally {
    button.disabled = false;
  }
}

async function pollVersionDiag() {
  const active = [...vnRounds.values()].filter(
    (round) => round.status === "running" || round.status === "queued"
  );
  if (!active.length) return;
  await Promise.all(
    active.map(async (round) => {
      try {
        const response = await fetch(`/api/version-diag/${round.diag_id}`, { cache: "no-store" });
        if (!response.ok) return;
        vnRounds.set(round.diag_id, await response.json());
      } catch (error) {
        /* keep previous snapshot; next tick retries */
      }
    })
  );
  renderVnRounds();
}

async function loadVersionDiagConfig() {
  try {
    const response = await fetch("/api/version-diag/config", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    vnConfig = await response.json();
    renderVnPolicies();
  } catch (error) {
    $("vnPolicyRow").innerHTML = `<p class="muted">读取版本策略失败：${error.message}</p>`;
  }
}

$("btnVersionDiag").addEventListener("click", startVersionDiag);

setInterval(pollVersionDiag, 500);
loadVersionDiagConfig();

fetch("/api/health")
  .then((r) => r.json())
  .then(() => {
    $("globalHealth").textContent = "Web 控制台正常";
    $("globalHealth").className = "connection-pill ok";
  })
  .catch((error) => {
    $("globalHealth").textContent = `Web 异常：${error}`;
    $("globalHealth").className = "connection-pill bad";
  });

setInterval(poll, 650);
