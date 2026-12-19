// 1. Konfigurasi dan status pembaruan
const REFRESH_INTERVAL_MS = 10_000;
const REQUEST_TIMEOUT_MS = 9_000;
const HISTORY_LIMIT = 10;

// Label demo tetap berlaku saat DEMO_MODE / server simulator aktif.
const demoMode = document.body?.dataset.demoMode === "true";
const simulationServer = document.body?.dataset.simulationServer === "true";

let currentSource =
  typeof window !== "undefined" &&
  new URLSearchParams(window.location?.search || "").get("source") === "simulation"
    ? "simulation"
    : "hardware";

function isSimView() {
  return demoMode || simulationServer || currentSource === "simulation";
}

const wibFormatter = new Intl.DateTimeFormat("id-ID", {
  timeZone: "Asia/Jakarta",
  day: "2-digit",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23"
});

let refreshing = false;
let hasRenderedData = false;
let lastHistoryJSON = null;

// 2. Format waktu, kuota, label mode, dan indikator status
function formatTime(value) {
  return value === null || value === undefined
    ? "Belum diketahui"
    : `${wibFormatter.format(new Date(value))} WIB`;
}

function formatQuota(quota) {
  if (quota === null || quota === undefined || !Number.isFinite(quota)) {
    return "Belum diketahui";
  }
  return Number.isInteger(quota)
    ? `${quota.toFixed(1)} GB`
    : `${parseFloat(quota.toFixed(3))} GB`;
}

function normalizeSignalDbm(raw) {
  if (!Number.isFinite(raw) || raw === 99) {
    return null;
  }
  if (raw >= 0 && raw <= 31) {
    return -113 + 2 * raw;
  }
  return raw;
}

function quotaAge(checkedAt, serverTime) {
  if (checkedAt === null || checkedAt === undefined) {
    return "Belum ada waktu cek sukses yang diketahui.";
  }

  const seconds = Math.floor((Date.parse(serverTime) - Date.parse(checkedAt)) / 1000);
  if (seconds < 0) {
    return "Waktu cek melampaui waktu server; umur belum dapat dihitung.";
  }

  let age;
  if (seconds < 60) {
    age = `${seconds} detik`;
  } else if (seconds < 3600) {
    age = `${Math.floor(seconds / 60)} menit`;
  } else if (seconds < 86400) {
    age = `${Math.floor(seconds / 3600)} jam`;
  } else {
    age = `${Math.floor(seconds / 86400)} hari`;
  }

  return `Umur sejak cek sukses: ${age} (saat pembaruan layar).`;
}

function activity(reading) {
  const heartbeat = reading.quota_check_status === "unknown";
  const failed = reading.quota_check_status === "failed";
  const label = heartbeat ? "Diterima" : failed ? "Gagal" : "Berhasil";
  return {
    name: heartbeat ? "Heartbeat" : isSimView() ? "Cek simulasi" : "Cek USSD",
    result: isSimView() ? `${label} (simulasi)` : label,
    badge: checkClass(failed ? "failed" : "success")
  };
}

function deviceLabel(status) {
  if (isSimView()) {
    return {
      Unknown: "Belum ada data simulasi",
      Online: "Online (simulasi)",
      Offline: "Offline (simulasi)"
    }[status] ?? "Belum ada data simulasi";
  }

  return {
    Unknown: "Belum pernah menerima data",
    Online: "Online",
    Offline: "Offline"
  }[status] ?? "Belum pernah menerima data";
}

function signalLevel(data) {
  const dbm = normalizeSignalDbm(data.signal);
  if (data.status !== "Online" || dbm === null) {
    return 0;
  }
  if (dbm >= -80) {
    return 4;
  }
  if (dbm >= -90) {
    return 3;
  }
  if (dbm >= -100) {
    return 2;
  }
  return 1;
}

function signalText(data) {
  const dbm = normalizeSignalDbm(data.signal);
  if (data.status !== "Online" || dbm === null) {
    return "Tidak tersedia";
  }
  if (data.signal >= 0 && data.signal <= 31) {
    return `${dbm} dBm (CSQ ${data.signal})`;
  }
  return `${dbm} dBm`;
}

function statusClass(status) {
  if (status === "Online") {
    return "badge text-bg-success";
  }
  if (status === "Offline") {
    return "badge text-bg-danger";
  }
  return "badge text-bg-secondary";
}

function checkClass(status) {
  const color = {
    success: "success",
    failed: "danger",
    unknown: "secondary"
  }[status] ?? "secondary";

  return `badge text-bg-${color}`;
}

function quotaStatus(quota) {
  if (quota === null || quota === undefined) {
    return { label: "Belum diketahui", color: "secondary" };
  }
  if (quota > 2) {
    return { label: "Aman", color: "success" };
  }
  if (quota >= 1) {
    return { label: "Menipis", color: "warning" };
  }
  return { label: "Kritis", color: "danger" };
}

const dateLabel = new Intl.DateTimeFormat("id-ID", {
  day: "numeric", month: "long", year: "numeric", timeZone: "UTC"
});
const wibCalendar = new Intl.DateTimeFormat("id-ID", {
  day: "numeric", month: "numeric", year: "numeric", timeZone: "Asia/Jakarta"
});

// Tanggal paket adalah hari kalender. Bandingkan dengan tanggal server di WIB.
function packageExpiry(value, serverTime) {
  const unavailable = { date: value || "Belum tersedia", label: "", color: "secondary" };
  if (!value) return unavailable;
  const iso = value.replace(/^(\d{2})\/(\d{2})\/(\d{4})$/, "$3-$2-$1");
  if (!/^\d{4}-\d{2}-\d{2}$/.test(iso)) return unavailable;
  const expiry = Date.parse(iso);
  if (!Number.isFinite(expiry) || new Date(expiry).toISOString().slice(0, 10) !== iso) {
    return { ...unavailable, date: "Tanggal tidak valid" };
  }
  const date = dateLabel.format(expiry);
  if (!Number.isFinite(Date.parse(serverTime))) return { ...unavailable, date };
  const parts = Object.fromEntries(wibCalendar.formatToParts(new Date(serverTime))
    .map(part => [part.type, part.value]));
  const days = (expiry - Date.UTC(parts.year, parts.month - 1, parts.day)) / 86400000;
  if (days < 0) return { date, label: "Tanggal sudah lewat", color: "danger" };
  if (days === 0) return { date, label: "Hari ini (WIB)", color: "warning" };
  if (days <= 3) return { date, label: `${days} hari lagi`, color: "warning" };
  return { date, label: `${days} hari lagi`, color: "success" };
}

// Riwayat terbaru dahulu. Heartbeat tidak membuktikan hasil percobaan USSD baru.
function quotaSummary(data, readings) {
  const checked = data.quota_checked_at;
  const matching = readings.filter(row => row.nodeId === data.nodeId &&
    (row.source ?? data.source) === data.source &&
    Date.parse(row.received_at) <= Date.parse(data.received_at));
  let attempt = data;
  if (data.quota_check_status === "unknown") {
    attempt = matching.find(row => {
      if (row.quota_check_status === "success") return checked && row.quota_checked_at === checked;
      return row.quota_check_status === "failed" &&
        (!checked || Date.parse(row.received_at) >= Date.parse(checked));
    });
  }
  const previous = checked && matching.find(row =>
    row.quota_checked_at === checked && Number.isFinite(row.quota));
  const status = attempt?.quota_check_status ?? "unknown";
  const label = attempt ? activity(attempt).result
    : checked ? "Cek sukses tercatat" : "Menunggu pemeriksaan";
  const message = isSimView() ? "Hasil simulasi tanpa pemeriksaan modem."
    : attempt ? formatTime(attempt.received_at)
    : checked ? "Heartbeat ini tidak memuat hasil USSD baru."
    : "Belum ada hasil USSD yang tersedia.";
  return {
    status, label, message,
    quota: data.quota ?? previous?.quota ?? null,
    expiry: data.expiredDate ?? previous?.expiredDate ?? null
  };
}

// 3. Validasi, normalisasi, dan pengambilan data API
function mapDeviceStatus(rawStatus, hasData) {
  if (!hasData || rawStatus === "no_data" || rawStatus === "Unknown") {
    return "Unknown";
  }
  if (rawStatus === "online" || rawStatus === "Online") {
    return "Online";
  }
  if (rawStatus === "offline" || rawStatus === "Offline") {
    return "Offline";
  }
  return "Unknown";
}

function computeObservationStatus(receivedAt, serverTime, timeoutSec = 180) {
  if (!receivedAt || !serverTime) {
    return "Offline";
  }
  const age = (Date.parse(serverTime) - Date.parse(receivedAt)) / 1000;
  return Number.isFinite(age) && age >= 0 && age <= timeoutSec ? "Online" : "Offline";
}

function normalizeLatestData(raw, statusResp = null) {
  if (!raw || typeof raw !== "object") {
    throw new Error("Format data node tidak valid.");
  }

  // Format lama /api/node/latest (simulator.py)
  if ("nodeId" in raw) {
    return {
      ...raw,
      temperature: raw.temperature ?? null,
      humidity: raw.humidity ?? null,
      source: demoMode ? "simulation" : "hardware"
    };
  }

  // Format Fase 2 /api/data/latest + /api/status
  const hasData = Boolean(raw.has_data);
  let status = mapDeviceStatus(raw.device_status, hasData);

  if (currentSource === "hardware" && statusResp?.device) {
    status = mapDeviceStatus(statusResp.device.status, statusResp.device.status !== "no_data");
  } else if (currentSource === "simulation") {
    const timeoutSec = statusResp?.heartbeat_timeout_seconds ?? 180;
    status = hasData
      ? computeObservationStatus(raw.received_at, raw.server_time, timeoutSec)
      : "Unknown";
  }

  return {
    nodeId: raw.device_id ?? "QuotaNode-01",
    hasData,
    status,
    provider: raw.operator ?? null,
    quota: raw.quota ?? null,
    signal: raw.signal ?? null,
    expiredDate: raw.expired_date ?? null,
    received_at: raw.received_at ?? null,
    heartbeat_at: raw.received_at ?? null,
    quota_checked_at: raw.quota_checked_at ?? null,
    quota_check_status: raw.quota_status ?? "unknown",
    temperature: raw.temperature ?? null,
    humidity: raw.humidity ?? null,
    source: raw.source ?? currentSource,
    server_time: raw.server_time
  };
}

function normalizeHistoryData(raw) {
  if (!raw || typeof raw !== "object" || !Array.isArray(raw.readings)) {
    throw new Error("Format riwayat tidak valid.");
  }

  // Format lama /api/node/history
  if ("nodeId" in raw) {
    return raw;
  }

  const serverTime = raw.server_time;
  return {
    nodeId: raw.device_id ?? "QuotaNode-01",
    server_time: serverTime,
    readings: raw.readings.map(r => ({
      nodeId: r.device_id ?? raw.device_id ?? "QuotaNode-01",
      hasData: true,
      // Umur laporan tidak menunjukkan kondisi koneksi saat laporan diterima.
      status_at_observation: "Unknown",
      provider: r.operator ?? null,
      quota: r.quota ?? null,
      signal: r.signal ?? null,
      expiredDate: r.expired_date ?? null,
      received_at: r.received_at ?? null,
      heartbeat_at: r.received_at ?? null,
      quota_checked_at: r.quota_checked_at ?? null,
      quota_check_status: r.quota_status ?? "unknown",
      temperature: r.temperature ?? null,
      humidity: r.humidity ?? null,
      source: r.source ?? currentSource
    }))
  };
}

function validateNodeData(data) {
  if (
    !data ||
    typeof data.nodeId !== "string" ||
    typeof data.hasData !== "boolean" ||
    !["provider", "expiredDate"].every(
      key => data[key] === null || typeof data[key] === "string"
    ) ||
    !["received_at", "heartbeat_at", "quota_checked_at", "server_time"].every(
      key => data[key] === null || (
        typeof data[key] === "string" && Number.isFinite(Date.parse(data[key]))
      )
    ) ||
    !["Online", "Offline", "Unknown"].includes(data.status) ||
    !["unknown", "success", "failed"].includes(data.quota_check_status) ||
    !(data.quota === null || (Number.isFinite(data.quota) && data.quota >= 0)) ||
    !(data.signal === null || Number.isFinite(data.signal))
  ) {
    throw new Error("Format data node tidak valid.");
  }
}

function validateHistoryData(history) {
  if (
    !history ||
    typeof history.nodeId !== "string" ||
    !Array.isArray(history.readings) ||
    history.readings.length > HISTORY_LIMIT ||
    typeof history.server_time !== "string" ||
    !Number.isFinite(Date.parse(history.server_time))
  ) {
    throw new Error("Format riwayat tidak valid.");
  }

  for (const reading of history.readings) {
    validateNodeData({
      ...reading,
      status: reading.status_at_observation,
      server_time: history.server_time
    });

    if (!reading.hasData || reading.received_at === null) {
      throw new Error("Observasi riwayat tidak valid.");
    }
  }
}

async function getNodeData(path, signal) {
  const response = await fetch(path, { cache: "no-store", signal });
  if (!response.ok) {
    throw new Error(`HTTP ${response.status}`);
  }
  return response.json();
}

// 4. Pembuat elemen DOM dan SVG
function textElement(tag, value, className = "") {
  const element = document.createElement(tag);
  element.textContent = value;
  element.className = className;
  return element;
}

function svgElement(tag, attributes, value) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, attribute] of Object.entries(attributes)) {
    element.setAttribute(name, attribute);
  }
  if (value !== undefined) {
    element.textContent = value;
  }
  return element;
}

// 5. Kartu ringkasan dashboard
function syncSourceChrome() {
  const sim = isSimView();
  const badge = document.getElementById("mode-badge");
  if (badge) {
    badge.textContent = demoMode ? "DEMO · DATA DUMMY" : sim ? "SIMULASI · DATA UJI" : "HARDWARE";
  }

  const notice = document.getElementById("simulation-notice");
  if (notice) {
    notice.hidden = !sim;
  }

  const rule = document.getElementById("connection-rule");
  if (rule) {
    rule.textContent = sim ? "Data uji terisolasi" : "Heartbeat ≤ 180 dtk";
  }

  const hwBtn = document.getElementById("source-hardware");
  const simBtn = document.getElementById("source-simulation");
  if (hwBtn && simBtn) {
    hwBtn.classList?.toggle?.("is-active", currentSource === "hardware");
    simBtn.classList?.toggle?.("is-active", currentSource === "simulation");
  }
}

function renderDashboard(data, summary = quotaSummary(data, [])) {
  syncSourceChrome();
  const level = signalLevel(data);
  const sim = isSimView();
  const expiry = packageExpiry(summary.expiry, data.server_time);
  const values = {
    "node-id": data.nodeId,
    "device-status": demoMode
      ? "Hardware belum terhubung"
      : data.hasData
      ? deviceLabel(data.status)
      : sim
      ? "Belum ada data simulasi"
      : "Belum pernah menerima data",
    provider: data.provider ?? "Belum diketahui",
    signal: signalText(data),
    "signal-label": level
      ? `${["", "Sangat lemah", "Lemah", "Sedang", "Kuat"][level]} · ${level}/4 bar`
      : "0/4 bar · Sinyal tidak tersedia",
    quota: formatQuota(summary.quota),
    "validity-heading": sim ? "Masa aktif simulasi" : "Masa aktif berdasarkan USSD",
    "expiry-note": sim ? "Tanggal contoh untuk pengujian."
      : "Tanggal dari cek sukses terakhir. Lihat aplikasi operator untuk jam berakhirnya paket.",
    expiry: expiry.date,
    "expiry-status": sim && expiry.label ? `${expiry.label} (contoh)` : expiry.label,
    "heartbeat-label": sim ? "Laporan simulasi terakhir" : "Heartbeat terakhir",
    "heartbeat-time": data.heartbeat_at ? formatTime(data.heartbeat_at) : "Belum ada laporan",
    "last-update": data.received_at === null ? "Belum ada data" : formatTime(data.received_at),
    "check-label": sim ? "Pemeriksaan simulasi" : "Pemeriksaan USSD",
    "check-status": summary.label,
    "quota-time": data.quota_checked_at ? formatTime(data.quota_checked_at) : "Belum ada cek sukses",
    "quota-check": summary.message,
    "quota-age": quotaAge(data.quota_checked_at, data.server_time)
  };

  for (const [id, value] of Object.entries(values)) {
    const el = document.getElementById(id);
    if (el) {
      el.textContent = value;
    }
  }

  // Suhu & kelembapan opsional (hanya ditampilkan jika tersedia)
  const tempRow = document.getElementById("temp-row");
  const tempEl = document.getElementById("temperature");
  if (tempRow && tempEl) {
    const hasTemp = Number.isFinite(data.temperature);
    tempRow.hidden = !hasTemp;
    tempEl.textContent = hasTemp ? `${data.temperature.toFixed(1)} °C` : "—";
  }

  const humRow = document.getElementById("hum-row");
  const humEl = document.getElementById("humidity");
  if (humRow && humEl) {
    const hasHum = Number.isFinite(data.humidity);
    humRow.hidden = !hasHum;
    humEl.textContent = hasHum ? `${data.humidity.toFixed(0)} %` : "—";
  }

  const quotaBadge = document.getElementById("quota-status");
  const quotaState = quotaStatus(summary.quota);
  quotaBadge.textContent = sim && summary.quota !== null
    ? `${quotaState.label} (contoh)`
    : quotaState.label;
  quotaBadge.className = `badge text-bg-${quotaState.color}`;

  document.getElementById("quota").className =
    `quota-value${summary.quota === null ? " is-unknown" : ""}`;
  const expiryBadge = document.getElementById("expiry-status");
  expiryBadge.hidden = !expiry.label;
  expiryBadge.className = `badge text-bg-${expiry.color}`;
  document.getElementById("check-status").className =
    checkClass(summary.status);
  document.getElementById("device-status").className =
    statusClass(demoMode ? "Unknown" : data.status);

  Array.from(document.getElementById("signal-bars").children).forEach((bar, index) => {
    bar.className = index < level ? "active" : "";
  });
}

// 6. Riwayat observasi: tabel desktop dan kartu mobile
function historySource(reading) {
  if (isSimView() || reading.source === "simulation") return "Simulasi";
  return reading.source === "hardware" ? "Hardware" : "Belum diketahui";
}

function renderHistory(history) {
  const historyJSON = JSON.stringify(history);
  if (historyJSON === lastHistoryJSON) {
    return;
  }

  document.getElementById("history-count").textContent = history.length;
  const body = document.getElementById("history-body");
  body.replaceChildren();

  if (!history.length) {
    const cell = document.createElement("td");
    cell.colSpan = 10;
    cell.className = "empty-cell";
    cell.textContent = isSimView()
      ? "Belum ada riwayat simulasi."
      : "Belum ada riwayat untuk node ini.";
    const row = document.createElement("tr");
    row.appendChild(cell);
    body.appendChild(row);
  }

  for (const reading of history) {
    const row = document.createElement("tr");
    const dbm = normalizeSignalDbm(reading.signal);
    const sigStr = dbm === null
      ? "Belum diketahui"
      : (reading.signal >= 0 && reading.signal <= 31 ? `${dbm} dBm (CSQ ${reading.signal})` : `${dbm} dBm`);

    const event = activity(reading);
    const values = [
      formatTime(reading.received_at),
      reading.nodeId,
      historySource(reading),
      reading.provider ?? "Belum diketahui",
      sigStr,
      formatQuota(reading.quota),
      event.name,
      event.result,
      reading.quota_checked_at ? formatTime(reading.quota_checked_at) : "—",
      packageExpiry(reading.expiredDate).date
    ];

    for (const [index, value] of values.entries()) {
      const cell = document.createElement("td");
      if (index === 7) {
        const badge = document.createElement("span");
        badge.className = event.badge;
        badge.textContent = value;
        cell.appendChild(badge);
      } else {
        cell.textContent = value;
      }
      row.appendChild(cell);
    }

    body.appendChild(row);
  }
  renderMobileHistory(history);
  renderTrends(history);
  lastHistoryJSON = historyJSON;
}

function renderMobileHistory(history) {
  const cards = document.getElementById("history-cards");
  const openReadings = new Set(Array.from(
    cards.querySelectorAll("details[open]"),
    detail => detail.dataset.reading
  ));
  cards.replaceChildren();

  if (!history.length) {
    cards.appendChild(textElement("li", "Belum ada riwayat untuk node ini.", "empty-cell"));
  }

  for (const reading of history) {
    const card = document.createElement("li");
    card.className = "history-card";

    const header = document.createElement("div");
    header.className = "history-card-head";
    header.appendChild(textElement("p", formatTime(reading.received_at), "history-card-time"));
    header.appendChild(textElement("p", formatQuota(reading.quota), "history-card-quota"));
    card.appendChild(header);

    const statuses = document.createElement("div");
    statuses.className = "history-card-statuses";

    const source = textElement("p", "Sumber");
    source.appendChild(textElement("span", historySource(reading), "badge text-bg-secondary"));

    const event = activity(reading);
    const check = textElement("p", event.name);
    check.appendChild(textElement("span", event.result, event.badge));

    statuses.appendChild(source);
    statuses.appendChild(check);
    card.appendChild(statuses);

    const detail = document.createElement("details");
    detail.dataset.reading = `${reading.nodeId}/${reading.received_at}`;
    detail.open = openReadings.has(detail.dataset.reading);
    detail.appendChild(textElement("summary", "Detail observasi"));

    const dbm = normalizeSignalDbm(reading.signal);
    const sigStr = dbm === null ? "Belum diketahui" : `${dbm} dBm`;
    const detailRows = [
      ["Node", reading.nodeId],
      ["Operator", reading.provider ?? "Belum diketahui"],
      ["Sinyal", sigStr],
      ["Cek sukses (WIB)", reading.quota_checked_at ? formatTime(reading.quota_checked_at) : "—"],
      ["Masa aktif", packageExpiry(reading.expiredDate).date]
    ];
    if (Number.isFinite(reading.temperature)) {
      detailRows.push(["Suhu", `${reading.temperature.toFixed(1)} °C`]);
    }
    if (Number.isFinite(reading.humidity)) {
      detailRows.push(["Kelembapan", `${reading.humidity.toFixed(0)} %`]);
    }

    const fields = document.createElement("dl");
    for (const [label, value] of detailRows) {
      fields.appendChild(textElement("dt", label));
      fields.appendChild(textElement("dd", value));
    }

    detail.appendChild(fields);
    card.appendChild(detail);
    cards.appendChild(card);
  }
}

// 7. Pengolahan seri dan grafik telemetri
function trendSeries(history, key) {
  const seen = new Set();
  const readings = history.filter(reading => {
    const val = key === "signal" ? normalizeSignalDbm(reading.signal) : reading[key];
    return Number.isFinite(val) && (key !== "quota" || reading.quota_checked_at !== null);
  });

  return readings
    .map(reading => ({
      time: key === "quota" ? reading.quota_checked_at : reading.received_at,
      value: key === "signal" ? normalizeSignalDbm(reading.signal) : reading[key]
    }))
    .sort((a, b) => Date.parse(a.time) - Date.parse(b.time))
    .filter(point => {
      if (seen.has(point.time)) {
        return false;
      }
      seen.add(point.time);
      return true;
    });
}

function renderTrends(history) {
  for (const key of ["quota", "signal"]) {
    const series = trendSeries(history, key);
    const chart = document.getElementById(`${key}-chart`);
    chart.replaceChildren();
    chart.toggleAttribute("hidden", series.length === 0);
    document.getElementById(`${key}-chart-empty`).hidden = series.length > 0;
    document.getElementById(`${key}-chart-start`).textContent = series.length
      ? formatTime(series[0].time)
      : "—";
    document.getElementById(`${key}-chart-end`).textContent = series.length
      ? formatTime(series[series.length - 1].time)
      : "—";

    if (!series.length) {
      continue;
    }

    const values = series.map(point => point.value);
    const low = Math.min(...values);
    const high = Math.max(...values);

    const scale = Math.max(Math.abs(low), Math.abs(high), 1);
    const range = high / scale - low / scale;
    const start = Date.parse(series[0].time);
    const duration = Date.parse(series[series.length - 1].time) - start;
    const points = series.map(point => ({
      ...point,
      x: duration
        ? 60 + (Date.parse(point.time) - start) / duration * 520
        : 320,
      y: range
        ? 152 - (point.value / scale - low / scale) / range * 124
        : 90
    }));

    for (const y of [28, 90, 152]) {
      chart.appendChild(svgElement("line", {
        x1: 60,
        x2: 580,
        y1: y,
        y2: y,
        class: "chart-gridline"
      }));
    }

    const axisLabel = value => new Intl.NumberFormat("id-ID", {
      maximumFractionDigits: 1,
      notation: "compact"
    }).format(value);

    chart.appendChild(svgElement("text", {
      x: 4,
      y: range ? 32 : 94,
      class: "chart-axis"
    }, axisLabel(high)));

    if (range) {
      chart.appendChild(svgElement("text", {
        x: 4,
        y: 156,
        class: "chart-axis"
      }, axisLabel(low)));
    }

    chart.appendChild(svgElement("polyline", {
      points: points.map(point => `${point.x},${point.y}`).join(" "),
      class: "chart-line"
    }));

    for (const point of points) {
      const circle = svgElement("circle", {
        cx: point.x,
        cy: point.y,
        r: 4,
        class: "chart-point"
      });
      circle.appendChild(svgElement("title", {},
        `${formatTime(point.time)} · ${point.value} ${key === "quota" ? "GB" : "dBm"}${isSimView() ? " (data simulasi)" : ""}`
      ));
      chart.appendChild(circle);
    }
  }
}

// 8. Pesan pembaruan dan alur refresh
function buildRefreshMessage(data, summary = quotaSummary(data, [])) {
  const notices = [];

  if (demoMode) {
    notices.push(data.hasData
      ? "Menampilkan data dummy. Hardware belum terhubung."
      : "Belum ada data uji tersimpan. Hardware belum terhubung."
    );
  } else if (currentSource === "simulation") {
    notices.push(data.hasData
      ? "Menampilkan data simulasi (terpisah dari data hardware aktual)."
      : "Belum ada data simulasi tersimpan."
    );
  } else if (!data.hasData) {
    notices.push("Belum pernah menerima data dari perangkat hardware.");
  } else {
    if (data.status === "Offline") {
      notices.push("Perangkat tidak terhubung atau melewati batas heartbeat 180 detik. Data terakhir mungkin usang.");
    }
    if (summary.status === "failed") {
      notices.push(summary.quota === null
        ? "Cek USSD gagal. Nilai kuota belum tersedia."
        : "Cek USSD gagal. Kuota yang tampil berasal dari cek sukses sebelumnya."
      );
    }
    if (summary.status === "unknown" && !data.quota_checked_at) {
      notices.push("Menunggu pemeriksaan USSD.");
    }
  }

  notices.push(`Pembaruan layar: ${formatTime(data.server_time)}.`);
  return notices.join(" ");
}

async function refreshData() {
  if (refreshing) {
    return;
  }
  refreshing = true;
  const requestedSource = currentSource;

  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  const button = document.getElementById("refresh-button");
  const message = document.getElementById("refresh-message");

  button.disabled = true;
  message.classList.remove("is-error");
  message.textContent = isSimView()
    ? "Memperbarui tampilan data simulasi…"
    : "Mengambil data node…";

  try {
    let data;
    let history;

    if (simulationServer) {
      const rawLatest = await getNodeData("/api/node/latest", controller.signal);
      data = normalizeLatestData(rawLatest);
      validateNodeData(data);

      const rawHistory = await getNodeData("/api/node/history", controller.signal);
      history = normalizeHistoryData(rawHistory);
      validateHistoryData(history);
    } else {
      const [statusResp, rawLatest, rawHistory] = await Promise.all([
        getNodeData("/api/status", controller.signal),
        getNodeData(`/api/data/latest?source=${currentSource}`, controller.signal),
        getNodeData(`/api/data/history?source=${currentSource}&limit=${HISTORY_LIMIT}`, controller.signal)
      ]);

      if (requestedSource !== currentSource) return;
      if (rawLatest.source !== requestedSource || rawHistory.source !== requestedSource ||
          rawHistory.readings.some(row => row.source !== requestedSource)) {
        throw new Error("Sumber laporan tidak sesuai pilihan.");
      }
      data = normalizeLatestData(rawLatest, statusResp);
      validateNodeData(data);

      history = normalizeHistoryData(rawHistory);
      validateHistoryData(history);
    }

    const summary = quotaSummary(data, history.readings);
    renderDashboard(data, summary);
    renderHistory(history.readings);
    hasRenderedData = data.hasData || history.readings.length > 0;
    message.textContent = buildRefreshMessage(data, summary);
  } catch (error) {
    if (requestedSource !== currentSource) return;
    message.classList.add("is-error");
    message.textContent = hasRenderedData
      ? "Gagal mengambil data. Data sebelumnya tetap ditampilkan. Silakan coba lagi."
      : "Gagal mengambil data. Belum ada data tersedia. Silakan coba lagi.";
  } finally {
    clearTimeout(timeout);
    refreshing = false;
    button.disabled = false;
    if (requestedSource !== currentSource) refreshData();
  }
}

function switchSource(nextSource) {
  if (simulationServer || !["hardware", "simulation"].includes(nextSource) || nextSource === currentSource) {
    return;
  }
  currentSource = nextSource;
  lastHistoryJSON = null;
  hasRenderedData = false;
  if (typeof window !== "undefined" && window.history?.replaceState) {
    const url = new URL(window.location.href);
    if (nextSource === "hardware") {
      url.searchParams.delete("source");
    } else {
      url.searchParams.set("source", nextSource);
    }
    window.history.replaceState({}, "", url.toString());
  }
  renderDashboard({
    nodeId: "—", hasData: false, status: "Unknown", received_at: null,
    quota_check_status: "unknown", source: currentSource
  });
  renderHistory([]);
  refreshData();
}

// 9. Navigasi sidebar dan akses keyboard
function initSidebar() {
  if (typeof window === "undefined" || !window.matchMedia) {
    return;
  }

  const sidebar = document.getElementById("app-sidebar");
  const toggle = document.getElementById("mobile-nav-toggle");
  const close = document.getElementById("sidebar-close");
  const backdrop = document.getElementById("sidebar-backdrop");
  const main = document.getElementById("main-content");
  if (!sidebar || !toggle || !close || !backdrop || !main) {
    return;
  }

  const desktop = window.matchMedia("(min-width: 1024px)");
  const links = Array.from(sidebar.querySelectorAll("nav a"));
  let open = false;

  function setOpen(requested, restoreFocus = true) {
    open = requested && !desktop.matches;
    document.body.classList.toggle("sidebar-open", open);
    toggle.setAttribute("aria-expanded", String(open));
    backdrop.hidden = !open;
    main.inert = open;
    sidebar.inert = !desktop.matches && !open;

    if (open) {
      sidebar.setAttribute("role", "dialog");
      sidebar.setAttribute("aria-modal", "true");
      window.requestAnimationFrame(() => {
        if (open) {
          close.focus();
        }
      });
    } else {
      sidebar.removeAttribute("role");
      sidebar.removeAttribute("aria-modal");
      if (restoreFocus && !desktop.matches) {
        toggle.focus();
      }
    }
  }

  function updateCurrentLink() {
    const current = window.location.hash || "#overview";
    for (const link of links) {
      if (link.getAttribute("href") === current) {
        link.setAttribute("aria-current", "location");
      } else {
        link.removeAttribute("aria-current");
      }
    }
  }

  document.body.classList.add("nav-enhanced");
  toggle.addEventListener("click", () => setOpen(true));
  close.addEventListener("click", () => setOpen(false));
  backdrop.addEventListener("click", () => setOpen(false));
  for (const link of links) {
    link.addEventListener("click", () => {
      if (!desktop.matches) {
        setOpen(false, false);
      }

      const destination = document.querySelector(link.getAttribute("href"));
      if (destination) {
        if (destination.tagName === "DETAILS") {
          destination.open = true;
        }
        destination.setAttribute("tabindex", "-1");
        destination.focus({ preventScroll: true });
      }
    });
  }

  document.addEventListener("keydown", event => {
    if (!open) {
      return;
    }

    if (event.key === "Escape") {
      event.preventDefault();
      setOpen(false);
    } else if (event.key === "Tab") {
      const items = Array.from(sidebar.querySelectorAll(
        "a[href], button:not([disabled])"
      ));
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
  });

  desktop.addEventListener("change", () => {
    setOpen(false, sidebar.contains(document.activeElement));
  });
  window.addEventListener("hashchange", updateCurrentLink);
  setOpen(false, false);
  updateCurrentLink();
}

// 10. Inisialisasi halaman
console.assert(
  quotaStatus(2.1).label === "Aman" &&
  quotaStatus(2).label === "Menipis" &&
  quotaStatus(1).label === "Menipis" &&
  quotaStatus(0.9).label === "Kritis" &&
  quotaStatus(0).label === "Kritis",
  "Status kuota harus sesuai batas 1 GB dan 2 GB."
);

document.getElementById("refresh-button").addEventListener("click", refreshData);
document.getElementById("source-hardware")?.addEventListener("click", () => switchSource("hardware"));
document.getElementById("source-simulation")?.addEventListener("click", () => switchSource("simulation"));
syncSourceChrome();
refreshData();
setInterval(refreshData, REFRESH_INTERVAL_MS);
initSidebar();
