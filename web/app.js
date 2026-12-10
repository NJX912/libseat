/* LibSeat 前端逻辑 */
"use strict";

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));

const S = {
  cfg: null,
  libs: [],
  prefs: [],
  selectedLibId: 0,
  seq: 0,
  phase: "idle",
  lastPhase: "idle",
  busy: false,
  countdownEnd: null,
  countdownStart: null,
  hasCookie: false,
  autoInit: false,
  dismissedBanner: false,
  resultKey: "",
  historyKey: "",
  libsKey: "",
  prefMode: "names",
  lastState: null,
  logSeq: 0,
  map: null,
  mapSel: [],
  mapReq: 0,
};

const PHASE = {
  idle:     { eyebrow: "准备就绪", sub: "设置抢座时间，点「开始等待」", ring: "待机" },
  checking: { eyebrow: "正在检查登录…", sub: "验证 Cookie 与账号状态", ring: "检查" },
  waiting:  { eyebrow: "等待触发", sub: "倒计时结束自动发起预约", ring: "等待" },
  prefetch: { eyebrow: "正在获取座位图…", sub: "按偏好生成候选序列", ring: "准备" },
  grabbing: { eyebrow: "正在抢座…", sub: "按偏好顺序逐个尝试", ring: "抢座" },
  done:     { eyebrow: "已完成", sub: "结果见右侧与微信推送", ring: "完成" },
  error:    { eyebrow: "出错了", sub: "查看日志或提示信息", ring: "失败" },
};
const RANK = { idle: -1, checking: 0, waiting: 1, prefetch: 2, grabbing: 3, done: 4, error: 3 };

// ---------------------------------------------------------------- 基础

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const r = await fetch(path, opts);
  let j;
  try { j = await r.json(); } catch (e) { throw new Error("服务响应异常"); }
  if (!r.ok || j.ok === false) throw new Error(j.error || ("HTTP " + r.status));
  return j;
}

function toast(msg, kind = "") {
  const box = $("#toasts");
  const div = document.createElement("div");
  div.className = "toast " + kind;
  div.textContent = msg;
  box.appendChild(div);
  setTimeout(() => {
    div.style.opacity = "0";
    div.style.transform = "translateY(6px)";
    div.style.transition = "all .2s";
    setTimeout(() => div.remove(), 220);
  }, 3200);
}

function setConn(ok) {
  $("#conn").classList.toggle("ok", ok);
  $("#conn").classList.toggle("bad", !ok);
  $("#connText").textContent = ok ? "已连接" : "连接断开";
}

const pad2 = (n) => String(n).padStart(2, "0");
function fmtHMS(sec) {
  sec = Math.max(0, Math.floor(sec));
  return `${pad2(Math.floor(sec / 3600))}:${pad2(Math.floor((sec % 3600) / 60))}:${pad2(sec % 60)}`;
}

// ---------------------------------------------------------------- 启动

async function boot() {
  bindEvents();
  $("#todayLabel").textContent = new Date().toLocaleDateString("zh-CN", {
    month: "long", day: "numeric", weekday: "short",
  });
  try {
    const r = await api("/api/config");
    S.cfg = r.config;
    applyConfig();
  } catch (e) {
    toast("读取配置失败：" + e.message, "error");
  }
  renderPrefs();
  if (location.hash === "#settings") openSettings();
  poll();
  setInterval(ticker, 100);
  setInterval(() => {
    if (document.hidden || S.busy) return;
    if (!$("#mapWrap").closest(".hidden")) fetchSeatMap(true);
  }, 8000);
  setInterval(() => {
    $("#clock").textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
  }, 250);
}

function applyConfig() {
  const c = S.cfg || {};
  $("#timeInput").value = c.trigger_time || "07:00:00";
  $("#advanceInput").value = c.advance_ms ?? 120;
  $("#attemptsInput").value = c.max_attempts ?? 8;
  S.prefs = normalizePrefs(c.seat_preferences);
  if (!S.prefs.length) S.prefs = [{ mode: "any" }];
  S.selectedLibId = Number(c.lib_id || 0) || 0;
  $("#pushToken").value = c.pushplus_token || "";
  $("#wecomHook").value = c.wecom_webhook || "";
}

// ---------------------------------------------------------------- 轮询

async function poll() {
  try {
    const st = await api(`/api/state?since=${S.seq}`);
    applyState(st);
    setConn(true);
  } catch (e) {
    setConn(false);
  }
  setTimeout(poll, 600);
}

function applyState(st) {
  S.lastState = st;
  S.seq = st.seq;
  const hadCookie = S.hasCookie;
  S.hasCookie = !!st.has_cookie;

  // 登录状态
  const login = st.login || {};
  const pill = $("#loginPill");
  pill.classList.remove("ok", "bad");
  if (login.ok === true) {
    pill.classList.add("ok");
    $("#loginText").textContent = login.name ? `已登录 · ${login.name}` : "已登录";
  } else if (login.ok === false) {
    pill.classList.add("bad");
    $("#loginText").textContent = "登录失效";
  } else {
    $("#loginText").textContent = "未检查登录";
  }

  // Cookie 提示条：没有文件或 JWT 已过期时提醒
  S.cookieExp = st.cookie_exp || 0;
  const expired = S.cookieExp && S.cookieExp * 1000 <= Date.now();
  const banner = $("#cookieBanner");
  if ((st.has_cookie && !expired) || S.dismissedBanner) {
    banner.classList.add("hidden");
  } else {
    banner.classList.remove("hidden");
    banner.querySelector("b").textContent = st.has_cookie
      ? "Cookie 已过期，请重新抓包"
      : "还没检测到 Cookie";
  }

  if (st.cookie_mtime) {
    const expTxt = S.cookieExp
      ? `，有效期至 ${new Date(S.cookieExp * 1000).toLocaleTimeString("zh-CN", {
          hour12: false, hour: "2-digit", minute: "2-digit",
        })}${expired ? "（已过期）" : ""}`
      : "";
    $("#cookieInfo").textContent = `已找到 cookie.txt（更新于 ${st.cookie_mtime}${expTxt}）`;
    $("#loginPill").title = S.cookieExp
      ? `Cookie 有效期至 ${new Date(S.cookieExp * 1000).toLocaleString("zh-CN", { hour12: false })}${expired ? "（已过期）" : ""}`
      : "点击检查登录";
  } else {
    $("#cookieInfo").textContent = "未找到 cookie.txt";
  }

  // 场馆（服务端缓存）
  if (Array.isArray(st.libs) && st.libs.length) {
    const key = st.libs.map((x) => x.lib_id).join(",");
    if (key !== S.libsKey) {
      S.libsKey = key;
      S.libs = st.libs;
      renderLibs();
      fetchLayout();
      fetchSeatMap(true);
    }
  }

  // 阶段
  if (st.last_phase) S.lastPhase = st.last_phase;
  if (st.phase !== S.phase) setPhase(st.phase);
  setBusy(!!st.busy);

  // 倒计时
  S.countdownEnd = st.countdown_end;
  S.countdownStart = st.countdown_start;
  if (st.offset !== undefined) {
    const ms = (st.offset * 1000).toFixed(0);
    $("#heroMeta").textContent = (st.offset >= 0 ? "校时 +" : "校时 ") + ms + "ms";
  }

  renderResult(st.result);
  renderHistory(st.history || []);
  appendLogs(st.logs || []);

  if (!S.autoInit) {
    S.autoInit = true;
    if (st.has_cookie) S.pendingAuto = true;
  }
  if (st.has_cookie && !hadCookie) S.pendingAuto = true;
  if (S.pendingAuto) {
    S.pendingAuto = false;
    checkLogin(true).then((ok) => { if (ok) refreshLibs().catch(() => {}); });
  }
}

// ---------------------------------------------------------------- 阶段与计时

function setPhase(phase) {
  if (phase !== "error") S.lastPhase = phase;
  S.phase = phase;
  const meta = PHASE[phase] || PHASE.idle;
  $("#phaseEyebrow").textContent = meta.eyebrow;
  $("#phaseSub").textContent = meta.sub;

  const items = [...$("#timeline").children];
  const r = RANK[phase] ?? -1;
  const errIdx = phase === "error" ? Math.max(0, RANK[S.lastPhase] ?? 0) : -1;
  items.forEach((li, i) => {
    li.classList.toggle("done", phase !== "error" && i < r);
    li.classList.toggle("active", phase !== "error" && i === r);
    li.classList.toggle("error", phase === "error" && i === errIdx);
  });

  if (phase === "idle") {
    $("#countdown").textContent = "--:--:--";
    setProgress(0);
    $("#ringLabel").textContent = "待机";
    $("#ringValue").textContent = "0%";
    document.title = "LibSeat · 图书馆抢座助手";
  } else if (phase === "done") {
    $("#countdown").textContent = "00:00:00";
    setProgress(100);
    $("#ringLabel").textContent = "完成";
    $("#ringValue").textContent = "100%";
  } else if (phase === "error") {
    $("#countdown").textContent = "--:--:--";
    $("#ringLabel").textContent = "失败";
    setTimeout(() => {
      if (S.phase === "error") document.title = "出错 · LibSeat";
    }, 0);
  } else {
    $("#ringLabel").textContent = meta.ring;
  }
}

function setProgress(pct) {
  pct = Math.min(100, Math.max(0, pct));
  $("#ring").style.setProperty("--p", pct.toFixed(1));
  $("#progressBar").style.width = pct.toFixed(1) + "%";
}

function ticker() {
  if (!S.countdownEnd) return;
  const rem = S.countdownEnd - Date.now() / 1000;
  $("#countdown").textContent = fmtHMS(rem);
  let pct = 0;
  if (S.countdownStart && S.countdownEnd > S.countdownStart) {
    pct = (1 - rem / (S.countdownEnd - S.countdownStart)) * 100;
  }
  setProgress(pct);
  $("#ringValue").textContent = Math.round(Math.min(100, Math.max(0, pct))) + "%";
  document.title = `${fmtHMS(rem)} · LibSeat`;
}

function setBusy(busy) {
  S.busy = busy;
  $("#btnStart").disabled = busy;
  $("#btnNow").disabled = busy;
  $("#btnStop").disabled = !busy;
  $("#btnRefreshLibs").disabled = busy;
  $("#libSelect").disabled = busy;
}

// ---------------------------------------------------------------- 登录 / 场馆

async function checkLogin(silent) {
  try {
    const r = await api("/api/check", {});
    if (r.login && r.login.ok) {
      $("#loginPill").classList.remove("bad");
      $("#loginPill").classList.add("ok");
      $("#loginText").textContent = `已登录 · ${r.login.name || ""}`;
      if (!silent) toast(`登录有效：${r.login.name || ""}`, "ok");
      return true;
    }
    $("#loginPill").classList.remove("ok");
    $("#loginPill").classList.add("bad");
    $("#loginText").textContent = "登录失效";
    toast("登录失效：" + (r.login && r.login.msg || "未知原因"), "error");
    return false;
  } catch (e) {
    toast(e.message, "error");
    return false;
  }
}

async function refreshLibs() {
  const r = await api("/api/libs", {});
  S.libs = r.libs || [];
  S.libsKey = S.libs.map((x) => x.lib_id).join(",");
  renderLibs();
  if (S.libs.length) {
    toast(`已加载 ${S.libs.length} 个场馆`, "ok");
    fetchLayout();
    fetchSeatMap(true);
  }
}

function renderLibs() {
  const sel = $("#libSelect");
  if (!S.libs.length) {
    sel.innerHTML = '<option value="">没有可用场馆</option>';
    return;
  }
  const want = S.selectedLibId || Number(S.cfg?.lib_id) || 0;
  const found = S.libs.some((x) => Number(x.lib_id) === Number(want));
  S.selectedLibId = found ? Number(want) : Number(S.libs[0].lib_id);
  sel.innerHTML = S.libs.map((x) => {
    const sub = x.seats_total ? ` · 余${x.seats_has ?? "-"}/${x.seats_total}` : "";
    const floor = x.lib_floor && !String(x.lib_name || "").includes(x.lib_floor)
      ? `(${x.lib_floor})` : "";
    const closed = x.is_open === false ? " [关闭]" : "";
    return `<option value="${esc(x.lib_id)}">${esc(x.lib_name)}${esc(floor)}${esc(closed)}${esc(sub)}</option>`;
  }).join("");
  sel.value = String(S.selectedLibId);
}

function currentLib() {
  return S.libs.find((x) => Number(x.lib_id) === Number(S.selectedLibId)) || null;
}

let layoutReq = 0;
async function fetchLayout() {
  const lib = currentLib();
  if (!lib || !S.hasCookie) return;
  const my = ++layoutReq;
  $("#seatStats").innerHTML = '<span class="stat muted">正在读取座位图…</span>';
  try {
    const r = await api("/api/layout", {
      lib_id: lib.lib_id, lib_type: lib.lib_type, seat_preferences: S.prefs,
    });
    if (my !== layoutReq) return;
    const parts = [
      `<span class="stat"><b>${r.total ?? "?"}</b> 个座位</span>`,
      `<span class="stat ${r.candidates ? "ok" : "warn"}">命中 <b>${r.candidates ?? "?"}</b> 个候选</span>`,
    ];
    if (r.sample && r.sample.length) {
      parts.push(`<span class="stat muted">如 ${esc(r.sample.slice(0, 3).join("、"))}</span>`);
    }
    $("#seatStats").innerHTML = parts.join("");
  } catch (e) {
    if (my === layoutReq) {
      $("#seatStats").innerHTML = `<span class="stat warn">${esc(e.message)}</span>`;
    }
  }
}

// ---------------------------------------------------------------- 座位图

function axisIndex(values, maxGap) {
  const uniq = Array.from(new Set(values)).sort((a, b) => a - b);
  const map = new Map();
  let idx = 0;
  uniq.forEach((v, i) => {
    if (i > 0) {
      const d = Math.round(v - uniq[i - 1]);
      idx += Math.min(Math.max(d, 1), maxGap);
    }
    map.set(v, idx);
  });
  return { map, count: idx + 1 };
}

async function fetchSeatMap(quiet) {
  const lib = currentLib();
  const empty = $("#mapEmpty");
  const box = $("#seatMap");
  if (!lib) {
    S.map = null;
    S.mapSel = [];
    box.innerHTML = "";
    empty.textContent = "选择场馆后显示座位图";
    empty.classList.remove("hidden");
    return;
  }
  if (!S.hasCookie) {
    S.map = null;
    box.innerHTML = "";
    empty.textContent = "缺少 cookie.txt，先抓包写入后再看实时座位";
    empty.classList.remove("hidden");
    return;
  }
  const my = ++S.mapReq;
  try {
    const r = await api("/api/seatmap", { lib_id: lib.lib_id, lib_type: lib.lib_type });
    if (my !== S.mapReq) return;
    S.map = r;
    const t = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    $("#mapMeta").textContent = `余 ${r.seats_left} / ${r.total} · ${t}`;
    empty.classList.add("hidden");
    renderSeatMap();
  } catch (e) {
    if (my !== S.mapReq) return;
    S.map = null;
    S.mapSel = [];
    box.innerHTML = "";
    empty.textContent = "座位图加载失败：" + e.message;
    empty.classList.remove("hidden");
    $("#mapMeta").textContent = "";
    if (!quiet) toast(e.message, "error");
  }
}

function renderSeatMap() {
  const lay = S.map;
  const box = $("#seatMap");
  if (!lay) return;
  const all = (lay.seats || []).filter(
    (s) => Number.isFinite(Number(s.x)) && Number.isFinite(Number(s.y)));
  const seats = all.filter((s) => s.seat !== false && s.name !== "");
  const furns = all.filter((s) => s.seat === false);
  if (!seats.length) {
    box.innerHTML = "";
    $("#mapEmpty").textContent = "没有座位数据";
    $("#mapEmpty").classList.remove("hidden");
    return;
  }
  const xs = axisIndex(all.map((s) => Number(s.x)), 3);
  const ys = axisIndex(all.map((s) => Number(s.y)), 3);
  const avail = Math.max(320, $("#mapWrap").clientWidth - 22);
  const cell = Math.max(16, Math.min(32, Math.floor(avail / xs.count)));
  const rowStep = cell * 1.55;
  const size = cell - 2;

  box.style.width = `${xs.count * cell}px`;
  box.style.height = `${ys.count * rowStep}px`;

  const frag = document.createDocumentFragment();
  const selNames = new Set(S.mapSel.map((x) => x.name));

  for (const s of furns) {
    const col = xs.map.get(Number(s.x));
    const row = ys.map.get(Number(s.y));
    const d = document.createElement("i");
    d.className = `furn ${s.state || "bar"}`;
    const vertical = s.state === "entrance" && Number(s.x) === Number(lay.max_x ?? 1e9);
    if (vertical) {
      d.style.left = `${col * cell + cell * 0.3}px`;
      d.style.top = `${row * rowStep + 1}px`;
      d.style.width = `${Math.max(4, cell * 0.38)}px`;
      d.style.height = `${size}px`;
    } else {
      d.style.left = `${col * cell + 1}px`;
      d.style.top = `${row * rowStep + cell * 0.3}px`;
      d.style.width = `${size}px`;
      d.style.height = `${Math.max(5, cell * 0.45)}px`;
    }
    frag.appendChild(d);
  }

  for (const s of seats) {
    const col = xs.map.get(Number(s.x));
    const row = ys.map.get(Number(s.y));
    const el = document.createElement("div");
    el.className = `seat ${s.state || "free"}`;
    if (selNames.has(s.name)) el.classList.add("selected");
    el.style.left = `${col * cell + 1}px`;
    el.style.top = `${row * rowStep + 1}px`;
    el.style.width = `${size}px`;
    el.style.height = `${size}px`;
    el.dataset.name = s.name;
    el.dataset.key = s.key || "";
    const num = document.createElement("span");
    num.className = "num";
    num.textContent = s.name;
    num.style.fontSize = `${Math.max(7, Math.min(12, Math.floor(size * 0.46)))}px`;
    el.appendChild(num);
    const order = S.mapSel.findIndex((x) => x.name === s.name);
    if (order >= 0) {
      const b = document.createElement("i");
      b.className = "order";
      b.textContent = String(order + 1);
      el.appendChild(b);
    }
    frag.appendChild(el);
  }
  box.innerHTML = "";
  box.appendChild(frag);
  updatePickedBar();
}

function updatePickedBar() {
  const n = S.mapSel.length;
  $("#pickedText").textContent = n
    ? `已选 ${n} 个：${S.mapSel.map((x) => x.name).join("、")}`
    : "未选座位";
  $("#btnAddPicked").disabled = n === 0;
  $("#btnClearPicked").disabled = n === 0;
}

function onMapClick(e) {
  const el = e.target.closest(".seat");
  if (!el || !el.dataset.name) return;
  if (!el.classList.contains("free") && !el.classList.contains("selected")) return;
  const name = el.dataset.name;
  const idx = S.mapSel.findIndex((x) => x.name === name);
  if (idx >= 0) {
    S.mapSel.splice(idx, 1);
  } else {
    if (S.mapSel.length >= 10) return toast("最多选 10 个座位", "warn");
    S.mapSel.push({ name, key: el.dataset.key || "" });
  }
  syncMapSelection();
  updatePickedBar();
}

// 只改选中态，不重建座位图：连续快点也不会因为 DOM 被替换而丢点击
function syncMapSelection() {
  const sel = new Map(S.mapSel.map((x, i) => [x.name, i + 1]));
  for (const el of document.querySelectorAll("#seatMap .seat")) {
    const order = sel.get(el.dataset.name);
    el.classList.toggle("selected", order !== undefined);
    let badge = el.querySelector(".order");
    if (order === undefined) {
      if (badge) badge.remove();
      continue;
    }
    if (!badge) {
      badge = document.createElement("i");
      badge.className = "order";
      el.appendChild(badge);
    }
    badge.textContent = String(order);
  }
}

function addPickedToPrefs() {
  if (!S.mapSel.length) return;
  const vals = S.mapSel.map((x) => x.name);
  let at = S.prefs.findIndex((p) => p.mode === "any");
  if (at < 0) at = S.prefs.length;
  S.prefs.splice(at, 0, { mode: "names", values: vals });
  S.mapSel = [];
  renderPrefs();
  saveConfig();
  fetchLayout();
  renderSeatMap();
  toast(`已加入 ${vals.length} 个座位（第 ${at + 1} 项）`, "ok");
}

// ---------------------------------------------------------------- 偏好

function normalizePrefs(p) {
  if (!Array.isArray(p)) return [];
  const out = [];
  for (const x of p) {
    if (!x || !x.mode) continue;
    if (x.mode === "names") {
      const vals = (Array.isArray(x.values) ? x.values : [x.values])
        .map((v) => String(v).trim()).filter(Boolean);
      if (vals.length) out.push({ mode: "names", values: vals });
    } else if (x.mode === "regex" && x.pattern) {
      out.push({ mode: "regex", pattern: String(x.pattern) });
    } else if (x.mode === "any") {
      out.push({ mode: "any" });
    }
  }
  return out;
}

function renderPrefs() {
  const list = $("#prefList");
  list.innerHTML = "";
  S.prefs.forEach((p, i) => {
    const li = document.createElement("li");
    li.className = "pref-item";
    const badge = p.mode === "names" ? "指定" : p.mode === "regex" ? "区域" : "任意";
    const text = p.mode === "names" ? p.values.join("、")
      : p.mode === "regex" ? p.pattern : "任意座位";
    li.innerHTML = `
      <span class="pref-index">${i + 1}</span>
      <span class="pref-badge ${p.mode}">${badge}</span>
      <span class="pref-body">${esc(text)}</span>
      <span class="pref-actions">
        <button class="mini-btn" data-act="up" data-i="${i}" ${i === 0 ? "disabled" : ""} title="上移">↑</button>
        <button class="mini-btn" data-act="down" data-i="${i}" ${i === S.prefs.length - 1 ? "disabled" : ""} title="下移">↓</button>
        <button class="mini-btn del" data-act="del" data-i="${i}" title="删除">×</button>
      </span>`;
    list.appendChild(li);
  });
  $("#prefEmpty").classList.toggle("hidden", S.prefs.length > 0);
}

function openPrefModal() {
  S.prefMode = "names";
  $("#prefInput").value = "";
  syncPrefModal();
  $("#prefBackdrop").classList.remove("hidden");
  setTimeout(() => $("#prefInput").focus(), 50);
}

function syncPrefModal() {
  document.querySelectorAll("#prefModeSeg button").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === S.prefMode);
  });
  const any = S.prefMode === "any";
  $("#prefInputWrap").classList.toggle("hidden", any);
  if (S.prefMode === "names") {
    $("#prefInputLabel").textContent = "座位名称";
    $("#prefInput").placeholder = "例如：A区-012, A区-013";
    $("#prefHint").textContent = "与座位图上的名称一致；多个用逗号分隔。";
  } else if (S.prefMode === "regex") {
    $("#prefInputLabel").textContent = "区域匹配规则（正则）";
    $("#prefInput").placeholder = "例如：^A区-";
    $("#prefHint").textContent = "对座位名称做正则匹配，^A区- 表示 A 区所有座位。";
  }
}

function savePrefModal() {
  const mode = S.prefMode;
  if (mode === "any") {
    S.prefs.push({ mode: "any" });
  } else if (mode === "names") {
    const vals = $("#prefInput").value.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
    if (!vals.length) return toast("请输入座位名称", "warn");
    S.prefs.push({ mode: "names", values: vals });
  } else {
    const pat = $("#prefInput").value.trim();
    if (!pat) return toast("请输入匹配规则", "warn");
    try { new RegExp(pat); } catch (e) { return toast("正则表达式无效", "error"); }
    S.prefs.push({ mode: "regex", pattern: pat });
  }
  $("#prefBackdrop").classList.add("hidden");
  renderPrefs();
  saveConfig();
  fetchLayout();
}

// ---------------------------------------------------------------- 保存 / 启动

let saveTimer = null;
function saveConfig() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(async () => {
    const lib = currentLib();
    try {
      const r = await api("/api/config", {
        seat_preferences: S.prefs,
        trigger_time: $("#timeInput").value || "07:00:00",
        advance_ms: Number($("#advanceInput").value) || 120,
        max_attempts: Number($("#attemptsInput").value) || 8,
        lib_id: S.selectedLibId || 0,
        lib_type: lib ? lib.lib_type : Number(S.cfg?.lib_type || 0),
      });
      S.cfg = r.config;
    } catch (e) { /* 静默 */ }
  }, 400);
}

async function start(now) {
  const lib = currentLib();
  if (!lib) return toast("请先选择场馆，必要时点「刷新场馆」", "warn");
  if (!S.prefs.length) return toast("请至少添加一个座位偏好", "warn");
  if (!S.hasCookie) return toast("缺少 cookie.txt，请先抓包写入", "error");
  const payload = {
    time: $("#timeInput").value || "07:00:00",
    now: !!now,
    lib_id: lib.lib_id,
    lib_type: lib.lib_type,
    advance_ms: Number($("#advanceInput").value) || 120,
    max_attempts: Number($("#attemptsInput").value) || 8,
    prefetch_seconds: Number(S.cfg?.prefetch_seconds ?? 90),
    seat_preferences: S.prefs,
  };
  try {
    await api("/api/start", payload);
    toast(now ? "已开始抢座" : "已开始等待", "ok");
    S.lastPhase = "checking";
  } catch (e) {
    toast(e.message, "error");
  }
}

async function stop() {
  try {
    await api("/api/stop", {});
    toast("已发送停止请求", "warn");
  } catch (e) {
    toast(e.message, "error");
  }
}

// ---------------------------------------------------------------- 结果 / 历史 / 日志

function renderResult(res) {
  const card = $("#resultCard");
  if (!res) { card.classList.add("hidden"); S.resultKey = ""; return; }
  const key = `${res.at}|${res.ok}|${res.message}|${res.seat}`;
  if (key === S.resultKey) return;
  S.resultKey = key;
  card.classList.remove("hidden");
  card.classList.toggle("bad", !res.ok);
  $("#resultIcon").textContent = res.ok ? "✓" : "!";
  $("#resultTitle").textContent = res.ok ? "抢座成功"
    : res.reason === "stopped" ? "已停止"
    : res.reason === "captcha" ? "需要验证码"
    : res.reason === "cookie" ? "登录已失效"
    : res.reason === "error" ? "出错了"
    : "未抢到";
  $("#resultTime").textContent = res.at || "";
  $("#resultSeat").textContent = res.seat || (res.reason === "no_seat" ? "无可用座位" : "—");
  $("#resultMsg").textContent = res.message || "";
}

function renderHistory(list) {
  const key = JSON.stringify(list.slice(0, 6).map((x) => [x.time, x.ok, x.seat, x.message]));
  if (key === S.historyKey) return;
  S.historyKey = key;
  const ul = $("#historyList");
  ul.innerHTML = list.slice(0, 6).map((x) => `
    <li>
      <span class="h-dot ${x.ok ? "ok" : ""}"></span>
      <span class="h-seat">${esc(x.seat || (x.ok ? "成功" : "失败"))}</span>
      <span class="muted">${esc(x.ok ? "已预约" : x.message || "")}</span>
      <span class="h-time">${esc(x.time)}</span>
    </li>`).join("");
  $("#historyEmpty").classList.toggle("hidden", list.length > 0);
}

function appendLogs(items) {
  if (!items.length) return;
  const box = $("#logs");
  const nearBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  for (const it of items) {
    if (it.seq !== undefined) {
      if (it.seq <= S.logSeq) continue;
      S.logSeq = it.seq;
    }
    const div = document.createElement("div");
    let lv = it.level || "info";
    if (lv === "critical") lv = "error";
    div.className = "ln " + lv;
    div.innerHTML = `<span class="t">${esc(it.t)}</span>${esc(it.msg)}`;
    box.appendChild(div);
  }
  while (box.children.length > 400) box.removeChild(box.firstChild);
  if (nearBottom) box.scrollTop = box.scrollHeight;
}

// ---------------------------------------------------------------- 设置

function openSettings() {
  $("#pushToken").value = S.cfg?.pushplus_token || "";
  $("#wecomHook").value = S.cfg?.wecom_webhook || "";
  $("#settingsBackdrop").classList.remove("hidden");
}

async function saveSettings() {
  try {
    const r = await api("/api/config", {
      pushplus_token: $("#pushToken").value.trim(),
      wecom_webhook: $("#wecomHook").value.trim(),
    });
    S.cfg = r.config;
    $("#settingsBackdrop").classList.add("hidden");
    toast("设置已保存", "ok");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function testPush() {
  try {
    const r = await api("/api/config", {
      pushplus_token: $("#pushToken").value.trim(),
      wecom_webhook: $("#wecomHook").value.trim(),
    });
    S.cfg = r.config;
    await api("/api/push/test", {});
    toast("已发送测试推送，请查看微信", "ok");
  } catch (e) {
    toast(e.message, "error");
  }
}

let quitArmed = false;
let quitTimer = null;

function bindQuit() {
  const btn = $("#btnQuit");
  btn.addEventListener("click", async () => {
    if (!quitArmed) {
      quitArmed = true;
      btn.classList.add("armed");
      btn.textContent = "再点一次确认退出";
      clearTimeout(quitTimer);
      quitTimer = setTimeout(() => {
        quitArmed = false;
        btn.classList.remove("armed");
        btn.textContent = "退出程序";
      }, 3000);
      return;
    }
    clearTimeout(quitTimer);
    btn.disabled = true;
    btn.textContent = "正在退出…";
    try {
      await api("/api/quit", {});
      document.body.innerHTML = '<div class="bye">LibSeat 已退出，可以关闭此页面。</div>';
    } catch (e) {
      btn.disabled = false;
      btn.textContent = "退出程序";
      quitArmed = false;
      btn.classList.remove("armed");
      toast("退出失败：" + e.message, "error");
    }
  });
}

// ---------------------------------------------------------------- 事件

function bindEvents() {
  $("#loginPill").addEventListener("click", () => checkLogin(false));
  $("#btnSettings").addEventListener("click", openSettings);
  $("#btnDismissBanner").addEventListener("click", () => {
    S.dismissedBanner = true;
    $("#cookieBanner").classList.add("hidden");
  });

  $("#btnRefreshLibs").addEventListener("click", () => {
    refreshLibs().catch((e) => toast(e.message, "error"));
  });
  $("#libSelect").addEventListener("change", (e) => {
    S.selectedLibId = Number(e.target.value) || 0;
    S.mapSel = [];
    saveConfig();
    fetchLayout();
    fetchSeatMap(true);
  });

  $("#seatMap").addEventListener("click", onMapClick);
  $("#btnAddPicked").addEventListener("click", addPickedToPrefs);
  $("#btnClearPicked").addEventListener("click", () => {
    S.mapSel = [];
    if (S.map) renderSeatMap(); else updatePickedBar();
  });
  $("#btnRefreshMap").addEventListener("click", () => fetchSeatMap(false));

  $("#btnStart").addEventListener("click", () => start(false));
  $("#btnNow").addEventListener("click", () => start(true));
  $("#btnStop").addEventListener("click", stop);

  $("#btnAddPref").addEventListener("click", openPrefModal);
  $("#btnCancelPref").addEventListener("click", () => $("#prefBackdrop").classList.add("hidden"));
  $("#btnSavePref").addEventListener("click", savePrefModal);

  document.querySelectorAll("#prefModeSeg button").forEach((b) => {
    b.addEventListener("click", () => {
      S.prefMode = b.dataset.mode;
      syncPrefModal();
    });
  });

  $("#prefList").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-act]");
    if (!btn) return;
    const i = Number(btn.dataset.i);
    const act = btn.dataset.act;
    if (act === "up" && i > 0) [S.prefs[i - 1], S.prefs[i]] = [S.prefs[i], S.prefs[i - 1]];
    else if (act === "down" && i < S.prefs.length - 1) [S.prefs[i + 1], S.prefs[i]] = [S.prefs[i], S.prefs[i + 1]];
    else if (act === "del") S.prefs.splice(i, 1);
    renderPrefs();
    saveConfig();
    fetchLayout();
  });

  ["#timeInput", "#advanceInput", "#attemptsInput"].forEach((sel) => {
    $(sel).addEventListener("change", saveConfig);
  });

  $("#btnClearLogs").addEventListener("click", () => { $("#logs").innerHTML = ""; });

  $("#btnCancelSettings").addEventListener("click", () => $("#settingsBackdrop").classList.add("hidden"));
  $("#btnSaveSettings").addEventListener("click", saveSettings);
  $("#btnTestPush").addEventListener("click", testPush);
  $("#btnCheckLogin").addEventListener("click", () => checkLogin(false));
  bindQuit();

  // 点击遮罩关闭弹窗
  [["#prefBackdrop", "#btnCancelPref"], ["#settingsBackdrop", "#btnCancelSettings"]].forEach(([bd]) => {
    $(bd).addEventListener("click", (e) => {
      if (e.target === $(bd)) $(bd).classList.add("hidden");
    });
  });
}

boot();
