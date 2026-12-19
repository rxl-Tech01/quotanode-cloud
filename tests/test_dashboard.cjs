const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

function dashboard(demoMode = false, simulationServer = false) {
  const element = (tag = "div") => ({
    tagName: tag, dataset: {}, hidden: false,
    textContent: "", className: "", children: [],
    classList: { remove() {}, add() {}, toggle() {} },
    appendChild(child) { this.children.push(child); },
    setAttribute(name, value) { this[name] = value; },
    toggleAttribute(name, force) { this[name] = Boolean(force); },
    replaceChildren() { this.children = []; }, addEventListener() {},
    querySelectorAll() {
      const found = [];
      const walk = node => { if (node.tagName === "details" && node.open) found.push(node); node.children.forEach(walk); };
      this.children.forEach(walk);
      return found;
    }
  });
  const elements = new Map();
  const document = {
    body: { dataset: { demoMode: String(demoMode), simulationServer: String(simulationServer) } },
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, element());
      return elements.get(id);
    },
    createElement: element,
    createElementNS(namespace, tag) { return element(tag); }
  };
  const context = vm.createContext({
    document, console, Intl, AbortController, URLSearchParams,
    fetch: () => new Promise(() => {}), setTimeout() {}, clearTimeout() {}, setInterval() {}
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "script.js"), "utf8"), context);
  return { context, elements, run: code => vm.runInContext(code, context) };
}

test("WIB and quota age use server time, including unknown and future timestamps", () => {
  const { run } = dashboard();
  assert.match(run('formatTime("2026-10-09T20:30:00Z")'), /10 Okt 2026.*03[.:]30[.:]00 WIB/);
  assert.equal(run("formatTime(null)"), "Belum diketahui");
  assert.match(run('quotaAge(null, "2026-10-10T00:00:00Z")'), /Belum ada/);
  for (const [time, expected] of [["00:00:00", "0 detik"], ["00:01:00", "1 menit"], ["02:00:00", "2 jam"]]) {
    assert.ok(run(`quotaAge("2026-10-10T00:00:00Z", "2026-10-10T${time}Z")`).includes(expected));
  }
  assert.match(run('quotaAge("2026-10-08T00:00:00Z", "2026-10-10T00:00:00Z")'), /2 hari/);
  assert.match(run('quotaAge("2026-10-11T00:00:00Z", "2026-10-10T00:00:00Z")'), /belum dapat dihitung/);
});

test("demo Online data never claims hardware connection, including after refresh", () => {
  const { context, elements, run } = dashboard(true);
  context.reading = {
    hasData: true, nodeId: "NODE-001", status: "Online", status_at_observation: "Online",
    provider: "Operator contoh", signal: -75, quota: 8.4, expiredDate: null,
    quota_check_status: "success", quota_checked_at: "2026-10-14T00:00:00Z",
    received_at: "2026-10-14T00:00:00Z", server_time: "2026-10-14T00:00:30Z"
  };
  run("renderDashboard(reading); renderHistory([reading]); renderDashboard(reading)");
  assert.equal(elements.get("device-status").textContent, "Hardware belum terhubung");
  assert.equal(elements.get("device-status").className, "badge text-bg-secondary");
  assert.equal(elements.get("quota-status").textContent, "Aman (contoh)");
  assert.equal(elements.get("check-status").textContent, "Berhasil (simulasi)");
  const cells = elements.get("history-body").children[0].children;
  assert.equal(cells[2].textContent, "Simulasi");
  assert.equal(cells[6].textContent, "Cek simulasi");
  assert.equal(cells[7].children[0].textContent, "Berhasil (simulasi)");
  context.reading.hasData = false;
  context.reading.status = "Unknown";
  run("renderDashboard(reading)");
  assert.equal(elements.get("device-status").textContent, "Hardware belum terhubung");
});

test("trends preserve zero, omit unknown quota, and deduplicate heartbeat readings", () => {
  const { context, run, elements } = dashboard();
  context.history = [
    { quota: 0, signal: -80, received_at: "2026-10-10T02:00:00Z", quota_checked_at: "2026-10-10T01:00:00Z" },
    { quota: 0, signal: -75, received_at: "2026-10-10T01:00:00Z", quota_checked_at: "2026-10-10T01:00:00Z" },
    { quota: 1, signal: null, received_at: "2026-10-10T00:00:00Z", quota_checked_at: "2026-10-10T00:00:00Z" },
    { quota: null, signal: null, received_at: "2026-10-09T23:00:00Z", quota_checked_at: null }
  ];
  assert.equal(run('JSON.stringify(trendSeries(history, "quota").map(point => point.value))'), "[1,0]");
  assert.equal(run('trendSeries(history, "signal").length'), 2);
  run("renderTrends(history)");
  assert.equal(elements.get("quota-chart").hidden, false);
  assert.equal(elements.get("quota-chart-empty").hidden, true);
  const points = elements.get("quota-chart").children.filter(child => child.tagName === "circle");
  assert.equal(points.length, 2);
  assert.equal(points[1].cy, 152);
  assert.match(points[1].children[0].textContent, /0 GB/);
  run("renderTrends([])");
  assert.equal(elements.get("quota-chart").hidden, true);
  assert.equal(elements.get("quota-chart-empty").hidden, false);
});

test("failed check retains zero and its successful reading time in card and history", () => {
  const { context, elements, run } = dashboard();
  context.reading = {
    hasData: true, nodeId: "SIM-NODE-001", status: "Offline", status_at_observation: "Online",
    provider: "Operator simulasi", signal: -75, quota: 0, expiredDate: null,
    quota_check_status: "failed", quota_checked_at: "2026-10-10T00:00:00Z",
    received_at: "2026-10-10T01:00:00Z", server_time: "2026-10-10T02:00:00Z"
  };
  run("renderDashboard(reading); renderHistory([reading]);");
  assert.equal(elements.get("quota").textContent, "0.0 GB");
  assert.equal(elements.get("device-status").textContent, "Offline");
  assert.equal(elements.get("check-status").textContent, "Gagal");
  assert.match(elements.get("quota-time").textContent, /07[.:]00[.:]00 WIB/);
  assert.match(elements.get("quota-age").textContent, /2 jam/);
  const cells = elements.get("history-body").children[0].children;
  assert.equal(cells.length, 10);
  assert.equal(cells[2].textContent, "Belum diketahui");
  assert.equal(cells[5].textContent, "0.0 GB");
  assert.equal(cells[6].textContent, "Cek USSD");
  assert.equal(cells[7].children[0].textContent, "Gagal");
  assert.match(cells[8].textContent, /07[.:]00[.:]00 WIB/);
  const card = elements.get("history-cards").children[0];
  assert.equal(card.children[0].children[1].textContent, "0.0 GB");
  assert.equal(card.children[1].children[1].children[0].textContent, "Gagal");
  const detail = card.children[2];
  detail.open = true;
  run("renderHistory([reading])");
  assert.equal(elements.get("history-cards").children[0], card, "unchanged polling preserves DOM and focus");
  context.reading.provider = "<script>example</script>";
  run("renderHistory([reading])");
  const updatedDetail = elements.get("history-cards").children[0].children[2];
  assert.equal(updatedDetail.open, true);
  assert.equal(updatedDetail.children[1].children[3].textContent, "<script>example</script>");
  assert.match(updatedDetail.children[1].children[7].textContent, /07[.:]00[.:]00 WIB/);
  run("renderHistory([])");
  assert.equal(elements.get("history-body").children[0].children[0].colSpan, 10);
  assert.match(elements.get("history-cards").children[0].textContent, /Belum ada riwayat/);
});


test("refresh reads Fase 3 APIs and failed refresh preserves the last displayed data", async () => {
  const { context, elements, run } = dashboard(false, false);
  const calls = [];
  const statusResp = {
    backend_status: "running",
    heartbeat_timeout_seconds: 180,
    device: { device_id: "QuotaNode-01", status: "online", last_seen: "2026-11-26T05:00:00Z", seconds_since_last_seen: 10 },
    server_time: "2026-11-26T05:00:10Z"
  };
  const latestResp = {
    has_data: true,
    device_id: "QuotaNode-01",
    temperature: 29.5,
    humidity: 75,
    operator: "by.U",
    signal: 31,
    quota: 2.367,
    quota_status: "success",
    expired_date: "18/11/2026",
    source: "hardware",
    received_at: "2026-11-26T05:00:00Z",
    quota_checked_at: "2026-11-26T05:00:00Z",
    device_status: "online",
    server_time: "2026-11-26T05:00:10Z"
  };
  context.fetch = async (url, options) => {
    calls.push({ url, method: options.method ?? "GET" });
    if (url === "/api/status") return { ok: true, json: async () => statusResp };
    if (url.startsWith("/api/data/latest")) return { ok: true, json: async () => latestResp };
    return {
      ok: true,
      json: async () => ({ device_id: "QuotaNode-01", source: "hardware", count: 0, readings: [], server_time: latestResp.server_time })
    };
  };
  run("refreshing = false");
  await run("refreshData()");
  assert.deepEqual(calls, [
    { url: "/api/status", method: "GET" },
    { url: "/api/data/latest?source=hardware", method: "GET" },
    { url: "/api/data/history?source=hardware&limit=10", method: "GET" }
  ]);
  assert.equal(elements.get("node-id").textContent, "QuotaNode-01");
  assert.equal(elements.get("device-status").textContent, "Online");
  assert.equal(elements.get("provider").textContent, "by.U");
  assert.equal(elements.get("quota").textContent, "2.367 GB");
  assert.equal(elements.get("expiry").textContent, "18 November 2026");
  assert.equal(elements.get("expiry-status").textContent, "Tanggal sudah lewat");
  assert.equal(elements.get("signal").textContent, "-51 dBm (CSQ 31)");
  assert.equal(elements.get("temp-row").hidden, false);
  assert.equal(elements.get("temperature").textContent, "29.5 °C");
  assert.equal(elements.get("hum-row").hidden, false);
  assert.equal(elements.get("humidity").textContent, "75 %");

  const received = elements.get("last-update").textContent;
  context.fetch = async () => { throw new Error("connection unavailable"); };
  await run("refreshData()");
  assert.equal(elements.get("quota").textContent, "2.367 GB");
  assert.equal(elements.get("last-update").textContent, received);
  assert.match(elements.get("refresh-message").textContent, /Data sebelumnya tetap ditampilkan/);
  assert.equal(elements.get("refresh-button").disabled, false);
});

test("empty hardware state displays Belum pernah menerima data and hides optional sensors", async () => {
  const { context, elements, run } = dashboard(false, false);
  context.fetch = async (url) => {
    if (url === "/api/status") {
      return {
        ok: true,
        json: async () => ({
          backend_status: "running",
          heartbeat_timeout_seconds: 180,
          device: { device_id: "QuotaNode-01", status: "no_data", last_seen: null, seconds_since_last_seen: null },
          server_time: "2026-11-26T05:00:00Z"
        })
      };
    }
    if (url.startsWith("/api/data/latest")) {
      return {
        ok: true,
        json: async () => ({
          has_data: false, device_id: "QuotaNode-01", temperature: null, humidity: null,
          operator: null, signal: null, quota: null, quota_status: "unknown",
          expired_date: null, source: "hardware", received_at: null, quota_checked_at: null,
          device_status: "no_data", server_time: "2026-11-26T05:00:00Z"
        })
      };
    }
    return { ok: true, json: async () => ({ device_id: "QuotaNode-01", source: "hardware", readings: [], server_time: "2026-11-26T05:00:00Z" }) };
  };
  run("refreshing = false");
  await run("refreshData()");
  assert.equal(elements.get("device-status").textContent, "Belum pernah menerima data");
  assert.equal(elements.get("check-status").textContent, "Menunggu pemeriksaan");
  assert.equal(elements.get("expiry-status").hidden, true);
  assert.equal(elements.get("quota").textContent, "Belum diketahui");
  assert.equal(elements.get("temp-row").hidden, true);
  assert.equal(elements.get("hum-row").hidden, true);
});

test("expiry uses WIB calendar days, including midnight and year rollover", () => {
  const { run } = dashboard();
  for (const [time, label] of [
    ["2026-12-28T16:59:59Z", "4 hari lagi"],
    ["2026-12-28T17:00:00Z", "3 hari lagi"],
    ["2026-12-31T16:59:59Z", "1 hari lagi"],
    ["2026-12-31T17:00:00Z", "Hari ini (WIB)"],
    ["2027-01-01T17:00:00Z", "Tanggal sudah lewat"]
  ]) {
    assert.equal(run(`packageExpiry("2027-01-01", "${time}").label`), label);
  }
  assert.equal(run('packageExpiry("2026-02-30", "2026-02-28T00:00:00Z").label'), "");
  assert.equal(run('packageExpiry("2026-12-20", null).label'), "");
  assert.equal(run('packageExpiry("24 Oktober 2026").date'), "24 Oktober 2026");
});

test("quota thresholds include both bounds and preserve zero", () => {
  const { run } = dashboard();
  for (const [gb, label] of [[0, "Kritis"], [0.999, "Kritis"], [1, "Menipis"],
    [2, "Menipis"], [2.001, "Aman"], [null, "Belum diketahui"]]) {
    assert.equal(run(`quotaStatus(${gb}).label`), label);
  }
});

test("USSD dates stay verbatim across WIB midnight, without inventing an expiry hour", () => {
  const { context, run, elements } = dashboard();
  context.reading = {
    source: "hardware", nodeId: "gateway", hasData: true, status: "Online",
    quota_check_status: "success", quota_checked_at: "2026-12-19T16:38:06Z",
    received_at: "2026-12-19T16:38:06Z", server_time: "2026-12-19T17:05:53Z"
  };
  for (const [input, day] of [["20/12/2026", 20], ["2026-12-21", 21]]) {
    context.reading.expiredDate = input;
    run("renderDashboard(reading); renderHistory([reading])");
    assert.equal(elements.get("expiry").textContent, day + " Desember 2026");
    assert.equal(elements.get("history-body").children[0].children[9].textContent, day + " Desember 2026");
    assert.equal(elements.get("validity-heading").textContent, "Masa aktif berdasarkan USSD");
    assert.doesNotMatch(elements.get("expiry-status").textContent, /00:00|23:59|berakhir/i);
  }
});

test("an old hardware heartbeat stays received on desktop and mobile", () => {
  const { context, run, elements } = dashboard();
  context.raw = {
    server_time: "2026-12-19T17:06:36Z",
    readings: [{ device_id: "gateway", received_at: "2026-12-19T17:02:07Z",
      quota_status: "unknown", source: "hardware" }]
  };
  run("renderHistory(normalizeHistoryData(raw).readings)");
  const cells = elements.get("history-body").children[0].children;
  assert.equal(cells[2].textContent, "Hardware");
  assert.equal(cells[7].children[0].textContent, "Diterima");
  const mobile = elements.get("history-cards").children[0].children[1].children;
  assert.equal(mobile[0].children[0].textContent, "Hardware");
  assert.equal(mobile[1].children[0].textContent, "Diterima");
});

test("switching source clears stale data and rejects responses with mixed sources", async () => {
  const { context, run, elements } = dashboard();
  run('renderDashboard({quota: 2, status: "Online", hasData: true, received_at: null}); switchSource("simulation")');
  assert.equal(elements.get("quota").textContent, "Belum diketahui");
  assert.equal(elements.get("validity-heading").textContent, "Masa aktif simulasi");
  context.fetch = async () => ({ ok: true, json: async () => ({
    device_id: "gateway", source: "simulation", has_data: true, quota: 9,
    received_at: "2026-12-19T17:00:00Z", server_time: "2026-12-19T17:00:00Z",
    readings: [{ source: "hardware", received_at: "2026-12-19T17:00:00Z" }]
  }) });
  await run("refreshing = false; refreshData()");
  assert.match(elements.get("refresh-message").textContent, /Gagal/);
  assert.equal(elements.get("quota").textContent, "Belum diketahui");
});

test("heartbeat and USSD are distinct, even after the successful row leaves history", () => {
  const { run, context, elements } = dashboard();
  const checked = "2026-12-19T16:34:28Z";
  const latest = "2026-12-19T16:36:28Z";
  context.data = {
    hasData: true, nodeId: "NODE-001", status: "Online", status_at_observation: "Online",
    source: "hardware", quota: 6.892, expiredDate: "2026-12-20", signal: 31,
    quota_check_status: "unknown", quota_checked_at: checked,
    received_at: latest, heartbeat_at: latest, server_time: latest
  };
  const success = { ...context.data, received_at: checked, quota_check_status: "success" };
  context.rows = [context.data, success];
  const render = () => run("renderDashboard(data, quotaSummary(data, rows)); renderHistory(rows)");
  render();
  assert.match(elements.get("heartbeat-time").textContent, /23[.:]36[.:]28 WIB/);
  assert.match(elements.get("quota-time").textContent, /23[.:]34[.:]28 WIB/);
  assert.equal(elements.get("check-status").textContent, "Berhasil");
  assert.equal(elements.get("expiry").textContent, "20 Desember 2026");
  const [heartbeat, ussd] = elements.get("history-body").children;
  assert.equal(heartbeat.children[6].textContent, "Heartbeat");
  assert.equal(heartbeat.children[7].children[0].textContent, "Diterima");
  assert.equal(ussd.children[6].textContent, "Cek USSD");
  assert.equal(elements.get("history-cards").children[0].children[1].children[1].textContent, "Heartbeat");
  context.rows = [context.data];
  render();
  assert.equal(elements.get("check-status").textContent, "Cek sukses tercatat");
  assert.doesNotMatch(run("buildRefreshMessage(data)"), /belum diketahui|Menunggu/);

  const failure = { ...success, quota_check_status: "failed", received_at: "2026-12-19T16:35:28Z", quota: null };
  context.data.quota = null;
  context.rows = [context.data, failure, success];
  render();
  assert.equal(elements.get("check-status").textContent, "Gagal");
  assert.equal(elements.get("quota").textContent, "6.892 GB");
  assert.match(run("buildRefreshMessage(data, quotaSummary(data, rows))"), /cek sukses sebelumnya/);
  context.rows = [{ ...failure, source: "simulation" }, { ...failure, nodeId: "OTHER" },
    { ...success, quota_checked_at: "2026-12-18T16:34:28Z" }];
  render();
  assert.equal(elements.get("check-status").textContent, "Cek sukses tercatat");
  assert.equal(elements.get("quota").textContent, "Belum diketahui");
});

test("an unavailable API on first load reports failure without inventing measurements", async () => {
  const { context, elements, run } = dashboard(false, false);
  context.fetch = async () => ({ ok: false, status: 503 });
  run("refreshing = false");
  await run("refreshData()");
  assert.match(elements.get("refresh-message").textContent, /Belum ada data tersedia/);
  assert.equal(elements.get("refresh-button").disabled, false);
  assert.equal(elements.has("quota"), false);
});
