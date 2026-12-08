// AI Workbench browser client.
const API_ROOT = "/api";
const $ = (selector) => document.querySelector(selector);

const logStream = $("#logStream");
const flowNodes = [...document.querySelectorAll(".flow-node")];
const interactionTitle = $("#interactionTitle");
const interactionDescription = $("#interactionDescription");
const interactionBody = $("#interactionBody");
let runState = null;
let selectedNode = "input";
let streamController = null;
let reconnectTimer = null;
let manuallySelected = false;
let activeOutputId = null;
let jsonMode = "tree";
let lastRunInput = "AI 工作台多类型产物";
let recentRunsRequest = null;
const artifactCache = new Map();
const artifactRequests = new Map();
const recentRunsRefreshStatuses = new Set(["waiting_user", "completed", "cancelled", "failed"]);

const statusLabels = {
  waiting_user: ["等待用户", "waiting"],
  running: ["运行中", "running"],
  completed: ["运行完成", "completed"],
  cancelled: ["已停止", "cancelled"],
  failed: ["运行失败", "cancelled"],
};
const nodeStatusMeta = {
  completed: ["done", "✓", "已完成"],
  running: ["running", "•", "运行中"],
  waiting_user: ["waiting", "!", "等待操作"],
  pending: ["pending", "·", "尚未开始"],
  skipped: ["pending", "—", "已跳过"],
};

async function api(path, options = {}) {
  const response = await fetch(`${API_ROOT}${path}`, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || data.error || `HTTP ${response.status}`);
  return data;
}

function showToast(message) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.add("show");
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => toast.classList.remove("show"), 2200);
}

function escapeHtml(value) {
  return String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
}

function timeText(iso) {
  return iso ? new Date(iso).toLocaleTimeString("zh-CN", { hour12: false }) : "—";
}

function durationText(seconds) {
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

const historyPhaseMeta = {
  waiting_input: ["waiting", "等待输入"],
  search: ["running", "生成中"],
  organize: ["running", "整理中"],
  review: ["waiting", "等待审批"],
  report: ["running", "生成结果"],
  ready: ["running", "等待执行"],
  running: ["running", "执行中"],
  resume_ready: ["running", "等待恢复"],
  completed: ["success", "已完成"],
  rejected: ["neutral", "已拒绝"],
  cancelled: ["neutral", "已取消"],
  failed: ["neutral", "运行失败"],
};

function historyTimeText(iso) {
  if (!iso) return "";
  return new Date(iso).toLocaleString("zh-CN", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
  });
}

async function loadRecentRuns() {
  if (recentRunsRequest) return recentRunsRequest;
  const container = $("#recentRuns");
  recentRunsRequest = (async () => {
    try {
      const data = await api("/runs?limit=8");
      if (!data.items.length) {
        container.innerHTML = `<span class="recent-runs-empty">暂无历史 Run</span>`;
        return;
      }
      container.innerHTML = data.items.map((item) => {
        const [dotClass, phaseLabel] = historyPhaseMeta[item.phase] || ["neutral", item.phase];
        const selected = item.run_id === runState?.run_id ? " selected" : "";
        return `<button class="recent-run${selected}" data-history-run-id="${escapeHtml(item.run_id)}" type="button">
          <span class="run-dot ${dotClass}"></span>
          <span><b>${escapeHtml(item.workflow_name)}</b><small>${escapeHtml(phaseLabel)} · ${escapeHtml(historyTimeText(item.updated_at))}</small></span>
        </button>`;
      }).join("");
    } catch {
      container.innerHTML = `<span class="recent-runs-empty">历史 Run 读取失败</span>`;
    }
  })();
  try {
    return await recentRunsRequest;
  } finally {
    recentRunsRequest = null;
  }
}

function elapsedForState(state) {
  if (["completed", "cancelled", "failed"].includes(state.status)) return state.elapsed_seconds;
  const localElapsed = Math.max(0, Math.floor((Date.now() - new Date(state.created_at).getTime()) / 1000));
  return Math.max(state.elapsed_seconds, localElapsed);
}

function renderHeader(state) {
  const [label, className] = statusLabels[state.status] || [state.status, "waiting"];
  $("#runStatus").textContent = label;
  $("#runStatus").className = `status-pill ${className}`;
  $("#runId").textContent = state.run_id;
  $("#startedAt").textContent = timeText(state.created_at);
  $("#elapsedTime").textContent = durationText(elapsedForState(state));
  const activeIndex = state.nodes.findIndex((node) => node.id === state.current_node_id);
  $("#nodeProgress").textContent = activeIndex >= 0 ? `${activeIndex + 1} / ${state.nodes.length}` : `${state.nodes.length} / ${state.nodes.length}`;
  $("#statusText").textContent = label;
  const active = state.nodes.find((node) => node.id === state.current_node_id);
  $("#flowSummary").textContent = active ? `${state.nodes.length} 个节点 · ${active.name}` : `${state.nodes.length} 个节点 · ${label}`;
  $("#run-title").textContent = state.workflow_name;
  $(".breadcrumb strong").textContent = state.workflow_name;
  $("#stopButton").disabled = ["completed", "cancelled", "failed"].includes(state.status);
  $("#rerunButton span:last-child").textContent = "重新运行";
}

function renderFlow(state) {
  state.nodes.forEach((node) => {
    const element = document.querySelector(`[data-node="${node.id}"]`);
    const [className, symbol, text] = nodeStatusMeta[node.status];
    element.className = `flow-node ${className}${selectedNode === node.id ? " selected" : ""}`;
    const badge = element.querySelector(".node-state");
    badge.className = `node-state ${className}`;
    badge.textContent = symbol;
    element.querySelector("em").textContent = text;
    element.querySelector("b").textContent = node.name;
    element.querySelector("small").textContent = node.type === "human" ? "用户交互" : "智能体";
  });
  document.querySelectorAll(".connector").forEach((connector, index) => {
    connector.className = `connector ${state.nodes[index]?.status === "completed" ? "done" : "pending"}`;
  });
}

function setWorkspaceTab(tabName) {
  document.querySelectorAll("[data-workspace-tab]").forEach((tab) => {
    const active = tab.dataset.workspaceTab === tabName;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
  });
  $("#resultTabPanel").hidden = tabName !== "result";
  $("#logsTabPanel").hidden = tabName !== "logs";
  $("#logActions").hidden = tabName !== "logs";
}

function renderIdleState() {
  const idleNodes = [
    ["input", "配置测试主题", "用户输入"],
    ["search", "生成文字与 JSON", "智能体"],
    ["organize", "生成 HTML 报告", "智能体"],
    ["review", "确认产物预览", "用户确认"],
    ["report", "生成 Excel 汇总", "智能体"],
  ];
  runState = null;
  selectedNode = "input";
  activeOutputId = null;
  $("#runStatus").textContent = "待运行";
  $("#runStatus").className = "status-pill waiting";
  $("#runId").textContent = "—";
  $("#startedAt").textContent = "—";
  $("#elapsedTime").textContent = "0s";
  $("#nodeProgress").textContent = `0 / ${idleNodes.length}`;
  $("#statusText").textContent = "待运行";
  $("#flowSummary").textContent = `${idleNodes.length} 个节点 · 等待点击运行`;
  $("#run-title").textContent = "多类型产物测试";
  $(".breadcrumb strong").textContent = "多类型产物测试";
  idleNodes.forEach(([id, name, type], index) => {
    const element = document.querySelector(`[data-node="${id}"]`);
    element.className = `flow-node pending${index === 0 ? " selected" : ""}`;
    element.querySelector("small").textContent = type;
    element.querySelector("b").textContent = name;
    element.querySelector("em").textContent = "尚未开始";
    const badge = element.querySelector(".node-state");
    badge.className = "node-state pending";
    badge.textContent = "·";
  });
  document.querySelectorAll(".connector").forEach((connector) => { connector.className = "connector pending"; });
  interactionTitle.textContent = "配置测试主题";
  interactionDescription.textContent = "填写主题后点击运行，届时才会创建 Run。";
  interactionBody.innerHTML = `<form class="interaction-form" data-action="create-run">
    <div class="field"><label for="keywordInput">测试主题</label><input id="keywordInput" name="keyword" value="${escapeHtml(lastRunInput)}" required /></div>
    <button class="button primary" type="submit">运行</button>
  </form>`;
  logStream.innerHTML = `<div class="empty-log">运行后将在这里显示节点日志</div>`;
  $("#logCount").textContent = "0";
  $("#artifactTabs").innerHTML = `<span class="empty-artifacts">运行后将在这里显示节点产物</span>`;
  $("#outputCount").textContent = "0 个输出";
  $(".result-source").textContent = "节点输出";
  $(".result-summary b").textContent = "结果尚未生成";
  $(".result-summary p").textContent = "点击运行后，节点产物将在这里按类型展示";
  $("#viewerModes").innerHTML = "";
  $("#artifactMeta").textContent = "等待运行";
  $("#tableView").hidden = true;
  $("#jsonViewer").hidden = true;
  $("#textViewer").hidden = true;
  $("#htmlViewer").hidden = true;
  $("#resultCount").textContent = "等待运行";
  $("#stopButton").disabled = true;
  $("#rerunButton span:last-child").textContent = "运行";
  setWorkspaceTab("result");
}

function renderLogs(state) {
  const logs = state.logs.filter((item) => item.node_id === selectedNode);
  logStream.innerHTML = logs.map((item) => `<div class="log-line">
    <span class="log-time">${timeText(item.timestamp)}</span>
    <span class="log-level ${item.level.toLowerCase()}">${escapeHtml(item.level)}</span>
    <span>${escapeHtml(item.message)}</span>
  </div>`).join("") || `<div class="empty-log">该节点暂无日志</div>`;
  logStream.scrollTop = logStream.scrollHeight;
  $("#logCount").textContent = logs.length;
}

function renderInteraction(state) {
  const node = state.nodes.find((item) => item.id === selectedNode);
  if (!node) return;
  if (node.id === "input" && node.status === "waiting_user") {
    interactionTitle.textContent = "配置测试主题";
    interactionDescription.textContent = "提交主题后，Agno 工作流会依次生成文字、JSON、HTML 和 Excel。";
    interactionBody.innerHTML = `<form class="interaction-form" data-action="keyword">
      <div class="field"><label for="keywordInput">测试主题</label><input id="keywordInput" name="keyword" value="AI 工作台多类型产物" required /></div>
      <button class="button primary" type="submit">提交并开始</button>
    </form>`;
    return;
  }
  if (node.id === "review" && node.status === "waiting_user") {
    interactionTitle.textContent = "确认产物预览";
    interactionDescription.textContent = "检查左侧文字、JSON 与 HTML 产物，确认后继续生成 Excel。";
    interactionBody.innerHTML = `<form class="interaction-form" data-action="review">
      <div class="field"><label for="reviewComment">审核意见（拒绝时必填）</label><input id="reviewComment" name="comment" placeholder="可填写修改建议" /></div>
      <div class="interaction-actions"><button class="button secondary" name="decision" value="reject" type="submit">拒绝</button><button class="button primary" name="decision" value="approve" type="submit">确认并继续</button></div>
    </form>`;
    return;
  }
  interactionTitle.textContent = node.name;
  interactionDescription.textContent = node.status === "running" ? "Agno 节点正在运行，页面会自动刷新状态和日志。" : node.status === "completed" ? "该节点已经完成，可查看日志和输出。" : "等待前序节点完成。";
  interactionBody.innerHTML = `<div class="interaction-note">当前状态：${escapeHtml(node.status)}</div>`;
}

function sizeText(bytes) {
  if (!bytes) return "—";
  return bytes > 1024 ? `${(bytes / 1024).toFixed(bytes > 102400 ? 0 : 1)} KB` : `${bytes} B`;
}

function renderJsonTree(value, label = "root") {
  if (value === null || typeof value !== "object") {
    return `<div><span class="json-key">${escapeHtml(label)}</span>: <span class="json-value">${escapeHtml(JSON.stringify(value))}</span></div>`;
  }
  const entries = Array.isArray(value) ? value.map((item, index) => [index, item]) : Object.entries(value);
  return `<details open><summary><span class="json-key">${escapeHtml(label)}</span> <span class="json-value">${Array.isArray(value) ? `[${entries.length}]` : `{${entries.length}}`}</span></summary>${entries.map(([key, item]) => renderJsonTree(item, key)).join("")}</details>`;
}

function renderJsonTable(value) {
  const rows = Array.isArray(value) ? value : Object.entries(value || {}).map(([key, item]) => ({ key, value: item }));
  if (!rows.length) return `<div class="empty-result">没有可展示的数据</div>`;
  const normalized = rows.map((row) => row && typeof row === "object" && !Array.isArray(row) ? row : { value: row });
  const columns = [...new Set(normalized.flatMap((row) => Object.keys(row)))];
  return `<table class="json-table"><thead><tr>${columns.map((column) => `<th>${escapeHtml(column)}</th>`).join("")}</tr></thead><tbody>${normalized.map((row) => `<tr>${columns.map((column) => `<td>${escapeHtml(typeof row[column] === "object" ? JSON.stringify(row[column]) : row[column])}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
}

function renderJsonOutput(output) {
  const viewer = $("#jsonViewer");
  viewer.classList.toggle("raw", jsonMode === "raw");
  if (jsonMode === "raw") viewer.innerHTML = `<pre>${escapeHtml(JSON.stringify(output.content, null, 2))}</pre>`;
  else if (jsonMode === "table") viewer.innerHTML = renderJsonTable(output.content);
  else viewer.innerHTML = `<div class="json-tree">${renderJsonTree(output.content)}</div>`;
}

function renderExcelOutput(output) {
  $("#spreadBody").innerHTML = (output.preview_rows || []).map((row, index) => `<tr>
    <th class="row-number">${index + 1}</th><td${index === 0 ? ' class="selected-cell"' : ""}>${escapeHtml(row.title)}</td>
    <td class="link-cell">${escapeHtml(row.url)}</td><td>${escapeHtml(row.source)}</td><td>${escapeHtml(row.content)}</td>
  </tr>`).join("");
  $(".sheet-tabs .active").textContent = output.sheet || "Sheet1";
  $(".spread-toolbar span:last-child").textContent = output.preview_rows?.[0]?.title || "";
}

function artifactCacheKey(runId, artifactId) {
  return `${runId}:${artifactId}`;
}

function loadArtifact(output, state) {
  const cacheKey = artifactCacheKey(state.run_id, output.id);
  if (artifactCache.has(cacheKey) || artifactRequests.has(cacheKey)) return;
  const request = fetch(output.content_url)
    .then(async (response) => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return output.type === "text" ? response.text() : response.json();
    })
    .then((content) => artifactCache.set(cacheKey, content))
    .catch((error) => artifactCache.set(cacheKey, { __loadError: error.message }))
    .finally(() => {
      artifactRequests.delete(cacheKey);
      if (runState?.run_id === state.run_id && activeOutputId === output.id) renderResult(runState);
    });
  artifactRequests.set(cacheKey, request);
}

function renderArtifactMessage(output, message) {
  $("#viewerModes").innerHTML = `<button class="active" type="button">${escapeHtml(message)}</button>`;
  if (output.type === "excel") {
    $("#spreadBody").innerHTML = `<tr><td colspan="5">${escapeHtml(message)}</td></tr>`;
  } else if (output.type === "json") {
    $("#jsonViewer").classList.remove("raw");
    $("#jsonViewer").innerHTML = `<div class="empty-result">${escapeHtml(message)}</div>`;
  } else {
    $("#textViewer").textContent = message;
  }
  $("#resultCount").textContent = message;
}

function renderResult(state) {
  const outputs = state.node_outputs?.[selectedNode] || [];
  const selectedNodeData = state.nodes.find((node) => node.id === selectedNode);
  $(".result-source").textContent = selectedNodeData?.name || "节点输出";
  $("#outputCount").textContent = `${outputs.length} 个输出`;
  $("#artifactTabs").innerHTML = outputs.map((output) => `<button class="artifact-tab${output.id === activeOutputId ? " active" : ""}" data-output-id="${escapeHtml(output.id)}" type="button" role="tab"><span class="type-badge">${escapeHtml(output.type)}</span>${escapeHtml(output.title)}</button>`).join("");

  if (!outputs.length) {
    activeOutputId = null;
    $("#artifactTabs").innerHTML = `<span class="empty-artifacts">该节点暂时没有输出</span>`;
    $(".result-summary b").textContent = "结果尚未生成";
    $(".result-summary p").textContent = "节点完成后将在这里显示文字、JSON、HTML 或 Excel 制品";
    $("#viewerModes").innerHTML = "";
    $("#artifactMeta").textContent = "等待节点输出";
    $("#tableView").hidden = true;
    $("#jsonViewer").hidden = true;
    $("#textViewer").hidden = true;
    $("#htmlViewer").hidden = true;
    $("#resultCount").textContent = "0 个输出";
    return;
  }

  if (!outputs.some((output) => output.id === activeOutputId)) activeOutputId = outputs[0].id;
  const output = outputs.find((item) => item.id === activeOutputId);
  $("#artifactTabs").querySelectorAll(".artifact-tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.outputId === activeOutputId));
  $(".summary-icon").textContent = { text: "T", json: "{}", html: "◇", excel: "▦" }[output.type] || "□";
  $(".result-summary b").textContent = output.name;
  $(".result-summary p").textContent = output.title;
  $("#artifactMeta").textContent = `${output.type.toUpperCase()} · ${sizeText(output.size)}`;
  $("#downloadOutput").textContent = output.type === "excel" ? "下载 Excel" : output.type === "html" ? "下载 HTML" : output.type === "text" ? "下载文字" : "下载 JSON";
  $("#tableView").hidden = output.type !== "excel";
  $("#jsonViewer").hidden = output.type !== "json";
  $("#textViewer").hidden = output.type !== "text";
  $("#htmlViewer").hidden = output.type !== "html";

  if (output.type === "html") {
    $("#viewerModes").innerHTML = `<button class="active" type="button">安全预览</button>`;
    if ($("#htmlViewer").getAttribute("src") !== output.content_url) $("#htmlViewer").src = output.content_url;
    $("#resultCount").textContent = "沙箱 HTML";
    return;
  }

  const cacheKey = artifactCacheKey(state.run_id, output.id);
  if (!artifactCache.has(cacheKey)) {
    renderArtifactMessage(output, "正在加载产物内容");
    loadArtifact(output, state);
    return;
  }
  const content = artifactCache.get(cacheKey);
  if (content?.__loadError) {
    renderArtifactMessage(output, `加载失败：${content.__loadError}`);
    return;
  }

  if (output.type === "excel") {
    const hydratedOutput = { ...output, ...content };
    $("#viewerModes").innerHTML = `<button class="active" type="button">工作簿</button>`;
    renderExcelOutput(hydratedOutput);
    $("#resultCount").textContent = `预览 ${hydratedOutput.preview_rows?.length || 0} / ${hydratedOutput.total_rows || 0} 行`;
  } else if (output.type === "json") {
    $("#viewerModes").innerHTML = ["tree", "table", "raw"].map((mode) => `<button class="${jsonMode === mode ? "active" : ""}" data-json-mode="${mode}" type="button">${{ tree: "树形", table: "表格", raw: "原始" }[mode]}</button>`).join("");
    renderJsonOutput({ ...output, content });
    $("#resultCount").textContent = "JSON 数据";
  } else {
    $("#viewerModes").innerHTML = `<button class="active" type="button">文字</button>`;
    $("#textViewer").textContent = content || "";
    $("#resultCount").textContent = `${(content || "").length} 个字符`;
  }
}

function render(state, followCurrent = false) {
  runState = state;
  const previousNode = selectedNode;
  if ((followCurrent || !manuallySelected) && state.current_node_id) selectedNode = state.current_node_id;
  if (previousNode !== selectedNode) activeOutputId = null;
  renderHeader(state);
  renderFlow(state);
  renderLogs(state);
  renderInteraction(state);
  renderResult(state);
}

function applyStreamSnapshot(next) {
  if (runState?.run_id === next.run_id && next.revision <= runState.revision) return;
  const changed = next.phase !== runState?.phase;
  if (changed) manuallySelected = false;
  render(next, changed);
  if (changed && recentRunsRefreshStatuses.has(next.status)) loadRecentRuns();
}

function applyStreamPatch(patch) {
  if (!runState || patch.revision <= runState.revision) return;
  const next = { ...runState, revision: patch.revision };
  ["status", "phase", "current_node_id", "input", "decision", "result"].forEach((field) => {
    if (Object.hasOwn(patch, field)) next[field] = patch[field];
  });
  if (patch.node_statuses) {
    next.nodes = runState.nodes.map((node) => (
      Object.hasOwn(patch.node_statuses, node.id)
        ? { ...node, status: patch.node_statuses[node.id] }
        : node
    ));
  }
  if (patch.logs_append) next.logs = [...runState.logs, ...patch.logs_append];
  if (patch.node_outputs) next.node_outputs = { ...runState.node_outputs, ...patch.node_outputs };
  applyStreamSnapshot(next);
}

async function connectStream(runId, afterRevision) {
  streamController?.abort();
  clearTimeout(reconnectTimer);
  const controller = new AbortController();
  streamController = controller;
  try {
    const response = await fetch(`${API_ROOT}/runs/${runId}/run-events`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify({ after_revision: afterRevision }),
      signal: controller.signal,
    });
    if (!response.ok || !response.body) throw new Error(`HTTP ${response.status}`);
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer = (buffer + decoder.decode(value, { stream: true })).replaceAll("\r\n", "\n");
      let boundaryIndex = buffer.indexOf("\n\n");
      while (boundaryIndex >= 0) {
        const frame = buffer.slice(0, boundaryIndex);
        buffer = buffer.slice(boundaryIndex + 2);
        const lines = frame.split("\n");
        let eventName = "message";
        const dataLines = [];
        for (const line of lines) {
          if (line.startsWith(":")) continue;
          if (line.startsWith("event:")) eventName = line.slice(6).trim();
          if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
        }
        if (dataLines.length) {
          const payload = JSON.parse(dataLines.join("\n"));
          if (eventName === "run.snapshot") applyStreamSnapshot(payload);
          if (eventName === "run.patch") applyStreamPatch(payload);
        }
        boundaryIndex = buffer.indexOf("\n\n");
      }
    }
  } catch (error) {
    if (error.name !== "AbortError" && runState && !["completed", "cancelled", "failed"].includes(runState.status)) {
      showToast("运行流暂时断开，正在自动重连");
    }
  } finally {
    if (streamController === controller) {
      streamController = null;
      if (runState && runState.run_id === runId && runState.status === "running") {
        reconnectTimer = setTimeout(() => connectStream(runId, runState.revision), 1500);
      }
    }
  }
}

async function createRun(topic) {
  const keyword = String(topic || "").trim();
  if (!keyword) {
    showToast("请先填写测试主题");
    $("#keywordInput")?.focus();
    return;
  }
  streamController?.abort();
  streamController = null;
  clearTimeout(reconnectTimer);
  try {
    manuallySelected = false;
    lastRunInput = keyword;
    artifactCache.clear();
    artifactRequests.clear();
    const state = await api("/runs", {
      method: "POST",
      body: JSON.stringify({
        target_type: "workflow",
        target_id: "artifact-showcase",
        inputs: { keyword },
      }),
    });
    render(state, true);
    connectStream(state.run_id, state.revision);
    loadRecentRuns();
  } catch {
    showToast("工作台 API 未连接，请通过 backend/main.py 启动服务");
    interactionTitle.textContent = "工作台 API 未连接";
    interactionDescription.textContent = "当前 file:// 页面不能调用接口，请使用本地服务访问。";
  }
}

async function loadHistoricalRun(runId) {
  streamController?.abort();
  streamController = null;
  clearTimeout(reconnectTimer);
  artifactCache.clear();
  artifactRequests.clear();
  try {
    const state = await api(`/runs/${runId}`);
    const outputNode = [...state.nodes].reverse().find((node) => state.node_outputs?.[node.id]?.length);
    selectedNode = state.current_node_id || outputNode?.id || state.nodes[0].id;
    activeOutputId = null;
    manuallySelected = true;
    lastRunInput = state.input?.keyword || lastRunInput;
    render(state);
    setWorkspaceTab("result");
    loadRecentRuns();
    if (state.status === "running") connectStream(state.run_id, state.revision);
  } catch (error) {
    showToast(`历史 Run 加载失败：${error.message}`);
  }
}

flowNodes.forEach((element) => element.addEventListener("click", () => {
  selectedNode = element.dataset.node;
  activeOutputId = null;
  manuallySelected = true;
  if (runState) render(runState);
}));

interactionBody.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const data = new FormData(form);
  if (form.dataset.action === "create-run") {
    await createRun(data.get("keyword"));
    return;
  }
  if (!runState) return;
  try {
    if (form.dataset.action === "keyword") {
      const next = await api(`/runs/${runState.run_id}/resume`, { method: "POST", body: JSON.stringify({ inputs: { keyword: data.get("keyword").trim() } }) });
      manuallySelected = false;
      render(next, true);
      loadRecentRuns();
      if (next.status === "running") connectStream(next.run_id, next.revision);
      return;
    }
    const comment = data.get("comment").trim();
    const decision = event.submitter.value;
    if (decision === "reject" && !comment) {
      showToast("拒绝时请填写审核意见");
      form.querySelector("input").focus();
      return;
    }
    const next = await api(`/runs/${runState.run_id}/resume`, { method: "POST", body: JSON.stringify({ decision, comment }) });
    manuallySelected = false;
    render(next, true);
    loadRecentRuns();
    if (next.status === "running") connectStream(next.run_id, next.revision);
  } catch (error) {
    showToast(`提交失败：${error.message}`);
  }
});

document.querySelectorAll("[data-workspace-tab]").forEach((tab) => tab.addEventListener("click", () => setWorkspaceTab(tab.dataset.workspaceTab)));
$("#recentRuns").addEventListener("click", (event) => {
  const button = event.target.closest("[data-history-run-id]");
  if (button) loadHistoricalRun(button.dataset.historyRunId);
});
$("#artifactTabs").addEventListener("click", (event) => {
  const tab = event.target.closest("[data-output-id]");
  if (!tab || !runState) return;
  activeOutputId = tab.dataset.outputId;
  jsonMode = "tree";
  renderResult(runState);
});
$("#viewerModes").addEventListener("click", (event) => {
  const button = event.target.closest("[data-json-mode]");
  if (!button || !runState) return;
  jsonMode = button.dataset.jsonMode;
  renderResult(runState);
});
$("#scrollBottom").addEventListener("click", () => logStream.scrollTo({ top: logStream.scrollHeight, behavior: "smooth" }));
$("#clearLogs").addEventListener("click", () => { logStream.innerHTML = ""; showToast("当前日志视图已清空"); });
$("#logFilter").addEventListener("click", () => showToast("运行日志支持按节点查看"));
$("#copySummary").addEventListener("click", async () => {
  const outputs = runState?.node_outputs?.[selectedNode] || [];
  const output = outputs.find((item) => item.id === activeOutputId);
  const text = output ? `${output.name} · ${output.title}` : "结果尚未生成";
  try { await navigator.clipboard.writeText(text); showToast("摘要已复制"); } catch { showToast("浏览器未授权复制"); }
});
$("#fullscreenOutput").addEventListener("click", () => showToast("查看器已预留全屏模式接口"));
$("#downloadOutput").addEventListener("click", () => showToast("当前产物仅提供在线预览，尚未生成物理下载文件"));
$("#stopButton").addEventListener("click", async () => {
  if (!runState || ["completed", "cancelled", "failed"].includes(runState.status)) return;
  try {
    render(await api(`/runs/${runState.run_id}/cancel`, { method: "POST", body: "{}" }), true);
    loadRecentRuns();
  } catch (error) { showToast(error.message); }
});
$("#rerunButton").addEventListener("click", () => createRun($("#keywordInput")?.value || lastRunInput));

setInterval(() => {
  if (runState) $("#elapsedTime").textContent = durationText(elapsedForState(runState));
}, 1000);

renderIdleState();
loadRecentRuns();
