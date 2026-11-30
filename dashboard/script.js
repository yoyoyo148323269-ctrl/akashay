/* Dashboard controller with safe DOM rendering, Chart.js + offline canvas fallback */

(() => {
  "use strict";

  const POLL_INTERVAL_MS = 2000;
  let refreshTimerId = null;
  let currentRange = "1h";
  let isRefreshing = false;
  let lastReadingTs = null;
  let lastRangeFetched = null;
  let pollTickCount = 0;
  const charts = {};

  const CHART_CONFIGS = [
    {
      key: "methane",
      canvasId: "chart-methane",
      label: "Methane CH4 (raw ADC)",
      color: "#38bdf8",
      fill: "rgba(56, 189, 248, 0.14)",
      thresholdKey: "methane",
    },
    {
      key: "hydrogen",
      canvasId: "chart-hydrogen",
      label: "Hydrogen H2 (raw ADC)",
      color: "#22c55e",
      fill: "rgba(34, 197, 94, 0.14)",
      thresholdKey: "hydrogen",
    },
    {
      key: "temperature",
      canvasId: "chart-temperature",
      label: "Temperature (°C)",
      color: "#f59e0b",
      fill: "rgba(245, 158, 11, 0.14)",
      thresholdKey: "temperature",
    },
    {
      key: "humidity",
      canvasId: "chart-humidity",
      label: "Humidity (%)",
      color: "#a78bfa",
      fill: "rgba(167, 139, 250, 0.14)",
      thresholdKey: null,
    },
  ];

  function $(id) {
    return document.getElementById(id);
  }

  function formatUtcShort(isoTs) {
    if (!isoTs) return "--";
    return isoTs.replace("T", " ").replace(/\.\d+Z$/, "Z");
  }

  function formatTimeLabel(isoTs) {
    if (!isoTs) return "";
    const d = new Date(isoTs);
    if (Number.isNaN(d.getTime())) return isoTs;
    return d.toISOString().slice(11, 19);
  }

  function setBadge(el, text, variant) {
    if (!el) return;
    el.textContent = text;
    el.className = `badge badge-${variant}`;
  }

  function statusVariant(statusText) {
    switch (statusText) {
      case "ONLINE":
      case "NORMAL":
        return "ok";
      case "WARNING":
      case "OFFLINE":
        return "warn";
      case "CRITICAL":
        return "crit";
      case "RECOVERY":
        return "recovery";
      default:
        return "neutral";
    }
  }

  function updateSensorCard(metric, value, maxScale, warnLimit, critLimit, digits) {
    const valEl = $(`val-${metric}`);
    const barEl = $(`bar-${metric}`);
    const tagEl = $(`${metric}-state`);
    const cardEl = $(`card-${metric}`);

    if (!valEl || !barEl || !tagEl || !cardEl) return;

    cardEl.classList.remove("state-warning", "state-critical");

    if (value === null || value === undefined || Number.isNaN(Number(value))) {
      valEl.textContent = "NAN / --";
      barEl.style.width = "0%";
      tagEl.textContent = "NO DATA";
      tagEl.style.color = "#94a3b8";
      return;
    }

    const num = Number(value);
    valEl.textContent = digits > 0 ? num.toFixed(digits) : String(num);
    const pct = Math.max(0, Math.min(100, (num / maxScale) * 100));
    barEl.style.width = `${pct.toFixed(1)}%`;

    if (critLimit !== null && num >= critLimit) {
      tagEl.textContent = "CRITICAL";
      tagEl.style.color = "#f87171";
      cardEl.classList.add("state-critical");
    } else if (warnLimit !== null && num > warnLimit) {
      tagEl.textContent = "WARNING";
      tagEl.style.color = "#fbbf24";
      cardEl.classList.add("state-warning");
    } else {
      tagEl.textContent = "OK";
      tagEl.style.color = "#4ade80";
    }
  }

  function renderLatest(data) {
    const devices = data.devices || [];
    const primaryDevice = devices[0] || null;
    const espBadge = $("esp32-status-badge");
    const sysBadge = $("system-status-badge");
    const tsEl = $("last-received-ts");

    if (primaryDevice) {
      setBadge(
        espBadge,
        `${primaryDevice.connection_status} (${primaryDevice.device_id})`,
        statusVariant(primaryDevice.connection_status)
      );
      tsEl.textContent = formatUtcShort(primaryDevice.last_seen);
    } else {
      setBadge(espBadge, "WAITING", "neutral");
      tsEl.textContent = "--";
    }

    setBadge(sysBadge, data.system_status || "NO_DATA", statusVariant(data.system_status));

    const r = data.reading;
    const t = data.thresholds || {};
    const mWarn = t.methane ? t.methane.warning : 2200;
    const mCrit = t.methane ? t.methane.critical : 2800;
    const hWarn = t.hydrogen ? t.hydrogen.warning : 2200;
    const hCrit = t.hydrogen ? t.hydrogen.critical : 2800;
    const tWarn = t.temperature ? t.temperature.warning : 50.0;
    const tCrit = t.temperature ? t.temperature.critical : 60.0;

    $("meta-methane-thresh").textContent = `Warn > ${mWarn}`;
    $("meta-hydrogen-thresh").textContent = `Warn > ${hWarn}`;
    $("meta-temp-thresh").textContent = `Warn > ${tWarn.toFixed(1)} °C`;

    if (!r) {
      updateSensorCard("methane", null, 4095, mWarn, mCrit, 0);
      updateSensorCard("hydrogen", null, 4095, hWarn, hCrit, 0);
      updateSensorCard("temperature", null, 100, tWarn, tCrit, 1);
      updateSensorCard("humidity", null, 100, null, null, 1);
      return;
    }

    updateSensorCard("methane", r.methane, 4095, mWarn, mCrit, 0);
    updateSensorCard("hydrogen", r.hydrogen, 4095, hWarn, hCrit, 0);
    updateSensorCard("temperature", r.temperature, 100, tWarn, tCrit, 1);
    updateSensorCard("humidity", r.humidity, 100, null, null, 1);
  }

  function drawFallbackCanvasChart(canvas, labels, values, color, label) {
    const parent = canvas.parentElement;
    const width = parent ? parent.clientWidth : 400;
    const height = parent ? parent.clientHeight : 220;
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    ctx.clearRect(0, 0, width, height);
    const validPts = values
      .map((v, idx) => (v === null || v === undefined ? null : { idx, val: Number(v) }))
      .filter(Boolean);

    ctx.fillStyle = "#94a3b8";
    ctx.font = "12px sans-serif";

    if (validPts.length === 0) {
      ctx.fillText(`No data for ${label}`, 16, height / 2);
      return;
    }

    const padL = 48;
    const padR = 14;
    const padT = 16;
    const padB = 28;
    const plotW = Math.max(10, width - padL - padR);
    const plotH = Math.max(10, height - padT - padB);

    const nums = validPts.map((p) => p.val);
    let minV = Math.min(...nums);
    let maxV = Math.max(...nums);
    if (minV === maxV) {
      minV -= 1;
      maxV += 1;
    }

    ctx.strokeStyle = "rgba(148, 163, 184, 0.2)";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i++) {
      const y = padT + (plotH * i) / 4;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(padL + plotW, y);
      ctx.stroke();
      const tickVal = maxV - ((maxV - minV) * i) / 4;
      ctx.fillText(tickVal.toFixed(1), 4, y + 4);
    }

    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.beginPath();
    validPts.forEach((pt, i) => {
      const x =
        values.length <= 1
          ? padL + plotW / 2
          : padL + (pt.idx / (values.length - 1)) * plotW;
      const y = padT + plotH - ((pt.val - minV) / (maxV - minV)) * plotH;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();

    if (labels.length > 0) {
      ctx.fillText(labels[0], padL, height - 8);
      if (labels.length > 1) {
        const lastLabel = labels[labels.length - 1];
        ctx.fillText(lastLabel, Math.max(padL, width - padR - 58), height - 8);
      }
    }
  }

  function renderCharts(historyData) {
    const readings = historyData.readings || [];
    const labels = readings.map((r) => formatTimeLabel(r.timestamp));
    const hasChartJs = typeof window.Chart === "function";

    const engineNote = $("chart-engine-note");
    if (engineNote) {
      engineNote.textContent = hasChartJs
        ? `Chart.js live view (${readings.length} points in selected window)`
        : `Offline canvas chart mode (${readings.length} points in selected window)`;
    }

    CHART_CONFIGS.forEach((cfg) => {
      const canvas = $(cfg.canvasId);
      if (!canvas) return;
      const values = readings.map((r) => r[cfg.key]);

      if (!hasChartJs) {
        drawFallbackCanvasChart(canvas, labels, values, cfg.color, cfg.label);
        return;
      }

      if (!charts[cfg.key]) {
        charts[cfg.key] = new window.Chart(canvas.getContext("2d"), {
          type: "line",
          data: {
            labels,
            datasets: [
              {
                label: cfg.label,
                data: values,
                borderColor: cfg.color,
                backgroundColor: cfg.fill,
                borderWidth: 2,
                pointRadius: readings.length > 80 ? 0 : 2,
                tension: 0.25,
                fill: true,
                spanGaps: false,
              },
            ],
          },
          options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            interaction: { mode: "index", intersect: false },
            plugins: {
              legend: {
                labels: { color: "#cbd5e1", boxWidth: 12 },
              },
            },
            scales: {
              x: {
                ticks: { color: "#94a3b8", maxTicksLimit: 7 },
                grid: { color: "rgba(37, 54, 89, 0.45)" },
              },
              y: {
                ticks: { color: "#94a3b8" },
                grid: { color: "rgba(37, 54, 89, 0.45)" },
              },
            },
          },
        });
      } else {
        const chart = charts[cfg.key];
        chart.data.labels = labels;
        chart.data.datasets[0].data = values;
        chart.data.datasets[0].pointRadius = readings.length > 80 ? 0 : 2;
        chart.update("none");
      }
    });
  }

  function renderAlerts(alertData) {
    const activeStates = alertData.active_alerts || [];
    const alerts = alertData.alerts || [];
    const countBadge = $("active-alerts-count");
    const activeBox = $("active-alerts-list");
    const tbody = $("alerts-table-body");

    if (countBadge) {
      const variant = activeStates.some((a) => a.last_severity === "CRITICAL")
        ? "crit"
        : activeStates.length > 0
        ? "warn"
        : "ok";
      setBadge(countBadge, `${activeStates.length} Active`, variant);
    }

    if (activeBox) {
      activeBox.textContent = "";
      if (activeStates.length === 0) {
        const p = document.createElement("p");
        p.className = "muted-text";
        p.textContent = "No active threshold breaches.";
        activeBox.appendChild(p);
      } else {
        activeStates.forEach((st) => {
          const row = document.createElement("div");
          row.className = `active-alert-banner ${st.last_severity === "WARNING" ? "warn" : ""}`;
          const left = document.createElement("span");
          left.textContent = `${st.sensor_name.toUpperCase()} on ${st.device_id}: ${st.last_reading}`;
          const right = document.createElement("span");
          right.className = `badge badge-${statusVariant(st.last_severity)}`;
          right.textContent = st.last_severity;
          row.appendChild(left);
          row.appendChild(right);
          activeBox.appendChild(row);
        });
      }
    }

    if (tbody) {
      tbody.textContent = "";
      if (alerts.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 6;
        td.className = "muted-text";
        td.textContent = "No alert events recorded yet.";
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }

      alerts.forEach((a) => {
        const tr = document.createElement("tr");

        const tdTime = document.createElement("td");
        tdTime.className = "mono-value";
        tdTime.textContent = formatUtcShort(a.timestamp);

        const tdSensor = document.createElement("td");
        tdSensor.textContent = a.sensor_name;

        const tdReading = document.createElement("td");
        const rStr = a.reading !== null && a.reading !== undefined ? String(a.reading) : "--";
        const tStr = a.threshold !== null && a.threshold !== undefined ? String(a.threshold) : "--";
        tdReading.textContent = `${rStr} / ${tStr}`;

        const tdSev = document.createElement("td");
        const sevSpan = document.createElement("span");
        sevSpan.className = `badge badge-${statusVariant(a.severity)}`;
        sevSpan.textContent = a.severity;
        tdSev.appendChild(sevSpan);

        const tdMsg = document.createElement("td");
        tdMsg.textContent = a.message;

        const tdAck = document.createElement("td");
        if (a.acknowledged) {
          const ackLabel = document.createElement("span");
          ackLabel.className = "muted-text";
          ackLabel.textContent = "Ack'd";
          tdAck.appendChild(ackLabel);
        } else {
          const ackBtn = document.createElement("button");
          ackBtn.type = "button";
          ackBtn.className = "btn btn-secondary btn-xs";
          ackBtn.textContent = "Ack";
          ackBtn.addEventListener("click", () => acknowledgeAlert(a.id));
          tdAck.appendChild(ackBtn);
        }

        tr.append(tdTime, tdSensor, tdReading, tdSev, tdMsg, tdAck);
        tbody.appendChild(tr);
      });
    }
  }

  function formatStatsTriple(metricObj, digits = 0) {
    if (!metricObj || metricObj.min === null || metricObj.max === null || metricObj.avg === null) {
      return "--";
    }
    const fmt = (v) => (digits > 0 ? Number(v).toFixed(digits) : String(v));
    return `${fmt(metricObj.min)} / ${fmt(metricObj.avg)} / ${fmt(metricObj.max)}`;
  }

  function renderReport(reportData) {
    const today = reportData.today_utc || {};
    $("rep-today-count").textContent = String(today.count ?? 0);

    const alertSummary = today.alert_summary || {};
    const parts = Object.entries(alertSummary).map(([k, v]) => `${k}: ${v}`);
    $("rep-today-alerts").textContent =
      parts.length > 0 ? `Alerts: ${parts.join(", ")}` : "Alerts: None today";

    $("rep-ch4-stats").textContent = formatStatsTriple(today.methane, 1);
    $("rep-h2-stats").textContent = formatStatsTriple(today.hydrogen, 1);
    $("rep-temp-stats").textContent = formatStatsTriple(today.temperature, 1);

    const hum = today.humidity || {};
    $("rep-hum-stats").textContent =
      hum.avg !== null && hum.avg !== undefined
        ? `Humidity Min/Avg/Max: ${formatStatsTriple(hum, 1)}%`
        : "Humidity Avg: --";
  }

  function renderGeminiStatus(statusData) {
    const g = statusData.gemini || {};
    const badge = $("gemini-status-badge");
    if (!badge) return;
    if (g.sdk_installed && g.api_key_configured) {
      setBadge(badge, `Ready (${g.model})`, "ok");
    } else if (!g.sdk_installed) {
      setBadge(badge, "SDK Missing", "warn");
    } else {
      setBadge(badge, "API Key Needed", "warn");
    }
  }

  async function fetchJson(url, options = {}, timeoutMs = 45000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const res = await fetch(url, { ...options, signal: controller.signal });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || `Request failed (${res.status})`);
      }
      return data;
    } catch (err) {
      if (err && err.name === "AbortError") {
        throw new Error("Request timed out while waiting for server/Gemini response.");
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  async function refreshDashboard(forceFull = false) {
    if (isRefreshing) return;
    isRefreshing = true;
    try {
      const latestData = await fetchJson("/api/latest", {}, 8000);
      renderLatest(latestData);

      const currentTs = latestData.reading ? latestData.reading.timestamp : null;
      const rangeChanged = currentRange !== lastRangeFetched;
      const newReadingArrived = currentTs !== lastReadingTs;
      pollTickCount += 1;

      if (forceFull || rangeChanged || newReadingArrived || pollTickCount % 3 === 0) {
        const [historyData, alertData, statusData] = await Promise.all([
          fetchJson(
            `/api/history?range=${encodeURIComponent(currentRange)}&limit=500&include_summary=false`,
            {},
            12000
          ),
          fetchJson("/api/alerts?limit=50", {}, 8000),
          fetchJson("/api/status", {}, 8000),
        ]);
        renderCharts(historyData);
        renderAlerts(alertData);
        renderGeminiStatus(statusData);
        lastReadingTs = currentTs;
        lastRangeFetched = currentRange;
      }
    } catch (err) {
      console.error("Dashboard refresh error:", err);
    } finally {
      isRefreshing = false;
    }
  }

  async function refreshReport() {
    try {
      const [reportData, diagData] = await Promise.all([
        fetchJson("/api/reports/summary"),
        fetchJson("/api/diagnostics?hours=24"),
      ]);
      renderReport(reportData);
      renderDiagnostics(diagData);
    } catch (err) {
      console.error("Report refresh error:", err);
    }
  }

  function renderDiagnostics(diag) {
    const corrEl = $("diag-corr");
    const spikesEl = $("diag-spikes");
    const dhtEl = $("diag-dht");
    if (!diag) return;

    if (corrEl) {
      const r = diag.correlations ? diag.correlations.methane_vs_hydrogen_r : null;
      corrEl.textContent = r !== null && r !== undefined ? `r=${r}` : "--";
    }
    if (spikesEl) {
      const anom = diag.anomalies_and_rates || {};
      const h2Spikes = anom.hydrogen ? anom.hydrogen.spike_count : 0;
      const ch4Spikes = anom.methane ? anom.methane.spike_count : 0;
      spikesEl.textContent = `${h2Spikes} / ${ch4Spikes}`;
    }
    if (dhtEl) {
      const rate = diag.dht11_health ? diag.dht11_health.dropout_rate_pct : null;
      dhtEl.textContent = rate !== null && rate !== undefined ? `${rate}%` : "--";
    }
  }

  async function runResearchReport() {
    const loadingEl = $("chat-loading");
    const errorEl = $("chat-error");
    const sendBtn = $("chat-send-btn");
    const researchBtn = $("research-report-btn");

    errorEl.classList.add("hidden");
    errorEl.textContent = "";
    appendChatMessage("user", "Run 24h AI Monitoring & Research Report");

    loadingEl.classList.remove("hidden");
    sendBtn.disabled = true;
    if (researchBtn) researchBtn.disabled = true;

    try {
      const resp = await fetchJson("/api/ai/research-report?hours=24", {
        method: "POST",
      });
      appendChatMessage("assistant", resp.report || "No report returned.");
    } catch (err) {
      errorEl.textContent = err.message || "Failed to generate AI research report.";
      errorEl.classList.remove("hidden");
    } finally {
      loadingEl.classList.add("hidden");
      sendBtn.disabled = false;
      if (researchBtn) researchBtn.disabled = false;
    }
  }

  async function acknowledgeAlert(alertId) {
    try {
      await fetchJson(`/api/alerts/${encodeURIComponent(alertId)}/acknowledge`, {
        method: "POST",
      });
      await refreshDashboard(true);
    } catch (err) {
      console.error("Acknowledge alert error:", err);
    }
  }

  function appendInlineFormatted(parent, text) {
    // Tokenize inline `code`, **bold**, *italic* safely with textContent (no innerHTML)
    const tokenRe = /(`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*)/g;
    let lastIndex = 0;
    let match;
    while ((match = tokenRe.exec(text)) !== null) {
      if (match.index > lastIndex) {
        parent.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
      }
      const token = match[0];
      let el;
      if (token.startsWith("`") && token.endsWith("`")) {
        el = document.createElement("code");
        el.textContent = token.slice(1, -1);
      } else if (token.startsWith("**") && token.endsWith("**")) {
        el = document.createElement("strong");
        appendInlineFormatted(el, token.slice(2, -2));
      } else {
        el = document.createElement("em");
        appendInlineFormatted(el, token.slice(1, -1));
      }
      parent.appendChild(el);
      lastIndex = tokenRe.lastIndex;
    }
    if (lastIndex < text.length) {
      parent.appendChild(document.createTextNode(text.slice(lastIndex)));
    }
  }

  function renderFormattedMarkdown(container, rawText) {
    container.textContent = "";
    const lines = String(rawText || "").replace(/\r\n/g, "\n").split("\n");
    let currentList = null;
    let currentListTag = null;

    function closeList() {
      currentList = null;
      currentListTag = null;
    }

    lines.forEach((rawLine) => {
      const line = rawLine.trim();
      if (!line) {
        closeList();
        return;
      }

      if (/^---+$/.test(line) || /^\*\*\*+$/.test(line)) {
        closeList();
        container.appendChild(document.createElement("hr"));
        return;
      }

      const headingMatch = line.match(/^(#{1,4})\s+(.+)$/);
      if (headingMatch) {
        closeList();
        const level = Math.min(4, Math.max(2, headingMatch[1].length + 1));
        const h = document.createElement(`h${level}`);
        appendInlineFormatted(h, headingMatch[2]);
        container.appendChild(h);
        return;
      }

      const ulMatch = line.match(/^[-*]\s+(.+)$/);
      if (ulMatch) {
        if (currentListTag !== "ul") {
          currentList = document.createElement("ul");
          currentListTag = "ul";
          container.appendChild(currentList);
        }
        const li = document.createElement("li");
        appendInlineFormatted(li, ulMatch[1]);
        currentList.appendChild(li);
        return;
      }

      const olMatch = line.match(/^\d+\.\s+(.+)$/);
      if (olMatch) {
        if (currentListTag !== "ol") {
          currentList = document.createElement("ol");
          currentListTag = "ol";
          container.appendChild(currentList);
        }
        const li = document.createElement("li");
        appendInlineFormatted(li, olMatch[1]);
        currentList.appendChild(li);
        return;
      }

      closeList();
      const p = document.createElement("p");
      appendInlineFormatted(p, line);
      container.appendChild(p);
    });
  }

  function appendChatMessage(role, text) {
    const container = $("chat-messages");
    if (!container) return;

    const msgEl = document.createElement("div");
    msgEl.className = `chat-msg ${role === "user" ? "chat-user" : "chat-assistant"}`;

    const roleEl = document.createElement("div");
    roleEl.className = "chat-role";
    roleEl.textContent = role === "user" ? "Operator" : "Gemini Assistant";

    const bodyEl = document.createElement("div");
    bodyEl.className = "chat-body";
    if (role === "assistant") {
      renderFormattedMarkdown(bodyEl, text);
    } else {
      bodyEl.textContent = text;
    }

    msgEl.appendChild(roleEl);
    msgEl.appendChild(bodyEl);
    container.appendChild(msgEl);
    container.scrollTop = container.scrollHeight;
  }

  async function submitChatQuestion(question) {
    const trimmed = question.trim();
    if (!trimmed) return;

    const loadingEl = $("chat-loading");
    const errorEl = $("chat-error");
    const sendBtn = $("chat-send-btn");
    const inputEl = $("chat-input");

    errorEl.classList.add("hidden");
    errorEl.textContent = "";
    appendChatMessage("user", trimmed);
    inputEl.value = "";

    loadingEl.classList.remove("hidden");
    sendBtn.disabled = true;

    try {
      const resp = await fetchJson("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: trimmed }),
      });
      appendChatMessage("assistant", resp.answer || "No answer returned.");
    } catch (err) {
      errorEl.textContent = err.message || "Failed to contact Gemini assistant.";
      errorEl.classList.remove("hidden");
    } finally {
      loadingEl.classList.add("hidden");
      sendBtn.disabled = false;
      inputEl.focus();
    }
  }

  function setupAutoRefresh() {
    const toggle = $("auto-refresh-toggle");
    if (refreshTimerId) {
      clearInterval(refreshTimerId);
      refreshTimerId = null;
    }
    if (toggle && toggle.checked) {
      refreshTimerId = setInterval(() => {
        refreshDashboard();
      }, POLL_INTERVAL_MS);
    }
  }

  function bindEvents() {
    const rangeSelect = $("time-range-select");
    const exportLink = $("csv-export-link");
    const autoToggle = $("auto-refresh-toggle");
    const manualBtn = $("manual-refresh-btn");
    const reportBtn = $("refresh-report-btn");
    const chatForm = $("chat-form");
    const quickPrompts = $("quick-prompts");

    if (rangeSelect) {
      rangeSelect.addEventListener("change", () => {
        currentRange = rangeSelect.value;
        if (exportLink) {
          exportLink.href = `/api/export?range=${encodeURIComponent(currentRange)}`;
        }
        refreshDashboard(true);
      });
    }

    if (autoToggle) {
      autoToggle.addEventListener("change", setupAutoRefresh);
    }

    if (manualBtn) {
      manualBtn.addEventListener("click", () => {
        refreshDashboard(true);
        refreshReport();
      });
    }

    if (reportBtn) {
      reportBtn.addEventListener("click", refreshReport);
    }

    if (chatForm) {
      chatForm.addEventListener("submit", (e) => {
        e.preventDefault();
        const input = $("chat-input");
        if (input) {
          submitChatQuestion(input.value);
        }
      });
    }

    if (quickPrompts) {
      quickPrompts.addEventListener("click", (e) => {
        const researchBtn = e.target.closest("#research-report-btn");
        if (researchBtn) {
          runResearchReport();
          return;
        }
        const btn = e.target.closest("button[data-q]");
        if (!btn) return;
        const q = btn.getAttribute("data-q") || "";
        submitChatQuestion(q);
      });
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    bindEvents();
    refreshDashboard(true);
    refreshReport();
    setupAutoRefresh();
    setInterval(refreshReport, 15000);
  });
})();
