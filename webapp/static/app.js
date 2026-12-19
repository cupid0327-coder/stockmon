/* STOCKMON front-end — vanilla JS, no dependencies.
   Lucide icons vendored in icons.js (window.LUCIDE). No emoji anywhere. */
"use strict";

/* ---------------- icons ---------------- */
const ICON_NS = 'xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"';
function iconSvg(name) {
  // 兜底用确实在 icons.js 里的图标：名字拼错时显示一个警告三角，而不是一个空 svg
  return `<svg ${ICON_NS}>${(window.LUCIDE && (window.LUCIDE[name] || window.LUCIDE["alert-triangle"])) || ""}</svg>`;
}
function hydrateIcons(root) {
  (root || document).querySelectorAll("[data-icon]").forEach(el => {
    if (!el.firstElementChild) el.innerHTML = iconSvg(el.dataset.icon);
  });
}

/* ---------------- utils ---------------- */
const $ = (sel, root) => (root || document).querySelector(sel);
const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
const esc = s => String(s ?? "").replace(/[&<>"']/g,
  c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const REDUCED = matchMedia("(prefers-reduced-motion: reduce)").matches;
const FINE = matchMedia("(pointer: fine)").matches;

function fmtPrice(v) {
  if (v == null || isNaN(v)) return "--";
  return Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtSigned(v, digits = 2) {
  if (v == null || isNaN(v)) return "--";
  const n = Number(v);
  const s = n.toFixed(digits);
  /* 四舍五入后为 0 的极小值不显示成 -0.00% */
  if (parseFloat(s) === 0) return (0).toFixed(digits) + "%";
  return (n > 0 ? "+" : "") + s + "%";
}
function chgClass(v) { return v == null || isNaN(v) || Number(v) === 0 ? "flat" : (Number(v) > 0 ? "up" : "down"); }
function fmtMoney(v, digits = 2, cur = "¥") {
  if (v == null || isNaN(v)) return "--";
  const n = Number(v);
  const s = Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  return (n > 0 ? "+" : n < 0 ? "-" : "") + cur + s;
}
function fmtMoneyPlain(v, digits = 2, cur = "¥") {
  if (v == null || isNaN(v)) return "--";
  return cur + Number(v).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}
function holdCur(market) { return String(market || "").startsWith("us_") ? "$" : "¥"; }
function fmtShares(v) {
  if (v == null || isNaN(v)) return "--";
  const n = Number(v);
  return n.toLocaleString("en-US", { maximumFractionDigits: 2 });
}
function fmtTime(ts) {
  if (!ts) return "--";
  const d = new Date(ts);
  if (isNaN(d)) return ts;
  const p = n => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function toast(msg, isErr) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.toggle("err", !!isErr);
  el.hidden = false;
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.hidden = true; }, 2600);
}

/* ---------------- 输入保护 ----------------
   60s 自动刷新 / 手动刷新会重渲染面板，不能冲掉用户正在编辑或改过未保存的内容：
   - input/textarea/select 一有输入就打 data-dirty，渲染时只写「干净」的字段
     （setValIfClean），保存成功后才清标记；
   - 整块重建的列表（复盘持仓、自选）在重建前后快照 / 还原展开的编辑表单
     （输入值 + 焦点 + 光标）；
   - 输入法组字期间跳过整轮刷新（重建 DOM 会打断组字）。 */
let imeComposing = false;
document.addEventListener("compositionstart", () => { imeComposing = true; });
document.addEventListener("compositionend", () => { imeComposing = false; });
document.addEventListener("input", e => {
  const t = e.target;
  if (t && t.matches && t.matches("input, textarea, select")) t.dataset.dirty = "1";
});
function setValIfClean(el, v) {
  if (!el || el.dataset.dirty) return;
  const s = String(v);
  if (el.value !== s) el.value = s;
}
function clearDirty(root) {
  $$("input, textarea, select", root).forEach(el => { delete el.dataset.dirty; });
}
/* 记下列表里展开的编辑表单：keyOf(form) → { vals, focus, sel } */
function snapshotForms(listSel, formSel, keyOf) {
  const out = {};
  $$(listSel + " " + formSel).forEach(f => {
    if (f.hidden) return;
    const vals = {};
    $$("input, textarea, select", f).forEach(el => { vals[el.name] = el.value; });
    const a = document.activeElement;
    const hasFocus = !!(a && f.contains(a));
    let sel = null;
    if (hasFocus) {
      /* type=number 的输入框读取 selectionStart 会抛错 */
      try { sel = [a.selectionStart, a.selectionEnd]; } catch (_) { sel = null; }
    }
    out[keyOf(f)] = { vals, focus: hasFocus ? a.name : "", sel };
  });
  return out;
}
function restoreForms(listSel, formSel, snap, keyOf) {
  Object.keys(snap).forEach(k => {
    const f = $$(listSel + " " + formSel).find(x => keyOf(x) === k);
    if (!f) return;
    const st = snap[k];
    f.hidden = false;
    $$("input, textarea, select", f).forEach(el => {
      if (el.name in st.vals && el.value !== st.vals[el.name]) el.value = st.vals[el.name];
    });
    if (st.focus) {
      const el = f.querySelector('[name="' + st.focus + '"]');
      if (el) {
        el.focus();
        if (st.sel) { try { el.setSelectionRange(st.sel[0], st.sel[1]); } catch (_) { /* number 输入框 */ } }
      }
    }
  });
}

/* FastAPI 校验失败时 detail 是 [{loc,msg,...}]：直接塞进 Error 会显示
   [object Object]，这里统一抽成一句人话 */
function detailMsg(data, status) {
  const d = data && data.detail;
  if (typeof d === "string" && d) return d;
  if (Array.isArray(d) && d.length) {
    const first = d[0] || {};
    if (first.msg) {
      const loc = (first.loc || []).filter(x => x !== "body").join(".");
      return loc ? `${loc}: ${first.msg}` : String(first.msg);
    }
    if (first.detail) return String(first.detail);
  }
  return `HTTP ${status}`;
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    credentials: "same-origin",
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  let data = {};
  try { data = await res.json(); } catch (_) { /* empty */ }
  if (!res.ok) {
    const err = new Error(detailMsg(data, res.status));
    err.status = res.status;
    /* 会话过期/被吊销：回到登录页并说明原因，而不是让每个面板静默失败
       （me 在 showAuth 里清空：并发多个 401 只提示一次） */
    if (res.status === 401 && me) {
      toast("会话已过期，请重新登录", true);
      showAuth();
    }
    throw err;
  }
  return data;
}

/* == formtools == */
/* 「再点一次确认」与持仓表单的小工具（供 tests/frontend 抽取测试：除 iconSvg /
   toast 两个注入项外不依赖其他全局） */
/* 「再点一次确认」：第一次点进入待确认态（按钮换成待确认样式，2.6s 后自动恢复），
   再点一次才真正执行。删除类操作统一走这里。 */
function armConfirm(btn, arm, idle, action) {
  if (btn.classList.contains("arm")) { action(); return; }
  btn.classList.add("arm");
  arm();
  setTimeout(() => {
    if (!btn.isConnected) return;
    btn.classList.remove("arm");
    idle();
  }, 2600);
}
const ICON_CHECK = `<span class="ic">${iconSvg("check")}</span>`;
const ICON_TRASH = `<span class="ic">${iconSvg("trash-2")}</span>`;
/* 图标按钮的待确认态：垃圾桶 → ✓；warnMsg 在第一次点击时提示（比如会连带删除什么） */
function armIcon(btn, warnMsg, action) {
  armConfirm(btn,
    () => { btn.innerHTML = ICON_CHECK; if (warnMsg) toast(warnMsg, true); },
    () => { btn.innerHTML = ICON_TRASH; },
    action);
}
/* 表单字段取数字：空串 → null */
const formNum = (fd, k) => { const v = String(fd.get(k) || "").trim(); return v === "" ? null : Number(v); };
/* 输入框 / 字符串 / 数字 → 数字或 null（表单原值统一成这个口径再比较） */
function numOrNull(v) {
  const s = String(v ?? "").trim();
  return s === "" ? null : Number(s);
}
/* PATCH 持仓时止损 / 止盈「没改动就不传」：后端把「没传」理解为没动（改成本价时
   自动生成的止损 / 止盈跟随重算），「传了」理解为手工改过或显式清空。表单以前
   总是全量提交原值，后端分不出来，跟随重算在界面上从未生效。 */
function withStopTakeIfChanged(body, form, orig) {
  for (const k of ["stop_loss", "take_profit"]) {
    const v = numOrNull(form.querySelector('[name="' + k + '"]').value);
    if (v !== (orig[k] ?? null)) body[k] = v;
  }
  return body;
}
const warn = e => toast(e.message, true);
/* 这次点击是不是落在按钮里（给「点行打开详情」这类行级处理器用）。必须看
   composedPath 而不是 e.target.closest("button")：按钮自己的处理器可能已经就地换掉了
   内容（armIcon 换图标），事件冒泡到行上时 e.target 已脱离文档，closest 找不到按钮，
   整次点击会被当成点了行——点一下删除图标就跳进详情页，就是这么来的 */
const inButton = e => e.composedPath().some(n => n.tagName === "BUTTON");
/* == /formtools == */

/* ---------------- canvas backdrop ----------------
   详情页画当前标的自己的走势；其余时候画自选标的的真实 90 日走势叠加（警戒时泛红），
   没有数据就退回 ambient 模式（装饰性年线场）。画哪种只看数据在不在
   （detailSeries 只在详情页且日K已加载时非空），不另设模式变量。 */
let backdropSeries = null;   // [{code, name, ret, series[0..1]}]
let alertMode = false;
let detailSeries = null, detailAlert = false, detailRet = 0;
let chartState = null, lastDetailPrice = null;

function startBackdrop() {
  const cv = $("#bg");
  const ctx = cv.getContext("2d");
  let W, H, dpr;
  let px = 0, py = 0, tx = 0, ty = 0;

  function resize() {
    dpr = Math.min(devicePixelRatio || 1, 2);
    W = innerWidth; H = innerHeight;
    cv.width = W * dpr; cv.height = H * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  function grid() {
    ctx.strokeStyle = "rgba(234,231,224,.045)";
    ctx.lineWidth = 1;
    const step = Math.max(90, Math.min(150, W / 12));
    ctx.beginPath();
    for (let x = (px * .4) % step; x < W; x += step) { ctx.moveTo(x, 0); ctx.lineTo(x, H); }
    for (let y = (py * .4) % step; y < H; y += step) { ctx.moveTo(0, y); ctx.lineTo(W, y); }
    ctx.stroke();
  }
  function drawData(t) {
    const src = backdropSeries || [];
    const n = Math.min(src.length, 8);
    const bandH = (H - 140) / Math.max(1, n);
    for (let i = 0; i < n; i++) {
      const s = src[i];
      const arr = s.series;
      const top = 70 + i * bandH;
      const sway = Math.sin(t * .0004 + i * 1.4) * 5;
      let color;
      if (alertMode) color = "rgba(255,64,52,.30)";
      else if (s.ret >= 0) color = "rgba(255,84,73,.17)";
      else color = "rgba(46,194,126,.15)";
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.1;
      ctx.beginPath();
      for (let x = -10; x <= W + 10; x += 7) {
        const u = Math.min(.9999, Math.max(0, x / W));
        const v = arr[Math.floor(u * (arr.length - 1))];
        const y = top + bandH * (1 - v) + sway + py * (.4 + i * .08);
        x <= -10 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
  }
  function drawAmbient(t) {
    const palette = ["rgba(234,231,224,.10)", "rgba(255,84,73,.13)", "rgba(46,194,126,.10)",
                     "rgba(234,231,224,.07)", "rgba(255,178,36,.08)"];
    for (let i = 0; i < 5; i++) {
      const amp = 40 + i * 26, speed = .00006 + i * .00004, phase = i * 1.7;
      const yBase = .22 + i * .16;
      ctx.strokeStyle = alertMode ? "rgba(255,64,52,.22)" : palette[i];
      ctx.lineWidth = i === 0 ? 1.4 : 1;
      ctx.beginPath();
      for (let x = -20; x <= W + 20; x += 14) {
        const u = x / W;
        const y = H * yBase + py * (.5 + yBase)
          + Math.sin(u * 6.3 + phase + t * speed) * amp
          + Math.sin(u * 17.3 - t * speed * 1.7 + phase) * amp * .3;
        x === -20 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
  }
  function drawDetail(t) {
    const arr = detailSeries || [];
    if (!arr.length) return;
    const sway = Math.sin(t * .0004) * 6;
    let color;
    if (detailAlert || alertMode) color = "rgba(255,64,52,.28)";
    else if (detailRet >= 0) color = "rgba(255,84,73,.16)";
    else color = "rgba(46,194,126,.14)";
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.3;
    ctx.beginPath();
    for (let x = -10; x <= W + 10; x += 6) {
      const u = Math.min(.9999, Math.max(0, x / W));
      const v = arr[Math.floor(u * (arr.length - 1))];
      const y = H * .55 - (v - .5) * H * .42 + sway + py * .5;
      x <= -10 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
    }
    ctx.stroke();
  }
  function draw(t) {
    ctx.clearRect(0, 0, W, H);
    px += (tx - px) * .05; py += (ty - py) * .05;
    grid();
    if (detailSeries) drawDetail(t);
    else if (backdropSeries && backdropSeries.length) drawData(t);
    else drawAmbient(t);
  }
  let raf, running = true;
  function loop(t) { draw(t); raf = requestAnimationFrame(loop); }
  resize();
  if (REDUCED) { draw(0); }
  else { raf = requestAnimationFrame(loop); }
  addEventListener("resize", () => { resize(); if (REDUCED) draw(0); });
  if (FINE && !REDUCED) {
    addEventListener("pointermove", e => {
      tx = (e.clientX / innerWidth - .5) * 24;
      ty = (e.clientY / innerHeight - .5) * 24;
    });
  }
  document.addEventListener("visibilitychange", () => {
    if (REDUCED) return;
    if (document.hidden) { cancelAnimationFrame(raf); running = false; }
    else if (!running) { running = true; raf = requestAnimationFrame(loop); }
  });
}

let backdropAt = 0;
async function loadBackdrop() {
  if (!me) return;
  const now = Date.now();
  if (backdropSeries && now - backdropAt < 300000) return;
  try {
    const r = await api("/api/backdrop");
    backdropAt = now;
    backdropSeries = (r.series && r.series.length) ? r.series : null;
  } catch (_) { /* keep ambient mode */ }
}

function applyAlertMode(dash) {
  const eff = Object.values(dash.groups || {}).flat()
    .filter(i => i.enabled && i.status === "effective").length;
  alertMode = eff > 0;
  document.body.classList.toggle("alert-mode", alertMode);
}

/* ---------------- motion helpers ---------------- */
function magnetic(sel) {
  if (!FINE || REDUCED) return;
  $$(sel).forEach(el => {
    if (el.dataset.magnetized) return;   /* 每次渲染都会调用：不标记会无界累积监听器 */
    el.dataset.magnetized = "1";
    el.addEventListener("pointermove", e => {
      const r = el.getBoundingClientRect();
      const dx = e.clientX - (r.left + r.width / 2);
      const dy = e.clientY - (r.top + r.height / 2);
      el.style.transform = `translate(${dx * .18}px, ${dy * .28}px)`;
    });
    el.addEventListener("pointerleave", () => { el.style.transform = ""; });
  });
}
/* 数字滚动：与 fmtPrice 同口径保留千分位（≥1000 的价格不能变成 3500.12） */
function fmtNum(v, digits) {
  return Number(v).toLocaleString("en-US",
    { minimumFractionDigits: digits, maximumFractionDigits: digits });
}
function countUp(el, to, digits, suffix) {
  const from = parseFloat(el.dataset.v || "0") || 0;
  const target = parseFloat(to);
  el.dataset.v = isNaN(target) ? "" : target;
  /* 同一元素可能连续触发（15s 行情刷新）：先停上一轮，避免两个动画循环互相覆盖闪烁 */
  if (el._raf) cancelAnimationFrame(el._raf);
  if (REDUCED || isNaN(target) || from === target) {
    el.textContent = isNaN(target) ? "--" : fmtNum(target, digits) + (suffix || "");
    return;
  }
  const t0 = performance.now(), dur = 760;
  const c1 = 1.70158, c3 = c1 + 1;   /* easeOutBack：轻微过冲回弹 */
  function frame(t) {
    const p = Math.min(1, (t - t0) / dur);
    const e = 1 + c3 * Math.pow(p - 1, 3) + c1 * Math.pow(p - 1, 2);
    el.textContent = fmtNum(from + (target - from) * e, digits) + (suffix || "");
    if (p < 1) el._raf = requestAnimationFrame(frame);
    else { el._raf = 0; el.textContent = fmtNum(target, digits) + (suffix || ""); }
  }
  el._raf = requestAnimationFrame(frame);
}
function switchView(fromEl, toEl) {
  const apply = () => {
    if (fromEl) fromEl.classList.remove("is-active");
    toEl.classList.add("is-active");
  };
  if (document.startViewTransition && !REDUCED) {
    const t = document.startViewTransition(apply);
    /* 连续切换 / 页面隐藏会让过渡 promise 以 InvalidStateError 拒绝，
       但类名已由回调应用，忽略即可（否则控制台满是未处理拒绝） */
    t.ready.catch(() => {});
    t.finished.catch(() => {});
  } else apply();
}

/* ---------------- auth ---------------- */
let me = null;
function showAuth() {
  $("#view-auth").hidden = false;
  $("#view-app").hidden = true;
  $("#auth-error").hidden = true;
  $("#pw-dialog").hidden = true;
  $$(".admin-only").forEach(el => { el.hidden = true; });
  positionTabInk();
  /* 跨用户状态必须全部复位：否则换账号登录会看到上一位的迷你分时、
     行情与图表缓存（me 也在这里清，供 401 拦截直接调用） */
  me = null;
  /* 递增各加载序号：登出时还在路上的响应到达后全部作废——否则它会回填
     dashCache，下一位登录就跳过首屏快照、看到上一位的数据 */
  dashLoadSeq++; detailSeq++; reviewSeq++; etfFlowSeq++; etfHistSeq++;
  mlHistSeq++; pnlHistSeq++;
  detailSeries = null;
  detailItem = null;
  detailStatus = null;
  lastDetailPrice = null;
  backdropSeries = null;
  backdropAt = 0;
  alertMode = false;
  document.body.classList.remove("alert-mode");
  liveQuotes = {};
  dashCache = null;
  chartState = null;
  intradayState = null;
  priceMemo = {};
  seenIids = null;
  dashSel = null;
  reviewState = null;
  reviewDate = "";
  etfPinnedDate = "";
  pnlHistData = null;
  pnlOpen.clear();
  holdDefaults = { stop_loss_pct: 8, take_profit_pct: 15 };
  prevNav = "dashboard";
  currentNav = "dashboard";
  clearUserDom();
  syncRunOnce();
}
/* 清掉所有带用户内容的 DOM：boot() 只给看板重画骨架，其余面板在数据
   到达前会一直露着上一位用户的内容 */
function clearUserDom() {
  const empty = ["#wl-list", "#admin-list", "#dash-groups", "#ticker-track",
    "#timeline", "#term", "#rv-holdings", "#rv-hold-pnl", "#rv-suggest",
    "#rv-history", "#rv-pnl-hist", "#rv-ml-list", "#rv-ml-bydate",
    "#rv-etf-summary", "#rv-etf-timeline", "#rv-etf-table", "#rv-etf-hist",
    "#rv-etf-bycode", "#rv-etf-notes", "#rv-notes"];
  empty.forEach(s => { const el = $(s); if (el) el.innerHTML = ""; });
  const blank = ["#rv-plan-summary", "#rv-plan-watch", "#rv-plan-if",
    "#rv-def-sl", "#rv-def-tp", "#add-code", "#mail-form", "#rv-hold-form"];
  blank.forEach(s => { const el = $(s); if (!el) return; el.reset ? el.reset() : (el.value = ""); });
  $$("#panel-review [data-note]").forEach(el => { el.value = ""; });
  $$("#view-app input, #view-app textarea, #view-app select").forEach(el => { delete el.dataset.dirty; });
  ["#rv-asof", "#rv-ml-meta", "#rv-etf-meta", "#rv-etf-hist-meta", "#hero-meta-text"].forEach(s => {
    const el = $(s); if (el) el.textContent = "";
  });
  ["#rv-date-note", "#rv-hold-date-note", "#mail-msg", "#rv-plan-msg", "#rv-hold-msg",
    "#rv-def-msg", "#add-result", "#ticker", "#rv-date-today"].forEach(s => {
    const el = $(s); if (el) el.hidden = true;
  });
  clearDetailDom();
}
function clearDetailDom() {
  ["#d-name", "#d-code", "#d-meta", "#d-price", "#d-chg", "#d-dist",
    "#d-chart-cap", "#d-intraday-cap"].forEach(s => {
    const el = $(s); if (el) el.textContent = "";
  });
  ["#d-badges", "#d-stats-info", "#d-stats-lt", "#d-st-stats", "#d-timeline"].forEach(s => {
    const el = $(s); if (el) el.innerHTML = "";
  });
  clearCanvas($("#d-chart"));
  clearCanvas($("#d-intraday"));
}
function showApp() {
  $("#view-auth").hidden = true;
  $("#view-app").hidden = false;
}
function positionTabInk() {
  const active = $(".auth-tab.is-active");
  const ink = $(".tab-ink");
  if (active && ink) {
    ink.style.left = active.offsetLeft + "px";
    ink.style.width = active.offsetWidth + "px";
  }
}

let authMode = "login";
function initAuth() {
  $$(".auth-tab").forEach(btn => btn.addEventListener("click", () => {
    if (btn.dataset.auth === authMode) return;
    authMode = btn.dataset.auth;
    $$(".auth-tab").forEach(b => b.classList.toggle("is-active", b === btn));
    positionTabInk();
    $("#auth-submit-label").textContent = authMode === "login" ? "进入系统" : "创建账号";
    $("#auth-error").hidden = true;
  }));
  $("#auth-form").addEventListener("submit", async e => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const body = { username: (fd.get("username") || "").trim(), password: fd.get("password") || "" };
    const errEl = $("#auth-error");
    errEl.hidden = true;
    const submit = $("#auth-submit");
    submit.disabled = true;
    try {
      const r = await api(authMode === "login" ? "/api/login" : "/api/register",
                          { method: "POST", body });
      if (r.pending) {
        // 先切回登录页签（页签处理会清掉提示区），再显示「等待审核」说明——
        // 原顺序是先显示再切页签，说明被立刻隐藏，只剩 toast
        $$(".auth-tab")[0].click();
        errEl.textContent = r.message || "注册成功，等待管理员审核";
        errEl.classList.add("info");
        errEl.hidden = false;
        toast("注册成功，等待管理员审核");
        $('input[name="username"]', e.target).value = r.username || body.username;
        return;
      }
      errEl.classList.remove("info");
      await boot();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("info");
      errEl.hidden = false;
    } finally {
      submit.disabled = false;
    }
  });
  addEventListener("resize", positionTabInk);
}

/* ---------------- labels ---------------- */
const MARKETS = {
  cn_stock:  { title: "A股", num: "01" },
  cn_etf:    { title: "ETF", num: "02" },
  cn_index:  { title: "A股指数", num: "03" },
  us_stock:  { title: "美股", num: "04" },
  us_index:  { title: "美股指数", num: "05" },
};
const STATUS = {
  above:     { label: "年线上方", cls: "badge-above",
               tip: "收盘价 ≥ 年线 MA250（250 个交易日收盘均价，前复权口径）" },
  pending:   { label: "年线下方 · 待确认", cls: "badge-muted",
               tip: "收盘价跌破年线，但跌破当日未同时满足「量比>1.5 且 周线MACD死叉」，不计入破位天数" },
  effective: { label: "有效破位", cls: "badge-effective",
               tip: "收盘破位已持续 ≥3 个交易日（确认起点需当日量比>1.5 且周线死叉）" },
};
/* 状态词单一出口：兼容 day1..dayN 任意计数，后端词表变化不影响显示 */
function statusMeta(status) {
  if (!status) return null;
  const m = /^day(\d+)$/.exec(String(status));
  if (m) return { label: `破位第 ${m[1]} 天`, cls: "badge-day",
    tip: `收盘跌破年线且当日量比>1.5、周线MACD死叉——连续第 ${m[1]} 个收盘日破位；满 3 天判定为有效破位` };
  return STATUS[status] || null;
}
/* == badge == */
/* 状态徽章的文案 / 样式 / 释义（纯数据，供 tests/frontend 抽取测试）。
   看板行、自选行、详情页共用同一套口径：停用 > 正式收盘状态 > 按现价 vs 年线的
   临时判定（明确标注待收盘确认）> 等待第一次收盘。检测器收盘确认后自动切换为正式状态。 */
function badgeMeta(meta, enabled, price, ma250) {
  if (!enabled) return { label: "已停用", cls: "badge-above", tip: "已停用：不参与监控与收盘确认" };
  if (meta) return meta;
  if (price != null && ma250) {
    return price >= ma250
      ? { label: "年线上方 · 待收盘确认", cls: "badge-above",
          tip: "收盘轮尚未覆盖：按现价与年线的即时对比显示，以每日收盘确认为准" }
      : { label: "年线下方 · 待确认", cls: "badge-muted",
          tip: "现价在年线下方；是否计入破位天数以收盘确认为准" };
  }
  return { label: "等待收盘", cls: "badge-above", tip: "尚无收盘轮数据，等待第一次收盘确认" };
}
/* == /badge == */
/* 待确认缺哪一项确认条件：量比>1.5 / 周线MACD死叉（仅用于 pending 徽章释义） */
function pendingGap(item) {
  if (!item) return "";
  const parts = [];
  if (item.weekly_macd && item.weekly_macd !== "dead_cross") parts.push("周线MACD未死叉");
  const vr = item.volume_ratio;
  if (vr == null) parts.push("当日量比不足 1.5");
  else if (Number(vr) <= 1.5) parts.push(`量比 ${Number(vr).toFixed(2)} < 1.5`);
  return parts.length ? "缺：" + parts.join("、") : "";
}
function statusOrProvisional(status, enabled, price, ma250, extraCls, item) {
  const meta = badgeMeta(statusMeta(status), enabled, price, ma250);
  const tip = enabled && status === "pending" && item
    ? [meta.tip, pendingGap(item)].filter(Boolean).join("；") : meta.tip;
  return `<span class="badge ${meta.cls}${extraCls ? " " + extraCls : ""}"${tip ? ` data-tip="${tip}"` : ""}><span class="dot"></span>${meta.label}</span>`;
}
const SELL = {
  resistance_stall: "放量滞涨",
  top_divergence: "周线顶背离",
  ma10_break: "跌破10日线",
};
const SELL_TIP = {
  resistance_stall: "现价距年线 ±3% 以内或距 60 日高点 3% 以内，且量比>1.5、当日涨幅<+1%——关键位置放量却不涨",
  top_divergence: "收盘创 8 周新高，但周线MACD DIF 低于近 8 周峰值——价格新高而动能未跟",
  ma10_break: "收盘跌破 10 日均线（MA10），且量比>1.5、当日下跌——放量破位下跌",
};
const BUY = {
  recross_confirm: "站回年线3日确认",
  ma250_pullback: "回踩年线缩量企稳",
  breakout_high60: "放量突破60日新高",
};
const BUY_TIP = {
  recross_confirm: "收复年线后连续 3 个收盘日站上年线",
  ma250_pullback: "收盘 ≥ 年线且距其 2% 以内，量比<1.0——缩量回踩不破",
  breakout_high60: "收盘创 60 日新高 + 量比>1.5 + 站上年线——放量突破",
};
function sellBadge(sig) {
  if (!sig || sig === "none") return "";
  return `<span class="badge badge-sell" data-tip="${SELL_TIP[sig] || ""}"><span class="dot"></span>止赢 · ${esc(SELL[sig] || sig)}</span>`;
}
function buyBadge(buy) {
  if (!buy || buy === "none") return "";
  return `<span class="badge badge-buy" data-tip="${BUY_TIP[buy] || ""}"><span class="dot"></span>加仓 · ${esc(BUY[buy] || buy)}</span>`;
}
/* 短线徽章：日线MACD状态 + RSI 区间组合，青色系 */
const ST_TIP = {
  "金叉": "日线MACD DIF > DEA——短线多头状态",
  "死叉": "日线MACD DIF < DEA——短线空头状态",
  "超卖": "RSI(14) < 30——短线超卖区",
  "超买": "RSI(14) > 70——短线超买区",
};
function stTipOf(parts) {
  return parts.map(p => ST_TIP[p]).filter(Boolean).join("；");
}
function stBadge(i) {
  if (!i.enabled) return "";
  const parts = [];
  if (i.st_macd === "golden") parts.push("金叉");
  if (i.st_macd === "dead") parts.push("死叉");
  if (i.st_rsi === "oversold") parts.push("超卖");
  if (i.st_rsi === "overbought") parts.push("超买");
  if (!parts.length) return "";
  return `<span class="badge badge-st" data-tip="${stTipOf(parts)}"><span class="dot"></span>短线 · ${parts.join(" · ")}</span>`;
}
const EVENT_TYPE = t => {
  const map = {
    intraday_warning: "盘中跌破预警", intraday_recross: "盘中站回（记录）",
    close_break_day1: "破位第 1 天", close_break_pending: "跌破年线 · 待确认",
    close_recross_release: "站回年线", effective_break: "有效破位",
    close_take_profit: "止赢信号", close_add_position: "加仓信号",
    st_macd_golden: "短线MACD金叉 · 买", st_macd_dead: "短线MACD死叉 · 卖",
    st_rsi_oversold_in: "RSI进入超卖区 · 买", st_rsi_oversold_out: "RSI离开超卖区 · 回升",
    st_rsi_overbought_in: "RSI进入超买区 · 卖", st_rsi_overbought_out: "RSI离开超买区 · 回落",
    index_intraday_warning: "指数盘中跌破预警", index_intraday_recross: "指数盘中站回（记录）",
    index_close_break_day1: "指数破位第 1 天", index_close_break_pending: "指数跌破年线 · 待确认",
    index_close_recross_release: "指数站回年线", index_effective_break: "指数有效破位",
    us_intraday_warning: "美股盘中跌破预警", us_intraday_recross: "美股盘中站回（记录）",
    us_close_break_day1: "美股破位第 1 天", us_close_break_pending: "美股跌破年线 · 待确认",
    us_close_recross_release: "美股站回年线", us_effective_break: "美股有效破位",
  };
  return map[t] || t;
};
const EVENT_SEV = t => {
  if (/effective|macd_dead|overbought_in/.test(t)) return "sev-danger";
  if (/oversold|golden/.test(t)) return "sev-ok";
  if (/overbought_out/.test(t)) return "sev-warn";
  if (/add_position/.test(t)) return "sev-ok";
  if (/take_profit/.test(t)) return "sev-sell";
  if (/recross|release/.test(t)) return "sev-ok";
  if (/warning|break/.test(t)) return "sev-warn";
  return "";
};

/* ---------------- dashboard ---------------- */
let dashCache = null;
let dashLoadSeq = 0;
let priceMemo = {};   /* iid -> 上一轮显示价：重建 DOM 后不从 0 数起 */
let seenIids = null;  /* 已出现过的 iid：只有新标的才播放入场动画 */
async function loadDashboard() {
  /* 三击式首屏：快照先出、完整数据后台替换、迷你分时最后补画 */
  const seq = ++dashLoadSeq;
  /* 第一击：纯库快照（fast=1，亚百毫秒）——只在首屏打一次；后续刷新
     已有完整数据，再打一次反而会把价格闪回旧值 */
  if (!dashCache) {
    try {
      const fast = await api("/api/dashboard?fast=1");
      if (seq === dashLoadSeq) {
        dashCache = fast;
        renderDashboard(fast);
      }
    } catch (_) { /* 快照失败则直接等完整版 */ }
  }
  /* 第二击：完整数据（实时短线状态 + 开市行情合并）后台到达后替换 */
  try {
    const data = await api("/api/dashboard");
    if (seq !== dashLoadSeq) return;
    dashCache = data;
    renderDashboard(data);
    applyQuotes();
  } catch (_) { /* 保留首屏快照 */ }
  /* 第三击：backdrop/迷你分时到达后只重画小图，不重建 DOM */
  try {
    await loadBackdrop();
    if (seq !== dashLoadSeq) return;
    renderSparks();
  } catch (_) { /* 保持 ambient 背景 */ }
}
function renderDashboard(data) {
  const groups = data.groups || {};
  const all = Object.values(groups).flat();
  const enabled = all.filter(i => i.enabled);

  /* hero */
  const eff = enabled.filter(i => i.status === "effective").length;
  const day = enabled.filter(i => /^day\d$/.test(i.status || "")).length;
  const pend = enabled.filter(i => i.status === "pending").length;
  const hero = $("#hero-title");
  const heroHTML = !all.length
    ? `添加自选<br><span class="t-outline">开始监控</span>`
    : eff ? `<span class="hl-up">${eff}</span> 项<span class="t-outline">有效破位</span>`
    : day ? `<span class="hl-warn">${day}</span> 项<span class="t-outline">破位确认中</span>`
    : pend ? `<span class="hl-mut">${pend}</span> 项<span class="t-outline">待确认</span>`
    : `${enabled.length} 项<span class="t-outline">监控中</span>`;
  if (hero._html !== heroHTML) { hero.innerHTML = heroHTML; hero._html = heroHTML; }

  const lastSnap = all.map(i => i.updated_at).filter(Boolean).sort().pop();
  $("#hero-meta-text").textContent =
    `系统监测中 · 上次收盘快照 ${lastSnap ? fmtTime(lastSnap) : "待首次收盘"}`;
  $("#hero-sub").textContent = !all.length
    ? "前往自选页添加 A 股或美股标的，系统将自动计算年线与周线 MACD"
    : `年线 MA250 + 量比 1.5 + 周线死叉 + 3 日确认 · 共 ${enabled.length} 项启用 / ${all.length} 项`;
  $(".live-dot").classList.toggle("alert", eff > 0);

  /* groups */
  const wrap = $("#dash-groups");
  const seen = seenIids || (seenIids = new Set());
  const sections = [
    { key: "cn_stock", items: groups.cn_stock || [] },
    { key: "cn_etf", items: groups.cn_etf || [] },
    { key: "cn_index", items: groups.cn_index || [] },
    { key: "us_stock", items: groups.us_stock || [] },
    { key: "us_index", items: groups.us_index || [] },
  ];
  wrap.innerHTML = sections.map(sec => {
    if (!sec.items.length) return "";
    const m = MARKETS[sec.key] || { title: "美股", num: "03" };
    return `
    <div class="group" data-filter="${sec.key}">
      <div class="sec-head">
        <span class="sec-num">${m.num}</span>
        <h2 class="sec-title">${m.title}</h2>
        <span class="sec-desc">${sec.items.filter(i => i.enabled).length}/${sec.items.length} 启用</span>
      </div>
      ${sec.items.map(i => itemHTML(i, !seen.has(i.id))).join("")}
    </div>`;
  }).join("") || `
    <div class="empty-state">
      <span class="ic">${iconSvg("radar")}</span><br>
      暂无自选标的<button data-goto="watchlist">前往添加</button>
    </div>`;
  all.forEach(i => seen.add(i.id));
  hydrateIcons(wrap);
  $$("[data-goto]", wrap).forEach(b => b.addEventListener("click",
    () => nav("watchlist")));
  applyDashFilter();
  applyAlertMode(data);
  renderSparks();

  /* ticker */
  const tk = $("#ticker");
  if (all.length) {
    tk.hidden = false;
    const seg = all.map(i =>
      `<span class="tk"><span class="tk-name">${esc(i.name)}</span>` +
      `<span class="tk-price num">${fmtPrice(i.price)}</span>` +
      `<span class="tk-chg num ${chgClass(i.day_change_pct)}">${fmtSigned(i.day_change_pct)}</span></span>` +
      `<span class="tk-sep"></span>`).join("");
    $("#ticker-track").innerHTML = seg + seg;
  } else { tk.hidden = true; }

  animatePrices();
  magnetic(".btn-magnetic");
}
function itemHTML(i, isNew) {
  /* 临时判定与正式 side 字段同口径：收盘确认前按现价 vs MA250 推断 */
  const below = i.side === "below" ||
    (i.status == null && i.price != null && i.ma250 && i.price < i.ma250);
  /* dist 语义：跌破年线（负值）用警示色调 */
  const distColor = i.status === "effective" || /^day/.test(i.status || "")
    ? "up" : (below ? "up" : "");
  const sell = i.enabled && ((i.sell_signal && i.sell_signal !== "none")
    || (i.buy_signal && i.buy_signal !== "none")
    || i.st_note) ? `
    <div class="item-sell">
      ${sellBadge(i.sell_signal)}
      ${buyBadge(i.buy_signal)}
      ${i.sell_note ? `<span class="sell-note">${esc(i.sell_note)}</span>`
        : i.buy_note ? `<span class="sell-note">${esc(i.buy_note)}</span>`
        : i.st_note ? `<span class="sell-note">${esc(i.st_note)}</span>` : ""}
    </div>` : "";
  return `
  <article class="item${isNew ? " enter" : ""}" data-iid="${i.id}" data-code="${esc(i.code)}" data-sina="${esc(i.sina_code || "")}">
    <div class="item-id">
      <span class="item-name">${esc(i.name)}</span>
      <span class="item-code">${esc(i.code)}</span>
      <canvas class="spark" data-code="${esc(i.code)}" width="240" height="52"></canvas>
    </div>
    <div class="item-st">${stBadge(i)}</div>
    <div class="item-price">
      <b class="num" data-price="${i.price ?? ""}" data-v="${priceMemo[i.id] ?? ""}"><span class="item-live" hidden></span>${fmtPrice(i.price)}</b>
      <span class="item-chg ${chgClass(i.day_change_pct)}">${fmtSigned(i.day_change_pct)}</span>
    </div>
    <div class="item-ma">
      <span class="ma-dist num ${distColor}">${fmtSigned(distOf(i))}</span>
      <span class="ma-cap">距年线 · 年线 <span class="num">${fmtPrice(i.ma250)}</span></span>
      <span class="gauge"><i style="left:${Math.max(3, Math.min(97, 50 + (distOf(i) || 0) / 30 * 50)).toFixed(1)}%"></i></span>
    </div>
    <div class="item-status">
      ${statusOrProvisional(i.status, i.enabled, i.price, i.ma250, "", i)}
      ${i.enabled && i.status === "pending" && pendingGap(i)
        ? `<span class="item-gap">${esc(pendingGap(i))}</span>` : ""}
    </div>
    ${sell}
  </article>`;
}
/* dashboard rows carry no dist_pct; derive from price vs ma250 when both exist */
function distOf(i) {
  if (i.dist_pct != null) return i.dist_pct;
  if (i.price != null && i.ma250) return (i.price / i.ma250 - 1) * 100;
  return null;
}

function animatePrices() {
  $$("#dash-groups [data-price]").forEach(el => {
    const v = parseFloat(el.dataset.price);
    if (isNaN(v)) return;
    countUp(el, v, 2);
    const item = el.closest(".item");
    if (item && item.dataset.iid) priceMemo[item.dataset.iid] = v;
  });
}

/* ---------------- dashboard market filter (multi-select toggles) ----------------
   dashSel === null -> 全部；Set -> 只显示选中的市场；点亮的再点一次取消，
   全部取消后自动回到「全部」。 */
let dashSel = null;
function applyDashFilter() {
  $$("#dash-groups .group").forEach(g => {
    g.hidden = !(dashSel === null || dashSel.has(g.dataset.filter));
  });
  $$("#dash-filter .seg-btn").forEach(b => {
    const f = b.dataset.filter;
    b.classList.toggle("is-active",
      f === "all" ? dashSel === null : !!dashSel && dashSel.has(f));
  });
  const anyVisible = $$("#dash-groups .group:not([hidden])").length > 0;
  const anyAtAll = $$("#dash-groups .group").length > 0;
  $("#dash-empty-note").hidden = anyVisible || !anyAtAll;
}

/* 行内迷你走势图：优先当日分时（红涨绿跌相对昨收），无分时回退 90 日日线 */
function renderSparks() {
  if (!backdropSeries) return;
  /* 按 sina_code 匹配：裸 code 不唯一（000001 既是上证指数也是平安银行），
     按 code 建索引会让两行画到同一条曲线 */
  const byKey = {};
  backdropSeries.forEach(s => { byKey[s.sina_code || s.code] = s; });
  $$("#dash-groups .spark").forEach(cv => {
    const row = cv.closest(".item");
    const s = byKey[(row && row.dataset.sina) || cv.dataset.code];
    if (!s) { cv.style.display = "none"; return; }
    cv.style.display = "block";
    const dpr = Math.min(devicePixelRatio || 1, 2);
    const W = 120, H = 26;
    cv.width = W * dpr; cv.height = H * dpr;
    const c = cv.getContext("2d");
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, W, H);
    let arr, base = null, xs;
    const intra = !!(s.intraday && s.intraday.pts && s.intraday.pts.length >= 2);
    if (intra) {
      /* 分时：固定时段轴（右侧留白，随时间向右生长）+ 对称昨收带宽 */
      const ax = sessionAxis(s.market);
      const slots = s.intraday.pts.map(pt => slotOf(pt[0], ax.sess));
      arr = s.intraday.pts.map(pt => pt[1]);
      /* 昨收缺失时退回首点：否则带宽退化成 {-1,1}，曲线会画到画布外 */
      base = s.intraday.preClose != null ? s.intraday.preClose : arr[0];
      xs = (slots[slots.length - 1] - slots[0] < 1)
        ? arr.map((_, i) => i / Math.max(1, arr.length - 1))
        : slots.map(v => v / ax.total);
    } else {
      arr = s.series.slice(-90);
      base = arr[0];
      xs = arr.map((_, i) => i / Math.max(1, arr.length - 1));
    }
    const band = intra ? priceBand(arr, base)
                       : { lo: Math.min(...arr, base), hi: Math.max(...arr, base) };
    const span = (band.hi - band.lo) || 1;
    const xOf = t => 2 + (W - 4) * t;
    const yOf = v => 3 + (H - 6) * (1 - (v - band.lo) / span);
    /* 昨收基准虚线（分时模式；带宽对称 → 恒在正中） */
    if (intra) {
      const by = yOf(base);
      c.setLineDash([2, 3]);
      c.strokeStyle = "rgba(234,231,224,.3)";
      c.beginPath(); c.moveTo(2, by); c.lineTo(W - 2, by); c.stroke();
      c.setLineDash([]);
    }
    const up = base != null ? arr[arr.length - 1] >= base : s.ret >= 0;
    c.strokeStyle = up ? "rgba(255,84,73,.85)" : "rgba(46,194,126,.85)";
    c.lineWidth = 1.2;
    c.beginPath();
    arr.forEach((v, i) => {
      const x = xOf(xs[i]), y = yOf(v);
      i ? c.lineTo(x, y) : c.moveTo(x, y);
    });
    c.stroke();
  });
}

/* 骨架屏：数据到达前占位 */
function renderSkeleton() {
  const item = `<div class="item">
    <div><div class="sk sk-id"></div></div>
    <div class="sk sk-badge"></div>
    <div class="sk sk-num"></div>
    <div class="sk sk-num"></div>
    <div class="sk sk-badge"></div>
  </div>`;
  $("#dash-groups").innerHTML =
    `<div class="group"><div class="sec-head"><span class="sec-num">01</span>` +
    `<h2 class="sec-title">A股</h2></div>${item}${item}${item}</div>`;
}

/* ---------------- timeline ---------------- */
function renderTimeline(el, evs) {
  if (!evs || !evs.length) {
    el.innerHTML = `<li class="tl-empty">暂无事件 —— 检测器会在跌破年线、止赢信号触发等时刻在这里记录</li>`;
    return;
  }
  /* 只有比上一轮首条更新的条目才播放入场：否则每次刷新整列重放 */
  const prevFirst = Number(el.dataset.first || 0);
  el.innerHTML = evs.map(e => `
    <li class="tl-item ${EVENT_SEV(e.event_type)}${Number(e.id) > prevFirst ? " enter" : ""}">
      <span class="tl-dot"></span>
      <div class="tl-top">
        <span class="tl-time">${esc(fmtTime(e.ts))}</span>
        <span class="tl-type">${esc(EVENT_TYPE(e.event_type))}</span>
        <span class="tl-name">${esc(e.name)} <span class="num">${esc(e.code)}</span></span>
      </div>
      <div class="tl-body">现价 ${fmtPrice(e.price)} · 距年线 ${fmtSigned(distOf(e))} · 当日 ${fmtSigned(e.day_change_pct)}${e.volume_ratio ? ` · 量比 ${Number(e.volume_ratio).toFixed(2)}` : ""}</div>
      ${e.note ? `<p class="tl-note">${esc(e.note)}</p>` : ""}
    </li>`).join("");
  if (evs.length) el.dataset.first = evs[0].id + "";
}
async function loadEvents() {
  const data = await api("/api/events?limit=60");
  renderTimeline($("#timeline"), data.events || []);
}

/* ---------------- watchlist ---------------- */
let addMarket = "cn_stock";

function wlHoldBits(i, price, market) {
  const cur = holdCur(market || i.market);
  const pnl = (price && i.h_cost) ? (price / i.h_cost - 1) * 100 : null;
  const mv = (price && i.h_shares) ? price * i.h_shares : null;
  const bits = [];
  if (i.h_cost != null) bits.push(`成本 <b class="num">${fmtPrice(i.h_cost)}</b>`);
  if (i.h_shares != null) bits.push(`数量 <b class="num">${fmtShares(i.h_shares)}</b>`);
  if (i.h_stop_loss != null) bits.push(`止损 <b class="num">${fmtPrice(i.h_stop_loss)}</b>`);
  if (i.h_take_profit != null) bits.push(`止盈 <b class="num">${fmtPrice(i.h_take_profit)}</b>`);
  if (pnl != null) bits.push(`浮盈 <b class="num ${chgClass(pnl)}">${fmtSigned(pnl)}</b>`);
  if (mv != null) bits.push(`市值 <b class="num">${fmtMoneyPlain(mv, 2, cur)}</b>`);
  return bits.join(" · ") || "未填成本/数量";
}

/* 持仓触发状态（止损/止盈）在自选行里也给出提示，不必切到复盘页 */
function wlHoldStateHTML(i, price) {
  if (price == null) return "";
  if (i.h_stop_loss != null && price <= i.h_stop_loss) return `<span class="wl-hold-state danger">触发止损</span>`;
  if (i.h_take_profit != null && price >= i.h_take_profit) return `<span class="wl-hold-state ok">触发止盈</span>`;
  return "";
}

function wlHoldHTML(i) {
  if (i.holding_id == null) return "";
  const price = i.status_price ?? i.last_price;
  return `<div class="wl-hold">
      <span class="wl-hold-tag">持仓</span>${wlHoldStateHTML(i, price)}
      <span class="wl-hold-info">${wlHoldBits(i, price)}</span>
      ${i.h_thesis ? `<span class="wl-hold-thesis">${esc(i.h_thesis)}</span>` : ""}
    </div>`;
}

/* 持仓表单的六个字段：自选页行内表单与复盘页编辑表单共用同一份。
   stopPh / takePh 是止损 / 止盈的占位文案——新建时留空套用默认比例，已有持仓时
   留空就是「不设」（没改动的字段提交时不会带上，见 withStopTakeIfChanged） */
function holdingInputsHTML(h, thesisCls, stopPh, takePh) {
  return `
      <label class="mf"><span>成本价</span><input name="cost" type="number" step="0.001" min="0" value="${h.cost ?? ""}" placeholder="选填" autocomplete="off"></label>
      <label class="mf"><span>数量（股）</span><input name="shares" type="number" step="any" min="0" value="${h.shares ?? ""}" placeholder="选填" autocomplete="off"></label>
      <label class="mf"><span>止损价</span><input name="stop_loss" type="number" step="0.001" min="0" value="${h.stop_loss ?? ""}" placeholder="${stopPh}" autocomplete="off"></label>
      <label class="mf"><span>止盈价</span><input name="take_profit" type="number" step="0.001" min="0" value="${h.take_profit ?? ""}" placeholder="${takePh}" autocomplete="off"></label>
      <label class="mf ${thesisCls}"><span>买入逻辑</span><input name="thesis" type="text" value="${esc(h.thesis || "")}" placeholder="如：年线之上缩量回踩" autocomplete="off"></label>
      <label class="mf"><span>备注</span><input name="note" type="text" value="${esc(h.note || "")}" autocomplete="off"></label>`;
}
const STOP_PH_KEEP = "留空则不设";

function wlHoldFormHTML(i) {
  const hasH = i.holding_id != null;
  const [stopPh, takePh] = hasH
    ? [STOP_PH_KEEP, STOP_PH_KEEP]
    : [`留空按默认 -${holdDefaults.stop_loss_pct}%`, `留空按默认 +${holdDefaults.take_profit_pct}%`];
  return `<form class="wl-hold-form" data-hold-form hidden>
      ${holdingInputsHTML(
        { cost: i.h_cost, shares: i.h_shares, stop_loss: i.h_stop_loss,
          take_profit: i.h_take_profit, thesis: i.h_thesis, note: i.h_note },
        "wl-hf-thesis", stopPh, takePh)}
      <div class="wl-hold-ops">
        <button class="btn-magnetic sm" type="submit"><span>${hasH ? "保存持仓" : "记入持仓"}</span></button>
        ${hasH ? `<button class="rv-mini-btn" type="button" data-wl-hold-del="${i.holding_id}">移除持仓</button>` : ""}
        <button class="rv-mini-btn" type="button" data-wl-hold-cancel>取消</button>
        <span class="rv-sub-note">与复盘「查持仓」同一份数据；新记持仓留空止损/止盈按默认比例由成本价套用</span>
      </div>
    </form>`;
}

async function loadWatchlist() {
  const data = await api("/api/instruments");
  const wrap = $("#wl-list");
  const items = data.items || [];
  if (!items.length) {
    wrap.innerHTML = `<div class="empty-state"><span class="ic">${iconSvg("list")}</span><br>还没有自选 —— 用上方面板添加第一项</div>`;
    return;
  }
  /* 整块重建前记下展开的持仓表单（输入值 / 焦点 / 光标），重建后原样还原：
     60s 自动刷新不再把正在编辑的表单关掉、把输入冲掉 */
  const wlKey = f => f.closest(".wl-item").dataset.wid;
  const formSnap = snapshotForms("#wl-list", ".wl-hold-form", wlKey);
  wrap.innerHTML = items.map(i => {
    const m = MARKETS[i.market] || { title: i.market };
    const dist = i.last_price != null && i.ma250 ? ((i.last_price / i.ma250 - 1) * 100) : null;
    const hasH = i.holding_id != null;
    return `
    <div class="wl-item${i.enabled ? "" : " disabled"}" data-wid="${i.id}" data-market="${esc(i.market)}" data-code="${esc(i.code)}" data-sina="${esc(i.sina_code || "")}"${hasH ? ` data-holding-id="${i.holding_id}" data-h-cost="${i.h_cost ?? ""}" data-h-shares="${i.h_shares ?? ""}" data-h-stop="${i.h_stop_loss ?? ""}" data-h-take="${i.h_take_profit ?? ""}"` : ""}>
      <div class="wl-row">
        <div class="wl-id">
          <span class="item-name">${esc(i.name)}</span>
          <span class="item-code">${esc(i.code)} · ${m.title}${i.weekly_macd === "dead_cross" ? " · 周线死叉" : ""}</span>
        </div>
        <div class="wl-ma"><small>MA250</small>${fmtPrice(i.ma250)} <span class="${dist != null && dist < 0 ? "up" : ""}">${fmtSigned(dist)}</span></div>
        ${statusOrProvisional(i.status, i.enabled, i.last_price, i.ma250, "wl-status", i)}
        <button class="icon-btn wl-hold-btn${hasH ? " on" : ""}" type="button" title="${hasH ? "编辑持仓" : "记入持仓"}" aria-label="${hasH ? "编辑持仓" : "记入持仓"}"><span class="ic">${iconSvg("pencil")}</span></button>
        <button class="switch${i.enabled ? " on" : ""}" title="${i.enabled ? "停用" : "启用"}" aria-label="启停"><i></i></button>
        <button class="del-btn" title="删除"><span class="ic">${iconSvg("trash-2")}</span></button>
      </div>
      ${wlHoldHTML(i)}
      ${wlHoldFormHTML(i)}
    </div>`;
  }).join("");
  restoreForms("#wl-list", ".wl-hold-form", formSnap, wlKey);

  $$(".wl-item", wrap).forEach(item => {
    const id = item.dataset.wid;
    const row = $(".wl-row", item);
    const form = $(".wl-hold-form", item);
    row.addEventListener("click", e => {
      if (inButton(e)) return;
      openDetail(id);
    });
    $(".switch", row).addEventListener("click", async () => {
      const on = $(".switch", row).classList.contains("on");
      try {
        await api(`/api/instruments/${id}`, { method: "PATCH", body: { enabled: on ? 0 : 1 } });
        loadWatchlist();
      } catch (e) { toast(e.message, true); }
    });
    $(".wl-hold-btn", row).addEventListener("click", () => {
      form.hidden = !form.hidden;
      if (!form.hidden) {
        const first = form.querySelector('[name="cost"]');
        if (first) first.focus();
      }
    });
    form.querySelector("[data-wl-hold-cancel]").addEventListener("click", () => { form.hidden = true; });
    const holdDel = form.querySelector("[data-wl-hold-del]");
    if (holdDel) {
      holdDel.addEventListener("click", () => armConfirm(holdDel,
        () => { holdDel.textContent = "确认移除？"; },
        () => { holdDel.textContent = "移除持仓"; },
        async () => {
          try {
            await api(`/api/review/holdings/${holdDel.dataset.wlHoldDel}`, { method: "DELETE" });
            form.hidden = true;      // 已移除：重渲染后不要再把这个表单还原出来
            toast("已移除持仓（自选保留）");
            loadWatchlist();
            if (reviewState && currentNav === "review") loadReview().catch(() => {});
          } catch (e) { toast(e.message, true); }
        }));
    }
    form.addEventListener("submit", async e => {
      e.preventDefault();
      const fd = new FormData(form);
      const body = {
        cost: formNum(fd, "cost"), shares: formNum(fd, "shares"),
        thesis: String(fd.get("thesis") || "").trim(),
        note: String(fd.get("note") || "").trim(),
      };
      const hid = item.dataset.holdingId;
      try {
        if (hid) {
          await api(`/api/review/holdings/${hid}`, {
            method: "PATCH",
            body: withStopTakeIfChanged(body, form, {
              stop_loss: numOrNull(item.dataset.hStop),
              take_profit: numOrNull(item.dataset.hTake) }),
          });
          toast("已保存持仓");
        } else {
          const r = await api("/api/review/holdings", {
            method: "POST",
            body: { market: item.dataset.market, code: item.dataset.code, ...body,
                    stop_loss: formNum(fd, "stop_loss"),
                    take_profit: formNum(fd, "take_profit") },
          });
          toast(r.watchlist_error ? `已记入持仓（${r.watchlist_error}）` : "已记入持仓");
        }
        form.hidden = true;        // 保存成功：表单收起（重渲染时不再还原）
        clearDirty(form);
        loadWatchlist();
        // 复盘页已加载过则同步刷新，两边始终显示同一份持仓
        if (reviewState && currentNav === "review") loadReview().catch(() => {});
      } catch (err) { toast(err.message, true); }
    });
    const del = $(".del-btn", row);
    del.addEventListener("click", () => armIcon(del,
      // 删自选会连带删掉持仓记录（成本 / 数量 / 买入逻辑 / 备注）：第一次点就说明白，
      // 而不是删完才告知
      item.dataset.holdingId
        ? "再点一次确认删除：会同时移除该持仓记录（成本 / 数量 / 买入逻辑 / 备注）" : "",
      async () => {
        item.classList.add("removing");
        try {
          const r = await api(`/api/instruments/${id}`, { method: "DELETE" });
          setTimeout(() => {
            loadWatchlist();
            toast(r.removed_holding ? "已删除自选及持仓" : "已删除");
          }, 320);
        } catch (e) { toast(e.message, true); item.classList.remove("removing"); }
      }));
  });
}

function initAddForm() {
  /* 必须限定在 #market-seg 内：看板筛选按钮也是 .seg-btn，之前会被一起
     绑定，点一次筛选就把 addMarket 置成 undefined 并抢走高亮 */
  $$("#market-seg .seg-btn").forEach(b => b.addEventListener("click", () => {
    addMarket = b.dataset.market;
    $$("#market-seg .seg-btn").forEach(x => x.classList.toggle("is-active", x === b));
    renderChips();
  }));
  $("#add-form").addEventListener("submit", async e => {
    e.preventDefault();
    const code = $("#add-code").value.trim();
    const out = $("#add-result");
    if (!code) return;
    const btn = $("#add-submit");
    btn.disabled = true;
    out.hidden = false;
    out.className = "add-result";
    out.textContent = "解析代码并计算基线……";
    try {
      const r = await api("/api/instruments", { method: "POST", body: { market: addMarket, code } });
      const b = r.computed;
      out.innerHTML = `
        已添加 <b>${esc(r.item.name)}</b> <span class="num">${esc(r.item.code)}</span><br>
        现价 <span class="num">${fmtPrice(b.price)}</span> ·
        MA250 <span class="num">${fmtPrice(b.ma250)}</span> ·
        周线MACD <span class="num">${b.weekly_macd === "dead_cross" ? "死叉" : "未死叉"}</span> ·
        样本 ${b.bars} 根日K`;
      $("#add-code").value = "";
      loadWatchlist();
      toast("已添加 " + r.item.name);
    } catch (err) {
      out.className = "add-result err";
      out.textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  });
}

/* ---------------- index catalog chips ---------------- */
let catalogCache = null;
async function loadCatalog() {
  if (!catalogCache) catalogCache = await api("/api/index-catalog");
  return catalogCache;
}
async function renderChips() {
  const box = $("#index-chips");
  if (!["cn_index", "us_index", "cn_etf"].includes(addMarket)) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }
  box.hidden = false;
  try {
    const cat = await loadCatalog();
    const list = addMarket === "cn_index" ? cat.cn
      : addMarket === "cn_etf" ? (cat.etf || []) : cat.us;
    box.innerHTML = list.map(x =>
      `<button type="button" class="chip" data-code="${x.code}">` +
      `<span>${esc(x.name)}</span><span class="num">${x.code}</span></button>`).join("");
    $$(".chip", box).forEach(ch => ch.addEventListener("click", () => {
      $("#add-code").value = ch.dataset.code;
      $("#add-form").requestSubmit();
    }));
  } catch (_) { /* catalog unavailable: manual input still works */ }
}

/* ---------------- live quotes (Sina batch, 15s in-session) ---------------- */
let liveQuotes = {};
/* == marketmath == */
/* 以下时段/带宽纯函数由 tests/frontend 抽取求值测试：不要依赖 DOM 与全局状态 */
/* 某个时区的本地时钟：CN 用北京、US 用纽约（夏令时自动正确） */
function clockIn(zone, d) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: zone, weekday: "short",
    hour: "2-digit", minute: "2-digit", hour12: false,
  }).formatToParts(d);
  const get = t => (parts.find(p => p.type === t) || {}).value;
  return {
    day: ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].indexOf(get("weekday")),
    mins: (Number(get("hour")) % 24) * 60 + Number(get("minute")),
  };
}
function marketPulse(d = new Date()) {
  /* 必须按各自交易所的本地时钟判：北京周六 00:00-05:00 正是周五美股
     尾盘（之前的 day===6 → false 会把最后 4 小时当闭市） */
  const cn = clockIn("Asia/Shanghai", d);
  const cnOpen = cn.day >= 1 && cn.day <= 5 &&
    ((cn.mins >= 570 && cn.mins < 690) || (cn.mins >= 780 && cn.mins < 900));
  const us = clockIn("America/New_York", d);
  const usOpen = us.day >= 1 && us.day <= 5 &&
    us.mins >= 565 && us.mins < 965;   /* 09:25-16:05 ET，与后端同口径 */
  return cnOpen || usOpen;
}

/* ---------------- 分时固定时段轴 ----------------
   横轴按交易时段铺满全天，曲线只画到当前时刻、右侧留白（随时间向右生长）。
   A股 09:30-11:30 / 13:00-15:00：午休折叠到同一刻度，全天 240 格；
   美股 09:30-16:00 ET：390 格。刻度 = 时段内已走过的分钟数。 */
const INTRADAY_SESSIONS = {
  cn: [[570, 690], [780, 900]],
  us: [[570, 960]],
};
function sessionKey(market) {
  return String(market || "").startsWith("us_") ? "us" : "cn";
}
function sessionAxis(market) {
  const sess = INTRADAY_SESSIONS[sessionKey(market)];
  return { sess, total: sess.reduce((a, [s, e]) => a + (e - s), 0) };
}
function slotOf(hhmm, sess) {   /* "09:35" -> 刻度；时段外钳制到端点 */
  const m = Number(hhmm.slice(0, 2)) * 60 + Number(hhmm.slice(3, 5));
  let base = 0;
  for (const [s, e] of sess) {
    if (m <= e) return base + Math.max(0, Math.min(e - s, m - s));
    base += e - s;
  }
  return base;
}
function slotTime(mins) {       /* 570 -> "09:30" */
  const m = Math.round(mins);
  return String(Math.floor(m / 60)).padStart(2, "0") + ":" +
    String(m % 60).padStart(2, "0");
}
function axisLabels(sess) {
  const first = sess[0], last = sess[sess.length - 1];
  return {
    left: slotTime(first[0]),
    mid: sess.length > 1
      ? slotTime(first[1]) + "/" + slotTime(sess[1][0])
      : slotTime((first[0] + last[1]) / 2),
    right: slotTime(last[1]),
  };
}
/* 对称昨收带宽：以昨收为中心，取当日最大偏离上浮 12%，至少 ±0.5%，
   向上取整到一档 —— 昨收虚线恒在正中，刷新不再上下跳。 */
function niceStep(v) {
  if (!(v > 0)) return 1;
  const step = Math.pow(10, Math.floor(Math.log10(v)) - 1);
  return Math.ceil(v / step) * step;
}
function priceBand(values, preClose) {
  const dev = Math.max(...values.map(v => Math.abs(v - preClose)), 0);
  const half = niceStep(Math.max(dev * 1.12, preClose * .005));
  return { lo: preClose - half, hi: preClose + half };
}
/* == /marketmath == */
async function pollQuotes() {
  try {
    const r = await api("/api/quotes");
    liveQuotes = r.quotes || {};
    applyQuotes();
  } catch (_) { /* keep last values */ }
}
function applyQuotes() {
  /* 行情按 sina_code 取：裸 6 位 code 不唯一（上证指数 sh000001 与
     平安银行 sz000001 都是 "000001"） */
  $$("#dash-groups .item[data-sina]").forEach(el => {
    const q = liveQuotes[el.dataset.sina];
    if (!q || q.price == null) return;
    const dot = el.querySelector(".item-live");
    if (dot) dot.hidden = false;
    const pe = el.querySelector("[data-price]");
    if (pe) countUp(pe, q.price, 2);
    const chg = el.querySelector(".item-chg");
    if (chg) {
      chg.textContent = fmtSigned(q.day_change_pct);
      chg.className = "item-chg num " + chgClass(q.day_change_pct);
    }
  });
  // 自选页的持仓行：用实时价刷新现价/浮盈/市值/触发状态（改成本/数量后不等下次整页刷新）
  $$("#wl-list .wl-item[data-holding-id]").forEach(it => {
    const q = liveQuotes[it.dataset.sina];
    const box = it.querySelector(".wl-hold");
    if (!q || q.price == null || !box) return;
    const h = {
      h_cost: it.dataset.hCost ? Number(it.dataset.hCost) : null,
      h_shares: it.dataset.hShares ? Number(it.dataset.hShares) : null,
      h_stop_loss: it.dataset.hStop ? Number(it.dataset.hStop) : null,
      h_take_profit: it.dataset.hTake ? Number(it.dataset.hTake) : null,
    };
    const info = box.querySelector(".wl-hold-info");
    if (info) info.innerHTML = wlHoldBits(h, q.price, it.dataset.market);
    const tag = box.querySelector(".wl-hold-state");
    const st = wlHoldStateHTML(h, q.price);
    if (tag) { if (st) tag.outerHTML = st; else tag.remove(); }
    else if (st) box.insertAdjacentHTML("afterbegin", st);
  });
  if (dashCache) {
    const all = Object.values(dashCache.groups || {}).flat();
    if (all.length) {
      const seg = all.map(i => {
        const q = liveQuotes[i.sina_code];
        const price = q && q.price != null ? q.price : i.price;
        const chg = q && q.day_change_pct != null ? q.day_change_pct : i.day_change_pct;
        return `<span class="tk"><span class="tk-name">${esc(i.name)}</span>` +
          `<span class="tk-price num">${fmtPrice(price)}</span>` +
          `<span class="tk-chg num ${chgClass(chg)}">${fmtSigned(chg)}</span></span>` +
          `<span class="tk-sep"></span>`;
      }).join("");
      $("#ticker-track").innerHTML = seg + seg;
    }
  }
  if (currentNav === "detail" && detailItem) {
    const q = liveQuotes[detailItem.sina_code];
    if (q && q.price != null) {
      const pel = $("#d-price");
      /* 切标的时 lastDetailPrice 已复位：首次不动画，避免误闪涨跌色 */
      if (lastDetailPrice != null && q.price !== lastDetailPrice && !REDUCED) {
        pel.classList.remove("flash-up", "flash-down");
        void pel.offsetWidth;
        pel.classList.add(q.price > lastDetailPrice ? "flash-up" : "flash-down");
      }
      countUp(pel, q.price, 2);
      const c = $("#d-chg");
      c.textContent = fmtSigned(q.day_change_pct);
      c.className = "d-chg num " + chgClass(q.day_change_pct);
    }
    lastDetailPrice = q && q.price != null ? q.price : lastDetailPrice;
    renderDetailStats(q, detailItem, detailStatus, false);
  }
}
let quotesStarted = false;
function startQuotes() {
  if (quotesStarted) return;   /* boot() 每次登录都会调用：不幂等会重复轮询 */
  quotesStarted = true;
  let lastFetch = 0;
  setInterval(() => {
    if (document.hidden || !me) return;
    const now = Date.now();
    if (now - lastFetch < (marketPulse() ? 15000 : 60000)) return;
    lastFetch = now;
    pollQuotes();
  }, 3000);
}

/* 详情页三组数据卡：股票信息 / 长线数据 / 短线数据 */
function fmtCap(v) {
  if (v == null || isNaN(v)) return "--";
  const n = Number(v);
  if (n >= 1e12) return (n / 1e12).toFixed(2) + "万亿";
  if (n >= 1e8) return (n / 1e8).toFixed(1) + "亿";
  return n.toLocaleString("en-US");
}
function fmtNum2(v) {
  return v == null || isNaN(v) ? "--" : Number(v).toFixed(2);
}
function fmtPE(v) {
  if (v == null || isNaN(v)) return "--";
  return Number(v) <= 0 ? "亏损" : Number(v).toFixed(1);
}
function renderCells(el, cells, animate) {
  el.innerHTML = cells.map((c, i) =>
    `<div class="d-stat ${c.cls || ""}" style="animation-delay:${i * 45}ms` +
    `${animate ? "" : ";animation:none"}">` +
    `<span class="d-stat-k">${c.k}</span>` +
    `<span class="d-stat-v num">${esc(c.v)}</span>` +
    (c.sub ? `<span class="d-stat-sub">${esc(c.sub)}</span>` : "") +
    `</div>`).join("");
}
function renderDetailStats(q, item, status, animate) {
  const fund = q || {};
  const infoCells = [
    { k: "今开", v: fmtPrice(fund.open) },
    { k: "昨收", v: fmtPrice(fund.prev_close) },
    { k: "今高", v: fmtPrice(fund.high) },
    { k: "今低", v: fmtPrice(fund.low) },
    { k: "换手率", v: fund.turnover_rate != null
        ? fmtNum2(fund.turnover_rate) + "%" : "--" },
    { k: "收录时间", v: fmtTime(item.created_at) },
  ];
  const isIndex = String(item.market).endsWith("index");
  const vr = fund.volume_ratio != null ? fund.volume_ratio
    : (isIndex && status && status.volume_ratio ? status.volume_ratio : null);
  const ltCells = [
    { k: "年线 MA250", v: fmtPrice(item.ma250),
      sub: "截至 " + (item.ma250_asof || "--"), cls: "ma" },
    { k: isIndex && fund.volume_ratio == null && status && status.volume_ratio
        ? "量比 · 收盘穿越日" : "量比 · 实时",
      v: fmtNum2(vr),
      cls: vr && vr > 1.5 ? "hot" : "" },
    { k: "市盈率TTM", v: fmtPE(fund.pe_ttm) },
    { k: "市净率", v: fmtNum2(fund.pb) },
    { k: "总市值", v: fmtCap(fund.total_cap),
      sub: String(item.market).startsWith("us_") ? "美元" : "人民币" },
    { k: "流通市值", v: fmtCap(fund.float_cap) },
  ];
  renderCells($("#d-stats-info"), infoCells, animate);
  renderCells($("#d-stats-lt"), ltCells, animate);
}

/* ---------------- instrument detail ---------------- */
let detailItem = null;
let detailStatus = null;
let prevNav = "dashboard";
/* 详情加载序号：/api/instruments/{id} 冷缓存时要等日K，可能好几秒。先开 A 再
   开 B，A 的响应晚到会把页面整体覆盖成 A（URL 却是 B）。详情 / 日K / 分时
   三个请求都带序号，过期的响应一律丢弃 */
let detailSeq = 0;
async function loadDetail(id) {
  const seq = ++detailSeq;
  /* 换标的才复位闪色基准与价格起点：同一标的刷新（含 60s 自动刷新）
     应当接着上一次的价格数，而不是从 0 重播 */
  const isNewItem = !detailItem || String(detailItem.id) !== String(id);
  if (isNewItem) lastDetailPrice = null;
  try {
    const data = await api(`/api/instruments/${id}`);
    if (seq !== detailSeq) return;
    detailItem = data.item;
    detailStatus = data.status || {};
    const st = detailStatus;
    $("#d-name").textContent = data.item.name;
    $("#d-code").textContent =
      `${data.item.code} · ${(MARKETS[data.item.market] || {}).title || ""}` +
      (data.item.weekly_macd === "dead_cross" ? " · 周线死叉" : "");
    $("#d-meta").innerHTML =
      `<span class="live-dot ${st.status === "effective" ? "alert" : ""}"></span>` +
      `<span>实时行情 · 破位状态以收盘确认为准</span>`;
    const price = st.price != null ? st.price : data.item.last_price;
    const dist = price != null && data.item.ma250
      ? (price / data.item.ma250 - 1) * 100 : null;
    const pe = $("#d-price");
    if (isNewItem) pe.dataset.v = "0";
    countUp(pe, price != null ? price : NaN, 2);
    const chg = $("#d-chg");
    chg.textContent = fmtSigned(st.day_change_pct);
    chg.className = "d-chg num " + chgClass(st.day_change_pct);
    const dd = $("#d-dist");
    dd.textContent = fmtSigned(dist);
    dd.className = "hero-title d-dist num" + (dist != null && dist < 0 ? " up" : "");
    /* 长线合并徽章：与短线风格一致（单徽章 + 状态色点），
       止赢/加仓/量比作为信号类徽章仍独立展示 */
    const pendGap = st.status === "pending" && data.item.enabled
      ? pendingGap({ weekly_macd: data.item.weekly_macd, volume_ratio: st.volume_ratio })
      : "";
    /* 状态口径与看板行 / 自选行走同一个 badgeMeta（停用 > 正式状态 > 临时判定 > 等待收盘） */
    const sBase = badgeMeta(statusMeta(st.status), data.item.enabled, price, data.item.ma250);
    const sMeta = pendGap
      ? { ...sBase, tip: [sBase.tip, pendGap].filter(Boolean).join("；") }
      : sBase;
    const longParts = [sMeta.label,
      data.item.weekly_macd === "dead_cross" ? "周线死叉" : "周线未死叉"];
    const longTip = [sMeta.tip,
      data.item.weekly_macd === "dead_cross"
        ? "周线MACD DIF 下穿 DEA——中期动能转弱，是破位确认的必要条件之一"
        : "周线MACD DIF 在 DEA 上方——中期动能未见转弱"].filter(Boolean).join("；");
    const longBadges =
      `<span class="badge ${sMeta.cls}"${longTip ? ` data-tip="${longTip}"` : ""}><span class="dot"></span>${longParts.join(" · ")}</span>` +
      (data.item.enabled && st.sell_signal && st.sell_signal !== "none"
        ? sellBadge(st.sell_signal)
        : "") +
      (data.item.enabled ? buyBadge(st.buy_signal) : "") +
      (st.volume_ratio
        ? `<span class="badge badge-above"><span class="dot"></span>量比·收盘 ${Number(st.volume_ratio).toFixed(2)}</span>`
        : "");
    /* 短线状态优先取实时计算值（与看板同口径）：instrument_status 里的
       st_macd / st_rsi 只在收盘轮写入，否则详情页徽章会和看板对不上 */
    const liveSt = (data.live_st && typeof data.live_st === "object") ? data.live_st : {};
    const stMacd = liveSt.st_macd || st.st_macd || "";
    const stRsi = liveSt.st_rsi || st.st_rsi || "";
    const stParts = [];
    if (stMacd === "golden") stParts.push("金叉");
    if (stMacd === "dead") stParts.push("死叉");
    if (stRsi === "oversold") stParts.push("超卖");
    if (stRsi === "overbought") stParts.push("超买");
    $("#d-badges").innerHTML =
      `<div class="badge-line"><span class="badge-group-label">长线</span>` + longBadges + `</div>` +
      `<div class="badge-line"><span class="badge-group-label st">短线</span>` +
      (stParts.length
        ? `<span class="badge badge-st" data-tip="${stTipOf(stParts)}"><span class="dot"></span>${stParts.join(" · ")}</span>`
        : `<span class="badge badge-st"><span class="dot"></span>待收盘评估</span>`) +
      `</div>`;
    hydrateIcons($("#panel-detail"));
    renderDetailStats(liveQuotes[data.item.sina_code], data.item, st, isNewItem);
    if (isNewItem) $("#d-timeline").dataset.first = "";   /* 换标的：时间线重新入场 */
    renderTimeline($("#d-timeline"), data.events);
    loadChart(id, data.events, st.status === "effective", seq);
    loadIntraday(id, seq);
    pollQuotes();  // fill live price/chg immediately instead of next cycle
  } catch (e) { if (seq === detailSeq) toast(e.message, true); }
}
async function loadChart(id, events, isEffective, seq = detailSeq) {
  try {
    const k = await api(`/api/instruments/${id}/kline`);
    if (seq !== detailSeq) return;        // 期间已切标的 / 离开详情页
    if (!k.bars || !k.bars.length) throw new Error("无日线数据");
    const closes = k.bars.map(b => b.close);
    const ma5s = rollingMa(closes, 5);
    const ma10s = rollingMa(closes, 10);
    const evDates = (events || [])
      .filter(e => /break|release/.test(e.event_type))
      .map(e => ({ date: String(e.ts).slice(0, 10), type: e.event_type }));
    const cv = $("#d-chart");
    /* 守卫必须在重新赋值之前：旧代码先覆盖 chartState 再查 _raf，
       守卫恒为假 → 快速连开两个标的会有两个动画循环并行重画 */
    if (chartState && chartState._raf) cancelAnimationFrame(chartState._raf);
    chartState = {
      cv, bars: k.bars, ma250: k.ma250, ma5s, ma10s, evDates,
      dpr: Math.min(devicePixelRatio || 1, 2),
      W: cv.clientWidth || 600, H: cv.clientHeight || 240,
      cross: null,
    };
    const S = chartState;
    /* draw-in 生长动画：仅前台播放；后台打开直接完整呈现（兜底见 finishPendingChart）。
       finish / anim 都只认自己这份状态：1.2s 兜底定时器触发时若已切到别的标的，
       不能去把新图表的动画掐掉 */
    let done = false;
    const finish = () => {
      if (done || chartState !== S) return;
      done = true;
      renderChart(1);
      if (S._raf) cancelAnimationFrame(S._raf);
      S._raf = null;
    };
    chartState._finish = finish;
    if (REDUCED || document.hidden) { finish(); }
    else {
      const t0 = performance.now();
      const anim = t => {
        if (done || chartState !== S) return;
        renderChart(Math.min(1, (t - t0) / 950));
        S._raf = requestAnimationFrame(anim);
      };
      anim(t0);
      setTimeout(finish, 1200);  /* 后台面板 rAF 停摆的兜底：最迟 1.2s 完整呈现 */
    }
    attachChartInteractions(cv);
    /* 详情页背景联动：该标的自己的走势大线 */
    const lo = Math.min(...closes), hi = Math.max(...closes);
    detailSeries = closes.map(c => (c - lo) / ((hi - lo) || 1));
    detailRet = closes[closes.length - 1] / closes[0] - 1;
    detailAlert = !!isEffective;
    const src = k.source.includes("proxy") ? " · SOX经SMH代理重标定"
      : k.source === "yahoo" ? " · 雅虎" : "";
    $("#d-chart-cap").textContent =
      `近 ${k.bars.length} 个交易日收盘 · 虚线 MA250 · 青线 MA5 · 紫线 MA10${src}`;
    renderStStats(k.st);
  } catch (e) {
    if (seq !== detailSeq) return;        // 过期请求的失败：不能擦掉新标的的曲线
    /* 数据不可用/为空：必须清掉上一个标的的曲线，否则画布上留着别人的走势 */
    if (chartState && chartState._raf) cancelAnimationFrame(chartState._raf);
    chartState = null;
    clearCanvas($("#d-chart"));
    $("#d-chart-cap").textContent = "走势图数据不可用：" + e.message;
  }
}
function rollingMa(closes, n) {
  return closes.map((_, i) => i < n - 1 ? null
    : closes.slice(i - n + 1, i + 1).reduce((a, b) => a + b, 0) / n);
}
/* 短线数据网格：与检测器同源指标（MACD状态/DIF/DEA/RSI/MA5/MA10） */
function renderStStats(st) {
  st = st || {};
  const macdTxt = st.macd_state === "golden" ? "金叉"
    : st.macd_state === "dead" ? "死叉" : "--";
  const rsiCls = st.rsi == null ? ""
    : st.rsi > 70 ? "neg" : st.rsi < 30 ? "pos" : "";
  const cells = [
    { k: "日线MACD", v: macdTxt,
      cls: st.macd_state === "golden" ? "pos hl"
        : st.macd_state === "dead" ? "neg hl" : "hl" },
    { k: "DIF", v: fmtNum2(st.dif) },
    { k: "DEA", v: fmtNum2(st.dea) },
    { k: "RSI(14)", v: st.rsi == null ? "--" : Number(st.rsi).toFixed(1),
      cls: rsiCls },
    { k: "MA5", v: fmtPrice(st.ma5) },
    { k: "MA10", v: fmtPrice(st.ma10) },
  ];
  $("#d-st-stats").innerHTML = cells.map(c =>
    `<div class="d-stat ${c.cls || ""}">` +
    `<span class="d-stat-k">${c.k}</span>` +
    `<span class="d-stat-v num">${c.v}</span>` +
    `</div>`).join("");
}
/* 详情页图表渲染器：量柱 + 年线 + MA5/10 + 事件标记 + 十字线 + draw-in */
/* Fritsch-Carlson 单调三次插值：平滑且不过冲（保住高低点真值） */
function smoothPath(ctx, pts) {
  const n = pts.length;
  if (n < 3) {
    if (n) ctx.moveTo(pts[0].x, pts[0].y);
    for (let i = 1; i < n; i++) ctx.lineTo(pts[i].x, pts[i].y);
    return;
  }
  const dx = [], m = [];
  for (let i = 0; i < n - 1; i++) {
    dx.push(pts[i + 1].x - pts[i].x);
    m.push((pts[i + 1].y - pts[i].y) / (pts[i + 1].x - pts[i].x));
  }
  const t = [m[0]];
  for (let i = 1; i < n - 1; i++) {
    if (m[i - 1] * m[i] <= 0) t.push(0);
    else {
      const w1 = 2 * dx[i] + dx[i - 1], w2 = dx[i] + 2 * dx[i - 1];
      t.push((w1 + w2) / (w1 / m[i - 1] + w2 / m[i]));
    }
  }
  t.push(m[n - 2]);
  ctx.moveTo(pts[0].x, pts[0].y);
  for (let i = 0; i < n - 1; i++) {
    ctx.bezierCurveTo(
      pts[i].x + dx[i] / 3, pts[i].y + t[i] * dx[i] / 3,
      pts[i + 1].x - dx[i] / 3, pts[i + 1].y - t[i + 1] * dx[i] / 3,
      pts[i + 1].x, pts[i + 1].y);
  }
}

function finishPendingChart() {
  if (chartState && chartState._finish && chartState._p != null && chartState._p < 1) {
    chartState._finish();
  }
}
document.addEventListener("visibilitychange",
  () => { if (!document.hidden) finishPendingChart(); });
addEventListener("scroll", finishPendingChart, { passive: true });
addEventListener("pointerdown", finishPendingChart, { passive: true });

function renderChart(p = 1) {
  const S = chartState;
  if (!S || !S.bars.length) return;
  S._p = Math.min(1, p);
  const { cv, bars, ma250, ma5s, ma10s, cross } = S;
  const ctx = cv.getContext("2d");
  const W = S.W, H = S.H;
  const closes = bars.map(b => b.close);
  const extras = [ma250, ...(ma5s || []), ...(ma10s || [])]
    .filter(v => v != null && !isNaN(v));
  let lo = Math.min(...closes, ...extras), hi = Math.max(...closes, ...extras);
  const pad = (hi - lo) * .09 || 1; lo -= pad; hi += pad;
  const n = closes.length;
  const xAt = i => 8 + (W - 16) * (i / (n - 1));
  const yAt = v => 12 + (H - 62) * (1 - (v - lo) / (hi - lo));
  const lim = Math.floor((n - 1) * Math.min(1, p));
  /* 画布位图必须与 CSS 尺寸×dpr 对齐，否则绘制会被裁剪在默认 300×150 里。
     改 width/height 会重置上下文（含 transform），所以必须先改尺寸再设 transform */
  const needW = Math.round(W * S.dpr), needH = Math.round(H * S.dpr);
  if (cv.width !== needW || cv.height !== needH) {
    cv.width = needW; cv.height = needH;
  }
  ctx.setTransform(S.dpr, 0, 0, S.dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);

  /* 横向网格（点状虚线，更轻） */
  ctx.strokeStyle = "rgba(234,231,224,.04)";
  ctx.setLineDash([2, 7]);
  ctx.beginPath();
  for (let g = 0; g <= 3; g++) {
    const y = 12 + (H - 62) * g / 3;
    ctx.moveTo(0, y); ctx.lineTo(W, y);
  }
  ctx.stroke();
  ctx.setLineDash([]);

  /* 成交量柱：圆角 + sqrt 缩放（尖峰不压扁常规柱） */
  const vols = bars.map(b => b.volume || 0);
  const vmax = Math.max(...vols, 1);
  const vBase = H - 14, vMaxH = H * .14;
  bars.forEach((b, i) => {
    if (i > lim) return;
    const prev = i ? bars[i - 1].close : b.close;
    const h = Math.max(1.5, Math.sqrt(b.volume / vmax) * vMaxH);
    ctx.fillStyle = b.close >= prev ? "rgba(255,84,73,.26)" : "rgba(46,194,126,.24)";
    const x = xAt(i) - 2.5;
    if (ctx.roundRect) {
      ctx.beginPath();
      ctx.roundRect(x, vBase - h, 5, h, [2, 2, 0, 0]);
      ctx.fill();
    } else ctx.fillRect(x, vBase - h, 5, h);
  });

  /* 年线 + 下方区域 */
  if (ma250) {
    const my = yAt(ma250);
    if (my < vBase - vMaxH - 6) {
      ctx.fillStyle = "rgba(255,84,73,.05)";
      ctx.fillRect(0, my, W, vBase - vMaxH - 6 - my);
    }
    ctx.setLineDash([5, 6]);
    ctx.strokeStyle = "rgba(255,178,36,.5)";
    ctx.beginPath(); ctx.moveTo(0, my); ctx.lineTo(W, my); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "rgba(255,178,36,.85)";
    ctx.font = "10px 'IBM Plex Mono', monospace";
    const tag = "年线 " + ma250.toFixed(2);
    ctx.fillText(tag, W - 8 - ctx.measureText(tag).width, Math.max(my - 8, 14));
  }

  /* 年线事件标记：跌破红 / 站回绿 */
  (S.evDates || []).forEach(ev => {
    const idx = bars.findIndex(b => b.date === ev.date);
    if (idx < 0 || idx > lim) return;
    const danger = /break/.test(ev.type);
    const mx = xAt(idx), myv = yAt(closes[idx]) - 12;
    ctx.fillStyle = danger ? "#ff3b30" : "#2ec27e";
    ctx.strokeStyle = danger ? "rgba(255,59,48,.35)" : "rgba(46,194,126,.35)";
    ctx.beginPath(); ctx.arc(mx, myv, 4, 0, 7); ctx.fill();
    ctx.beginPath();
    ctx.moveTo(mx, myv + 4);
    ctx.lineTo(mx, vBase - Math.sqrt(bars[idx].volume / vmax) * vMaxH);
    ctx.stroke();
  });

  /* MA5 / MA10（平滑曲线） */
  const maPts = arr => arr.map((v, i) => (i <= lim && v != null ? { x: xAt(i), y: yAt(v) } : null))
    .filter(pt => pt);
  const drawSmoothed = (pts, color, width) => {
    if (!pts || pts.length < 2) return;
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.beginPath();
    smoothPath(ctx, pts);
    ctx.stroke();
  };
  drawSmoothed(maPts(ma10s), "rgba(177,140,255,.65)", 1);
  drawSmoothed(maPts(ma5s), "rgba(83,199,240,.7)", 1);

  /* 收盘价主线（平滑 + 柔光 + draw-in） */
  const pricePts = [];
  for (let i = 0; i <= Math.min(lim, n - 1); i++) {
    pricePts.push({ x: xAt(i), y: yAt(closes[i]) });
  }
  if (pricePts.length >= 2) {
    ctx.beginPath();
    smoothPath(ctx, pricePts);
    ctx.lineTo(pricePts[pricePts.length - 1].x, vBase);
    ctx.lineTo(pricePts[0].x, vBase);
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, 0, 0, H);
    grad.addColorStop(0, "rgba(234,231,224,.11)");
    grad.addColorStop(1, "rgba(234,231,224,0)");
    ctx.fillStyle = grad;
    ctx.fill();
    ctx.save();
    ctx.shadowBlur = 12;
    ctx.shadowColor = "rgba(234,231,224,.3)";
    ctx.beginPath();
    smoothPath(ctx, pricePts);
    ctx.strokeStyle = "#eae7e0";
    ctx.lineWidth = 1.8;
    ctx.lineJoin = "round";
    ctx.stroke();
    ctx.restore();
    /* 末点辉光 */
    const lp = pricePts[pricePts.length - 1];
    const glow = ctx.createRadialGradient(lp.x, lp.y, 0, lp.x, lp.y, 13);
    glow.addColorStop(0, "rgba(255,84,73,.55)");
    glow.addColorStop(1, "rgba(255,84,73,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(lp.x, lp.y, 13, 0, 7); ctx.fill();
    ctx.fillStyle = "#ff5449";
    ctx.beginPath(); ctx.arc(lp.x, lp.y, 3.2, 0, 7); ctx.fill();
  }

  /* 十字线 */
  if (cross != null) {
    const cx = xAt(cross);
    ctx.strokeStyle = "rgba(234,231,224,.35)";
    ctx.setLineDash([3, 4]);
    ctx.beginPath(); ctx.moveTo(cx, 10); ctx.lineTo(cx, vBase); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#fff";
    ctx.beginPath(); ctx.arc(cx, yAt(closes[cross]), 3.4, 0, 7); ctx.fill();
  }

  /* 日期轴 */
  ctx.fillStyle = "rgba(119,117,109,.9)";
  ctx.font = "10px 'IBM Plex Mono', monospace";
  ctx.fillText(bars[0].date.slice(5), 8, H - 1);
  const tl = bars[n - 1].date.slice(5);
  ctx.fillText(tl, W - 8 - ctx.measureText(tl).width, H - 1);
}

/* CSS 盒尺寸 → 绘制坐标系（面板隐藏时 clientWidth 为 0，保留上次的有效值） */
function syncChartBox(S, fbW = 600, fbH = 240) {
  S.dpr = Math.min(devicePixelRatio || 1, 2);
  S.W = S.cv.clientWidth || S.W || fbW;
  S.H = S.cv.clientHeight || S.H || fbH;
}
/* 重设位图尺寸即清空（切到无数据/加载失败的标的时必须擦掉上一个标的的曲线） */
function clearCanvas(cv) {
  if (!cv) return;
  const dpr = Math.min(devicePixelRatio || 1, 2);
  cv.width = Math.round((cv.clientWidth || 600) * dpr);
  cv.height = Math.round((cv.clientHeight || 240) * dpr);
}
/* devicePixelRatio 变化（跨屏移动 / 系统缩放 / 浏览器缩放）时重画：
   matchMedia 的 resolution 查询只在比值真的变了才触发，比值一变就按新 dpr 重新挂载 */
function watchDpr(fn) {
  if (typeof matchMedia !== "function") return;
  matchMedia(`(resolution: ${devicePixelRatio}dppx)`)
    .addEventListener("change", () => { watchDpr(fn); fn(); }, { once: true });
}
let chartRO = null, chartDprWatch = false;
function attachChartInteractions(cv) {
  /* 首帧常发生在详情面板尚不可见时（clientWidth 0 → 回退 600），位图会被拉伸；
     面板一有真实尺寸就同步重画一次（与分时同一处理） */
  if (!chartRO && typeof ResizeObserver !== "undefined") {
    chartRO = new ResizeObserver(() => {
      if (!chartState) return;
      syncChartBox(chartState);
      renderChart(chartState._p == null ? 1 : chartState._p);
    });
    chartRO.observe(cv);
  }
  if (!chartDprWatch) {
    chartDprWatch = true;
    watchDpr(() => {
      if (!chartState) return;
      syncChartBox(chartState);
      renderChart(chartState._p == null ? 1 : chartState._p);
    });
  }
  cv.onmousemove = e => {
    if (!chartState) return;
    const rect = cv.getBoundingClientRect();
    const idx = Math.round((e.clientX - rect.left - 8) / (rect.width - 16)
                           * (chartState.bars.length - 1));
    chartState.cross = Math.max(0, Math.min(chartState.bars.length - 1, idx));
    renderChart(1);
    const b = chartState.bars[chartState.cross];
    const prev = chartState.cross ? chartState.bars[chartState.cross - 1].close : b.close;
    const tip = document.querySelector("#chart-tip");
    if (!tip) return;
    tip.innerHTML = `<b>${esc(b.date)}</b><br>收盘 <b>${b.close.toFixed(2)}</b>` +
      ` · 涨跌 <b>${(b.close / prev * 100 - 100).toFixed(2)}%</b><br>` +
      `MA5 ${fmtNum2(chartState.ma5s ? chartState.ma5s[chartState.cross] : null)}` +
      ` · MA10 ${fmtNum2(chartState.ma10s ? chartState.ma10s[chartState.cross] : null)}` +
      `<br>量 ${fmtVol(b.volume)}`;
    tip.hidden = false;
    const wrap = tip.parentElement.getBoundingClientRect();
    tip.style.left = Math.min(e.clientX - wrap.left + 14, wrap.width - 190) + "px";
    tip.style.top = (e.clientY - wrap.top - 10) + "px";
  };
  cv.onmouseleave = () => {
    if (!chartState) return;
    chartState.cross = null;
    renderChart(1);
    const tip = document.querySelector("#chart-tip");
    if (tip) tip.hidden = true;
  };
}

/* 分时 · 实时：昨收基准线 + 相对昨收涨跌着色 + 十字线 */
let intradayState = null;
let intradayStarted = false;
async function loadIntraday(id, seq = detailSeq) {
  try {
    const d = await api(`/api/instruments/${id}/intraday`);
    if (seq !== detailSeq) return;        // 期间已切标的 / 离开详情页
    if (!d.points || !d.points.length) throw new Error("无分时数据");
    if (d.preClose == null) d.preClose = d.points[0][1];
    intradayState = { cv: $("#d-intraday"), ...d, cross: null };
    renderIntraday();
    attachIntradayInteractions();
    /* 腾讯备用源可能不带日期：不能显示成「null 分时」 */
    $("#d-intraday-cap").textContent =
      `${d.date ? d.date + " " : ""}分时${d.source.includes("proxy") ? " · SMH代理重标定" : ""}` +
      ` · 基准昨收 ${fmtPrice(d.preClose)}`;
  } catch (e) {
    if (seq !== detailSeq) return;
    /* 无数据/请求失败：清空状态与画布（否则残留上一个标的的曲线，且
       mousemove 里访问 S.slots 会每帧抛 TypeError） */
    intradayState = null;
    renderIntraday();
    $("#d-intraday-cap").textContent = "分时数据不可用：" + e.message;
  }
}
function renderIntraday() {
  const S = intradayState;
  if (!S || !S.points || !S.points.length) {   /* 空态：擦掉旧曲线后退出 */
    clearCanvas($("#d-intraday"));
    return;
  }
  const cv = S.cv;
  syncChartBox(S, 600, 220);
  const dpr = S.dpr, W = S.W, H = S.H;
  /* 只有尺寸真的变了才重设位图：mousemove/RO/dpr 每次重设会把整张图重建 */
  const needW = Math.round(W * dpr), needH = Math.round(H * dpr);
  if (cv.width !== needW || cv.height !== needH) {
    cv.width = needW; cv.height = needH;
  }
  const ctx = cv.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const n = S.points.length;
  /* 横轴固定为全天时段：曲线只覆盖已走过的刻度，右侧留白 */
  const ax = sessionAxis(S.market);
  let slots = S.points.map(pt => slotOf(pt[0], ax.sess));
  let total = ax.total, labels = axisLabels(ax.sess);
  if (slots[n - 1] - slots[0] < 1) {   /* 数据源时段异常 → 退回按点数铺满 */
    slots = S.points.map((_, i) => i);
    total = Math.max(1, n - 1);
    labels = { left: S.points[0][0], mid: "", right: S.points[n - 1][0] };
  }
  S.slots = slots; S.axisTotal = total; S.labels = labels;
  const prices = S.points.map(pt => pt[1]);
  const { lo, hi } = priceBand(prices, S.preClose);
  const xAt = s => 8 + (W - 16) * (s / S.axisTotal);
  const yAt = v => 14 + (H - 44) * (1 - (v - lo) / (hi - lo));
  ctx.clearRect(0, 0, W, H);
  /* 昨收基准虚线（带宽对称 → 恒在正中） */
  const py = yAt(S.preClose);
  ctx.setLineDash([4, 5]);
  ctx.strokeStyle = "rgba(234,231,224,.4)";
  ctx.beginPath(); ctx.moveTo(0, py); ctx.lineTo(W, py); ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = "rgba(234,231,224,.55)";
  ctx.font = "10px 'IBM Plex Mono', monospace";
  ctx.fillText("昨收 " + S.preClose.toFixed(2), 6, py - 5);
  /* 价格曲线（逐段按相对昨收着色） */
  for (let i = 1; i < n; i++) {
    const up = S.points[i][1] >= S.preClose;
    ctx.strokeStyle = up ? "rgba(255,84,73,.9)" : "rgba(46,194,126,.9)";
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(xAt(slots[i - 1]), yAt(S.points[i - 1][1]));
    ctx.lineTo(xAt(slots[i]), yAt(S.points[i][1]));
    ctx.stroke();
  }
  /* 渐变区域（相对昨收） */
  ctx.beginPath();
  ctx.moveTo(xAt(slots[0]), py);
  for (let i = 0; i < n; i++) ctx.lineTo(xAt(slots[i]), yAt(S.points[i][1]));
  ctx.lineTo(xAt(slots[n - 1]), py);
  ctx.closePath();
  const lastPx = S.points[n - 1][1];
  const above = lastPx >= S.preClose;
  const grad = ctx.createLinearGradient(0, Math.min(py, yAt(lastPx)), 0, Math.max(py, yAt(lastPx)));
  grad.addColorStop(0, above ? "rgba(255,84,73,.16)" : "rgba(46,194,126,.16)");
  grad.addColorStop(1, "rgba(0,0,0,0)");
  ctx.fillStyle = grad;
  ctx.fill();
  /* 末点辉光 */
  const lp = { x: xAt(slots[n - 1]), y: yAt(lastPx) };
  const glow = ctx.createRadialGradient(lp.x, lp.y, 0, lp.x, lp.y, 11);
  glow.addColorStop(0, above ? "rgba(255,84,73,.55)" : "rgba(46,194,126,.55)");
  glow.addColorStop(1, "rgba(0,0,0,0)");
  ctx.fillStyle = glow;
  ctx.beginPath(); ctx.arc(lp.x, lp.y, 11, 0, 7); ctx.fill();
  ctx.fillStyle = above ? "#ff5449" : "#2ec27e";
  ctx.beginPath(); ctx.arc(lp.x, lp.y, 3, 0, 7); ctx.fill();
  /* 十字线：悬停刻度竖虚线 + 该点标记（与日线图同一视觉语言） */
  const ci = S.cross;
  if (ci != null && ci >= 0 && ci < n) {
    const cx = xAt(slots[ci]), cy = yAt(S.points[ci][1]);
    ctx.strokeStyle = "rgba(234,231,224,.35)";
    ctx.setLineDash([3, 4]);
    ctx.beginPath(); ctx.moveTo(cx, 10); ctx.lineTo(cx, H - 30); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#fff";
    ctx.beginPath(); ctx.arc(cx, cy, 3.4, 0, 7); ctx.fill();
  }
  /* 时间轴：固定时段端点（不随数据漂移） */
  ctx.fillStyle = "rgba(119,117,109,.9)";
  ctx.font = "10px 'IBM Plex Mono', monospace";
  ctx.textAlign = "left";
  ctx.fillText(labels.left, 6, H - 1);
  if (labels.mid) {
    ctx.textAlign = "center";
    ctx.fillText(labels.mid, W / 2, H - 1);
  }
  ctx.textAlign = "right";
  ctx.fillText(labels.right, W - 6, H - 1);
  ctx.textAlign = "left";
}
let intradayRO = null, intradayDprWatch = false;
function attachIntradayInteractions() {
  const cv = intradayState.cv;
  /* 首帧常发生在详情面板尚不可见时（clientWidth 0 → 回退 600），
     位图会被拉伸；面板一有真实尺寸就重画一次 */
  if (!intradayRO && typeof ResizeObserver !== "undefined") {
    intradayRO = new ResizeObserver(() => { if (intradayState) renderIntraday(); });
    intradayRO.observe(cv);
  }
  if (!intradayDprWatch) {
    intradayDprWatch = true;
    watchDpr(() => { if (intradayState) renderIntraday(); });
  }
  cv.onmousemove = e => {
    if (!intradayState) return;
    const rect = cv.getBoundingClientRect();
    /* clientX -> 刻度 -> 最近的数据点（右侧留白处落在末点） */
    const target = (e.clientX - rect.left - 8) / Math.max(1, rect.width - 16)
                   * intradayState.axisTotal;
    let idx = 0, best = Infinity;
    intradayState.slots.forEach((s, i) => {
      const dist = Math.abs(s - target);
      if (dist < best) { best = dist; idx = i; }
    });
    intradayState.cross = idx;
    renderIntraday();
    const [tm, pr] = intradayState.points[intradayState.cross];
    const chg = intradayState.preClose ? (pr / intradayState.preClose * 100 - 100) : null;
    const tip = document.querySelector("#intraday-tip");
    if (!tip) return;
    tip.innerHTML = `<b>${esc(tm)}</b><br>价格 <b>${pr.toFixed(2)}</b>` +
      (chg != null ? ` · 相对昨收 <b>${(chg > 0 ? "+" : "") + chg.toFixed(2)}%</b>` : "");
    tip.hidden = false;
    const wrap = tip.parentElement.getBoundingClientRect();
    tip.style.left = Math.min(e.clientX - wrap.left + 14, wrap.width - 190) + "px";
    tip.style.top = (e.clientY - wrap.top - 10) + "px";
  };
  cv.onmouseleave = () => {
    if (!intradayState) return;
    intradayState.cross = null;
    renderIntraday();
    const tip = document.querySelector("#intraday-tip");
    if (tip) tip.hidden = true;
  };
}
function startIntraday() {
  if (intradayStarted) return;
  intradayStarted = true;
  setInterval(() => {
    if (document.hidden || !me || currentNav !== "detail" || !detailItem) return;
    if (!marketPulse()) return;   // 非交易时段静态显示最近交易日
    loadIntraday(detailItem.id);
  }, Math.max(30, (me && me.intraday_refresh_secs) || 60) * 1000);
}

function fmtVol(v) {
  if (v == null || isNaN(v) || v <= 0) return "--";
  if (v >= 1e8) return (v / 1e8).toFixed(2) + "亿";
  if (v >= 1e4) return (v / 1e4).toFixed(1) + "万";
  return String(Math.round(v));
}

/* ---------------- admin ---------------- */
async function loadAdmin() {
  const data = await api("/api/admin/users");
  const wrap = $("#admin-list");
  const users = data.users || [];
  wrap.innerHTML = users.map(u => {
    const pending = !u.approved;
    const isAdmin = u.role === "admin";
    const isSelf = me && u.id === me.id;
    const roleBtn = (!isSelf && !pending) ? `
      <button class="btn-magnetic sm role-btn" type="button"
              title="${isAdmin ? "降为普通用户" : "提升为管理员"}">
        <span class="ic">${iconSvg(isAdmin ? "arrow-down-right" : "arrow-up-right")}</span>
        <span>${isAdmin ? "降为用户" : "提升管理员"}</span>
      </button>` : `<span></span>`;
    return `
    <div class="wl-row" data-uid="${u.id}">
      <div class="wl-id">
        <span class="item-name">${esc(u.username)}${isSelf ? "（我）" : ""}</span>
        <span class="item-code">${isAdmin ? "管理员" : "用户"} · ${esc(fmtTime(u.created_at))}</span>
      </div>
      <div class="wl-ma"><small>状态</small>${pending
        ? `<span class="up">待审核</span>` : `已启用`}</div>
      <span class="badge ${pending ? "badge-pending" : "badge-above"} wl-status">
        <span class="dot"></span>${pending ? "待审核" : (isAdmin ? "管理员" : "正常")}
      </span>
      ${pending ? `<button class="btn-magnetic sm approve-btn" type="button">
        <span class="ic">${iconSvg("check")}</span><span>通过</span></button>` : roleBtn}
      <button class="del-btn" title="${isAdmin && !isSelf ? "管理员账号不可删除" : "删除用户"}"
              ${isAdmin ? "disabled" : ""}>
        <span class="ic">${iconSvg("trash-2")}</span></button>
    </div>`;
  }).join("") || `<div class="empty-state">没有用户</div>`;

  $$(".wl-row", wrap).forEach(row => {
    const id = row.dataset.uid;
    const approve = $(".approve-btn", row);
    if (approve) approve.addEventListener("click", async () => {
      try {
        await api(`/api/admin/users/${id}/approve`, { method: "POST" });
        toast("已通过");
        loadAdmin();
      } catch (e) { toast(e.message, true); }
    });
    const roleBtn = $(".role-btn", row);
    if (roleBtn) roleBtn.addEventListener("click", async () => {
      const u = users.find(x => x.id + "" === id + "");
      const target = u && u.role === "admin" ? "user" : "admin";
      try {
        await api(`/api/admin/users/${id}/set-role`,
                  { method: "POST", body: { role: target } });
        toast(target === "admin" ? "已提升为管理员" : "已降为普通用户");
        loadAdmin();
      } catch (e) { toast(e.message, true); }
    });
    const del = $(".del-btn", row);
    if (del && !del.disabled) del.addEventListener("click", () =>
      armIcon(del, "", async () => {
        try {
          await api(`/api/admin/users/${id}`, { method: "DELETE" });
          toast("用户已删除");
          loadAdmin();
        } catch (e) { warn(e); }
      }));
  });
}

/* ---------------- admin mail settings ---------------- */
async function loadMailSettings() {
  const msg = $("#mail-msg");
  msg.hidden = true;
  try {
    const d = await api("/api/admin/mail");
    const f = $("#mail-form");
    f.host.value = d.host || "";
    f.port.value = d.port || "465";
    f.user.value = d.user || "";
    f.mail_from.value = d.mail_from || "";
    f.tls.value = d.tls || "ssl";
    f.passwd.placeholder = d.has_pass ? "已保存（留空保持不变）" : "授权码 / 密码";
    f.mail_from.placeholder = d.mail_from || "默认同账号";
    msg.textContent = d.configured ? "邮件通知已启用" : "尚未完整配置——填写后保存即可启用";
    msg.classList.toggle("info", !!d.configured);
    msg.hidden = false;
  } catch (e) {
    // 上一次成功的「已启用」是 info 样式：报错前要先摘掉，否则错误显示成提示色
    msg.classList.remove("info");
    msg.textContent = e.message; msg.hidden = false;
  }
}
function initMailSettings() {
  $("#mail-save").addEventListener("click", async () => {
    const f = $("#mail-form");
    const msg = $("#mail-msg");
    msg.classList.remove("info"); msg.hidden = true;
    try {
      await api("/api/admin/mail", { method: "POST", body: {
        host: f.host.value.trim(), port: f.port.value.trim(),
        user: f.user.value.trim(), passwd: f.passwd.value,
        mail_from: f.mail_from.value.trim(), tls: f.tls.value,
      }});
      msg.textContent = "SMTP 配置已保存";
      msg.classList.add("info"); msg.hidden = false;
      loadMailSettings();
      toast("SMTP 配置已保存");
    } catch (e) { msg.textContent = e.message; msg.hidden = false; }
  });
  $("#mail-test").addEventListener("click", async () => {
    const msg = $("#mail-msg");
    msg.classList.remove("info"); msg.hidden = true;
    try {
      await api("/api/admin/mail/test", { method: "POST" });
      msg.textContent = "测试邮件已发送——查收你的通知邮箱确认";
      msg.classList.add("info"); msg.hidden = false;
    } catch (e) { msg.textContent = e.message; msg.hidden = false; }
  });
}

/* ---------------- logs ---------------- */
async function loadRuns() {
  const data = await api("/api/runs?limit=80");
  const term = $("#term");
  const rows = data.runs || [];
  if (!rows.length) {
    term.innerHTML = `<div class="term-empty">暂无运行记录 —— 交易窗口内每 5 分钟一条</div>`;
    return;
  }
  term.innerHTML = rows.map(r => `
    <div class="term-line">
      <span class="term-ts">${esc(fmtTime(r.ts))}</span>
      <span class="term-win">${esc(r.window || "")}</span>
      <span class="term-dec ${esc(r.decision)}">${esc((r.decision || "").toUpperCase())}</span>
      <span class="term-reason">${esc(r.reason || "")}</span>
    </div>`).join("");
}

/* ---------------- daily review（每日复盘五步法） ---------------- */
let reviewState = null;
let reviewDate = "";
let holdDefaults = { stop_loss_pct: 8, take_profit_pct: 15 };
let pnlHistDays = 14;
let pnlHistData = null;
const pnlOpen = new Set();     // 每日盈亏表中展开逐只明细的日期

function fmtAmount(v) {
  if (v == null || isNaN(v)) return "--";
  const n = Number(v);
  if (Math.abs(n) >= 1e12) return (n / 1e12).toFixed(2) + " 万亿";
  if (Math.abs(n) >= 1e8) return (n / 1e8).toFixed(0) + " 亿";
  if (Math.abs(n) >= 1e4) return (n / 1e4).toFixed(0) + " 万";
  return n.toFixed(0);
}
function fmtFund(v) {
  if (v == null || isNaN(v)) return "--";
  const n = Number(v) / 1e8;
  return (n > 0 ? "+" : "") + n.toFixed(2) + " 亿";
}
function rvStateClass(cls) {
  return ({ danger: "danger", ok: "ok", sell: "sell", warn: "warn" })[cls] || "flat";
}

function rvOverviewHTML(d) {
  const s1 = d.step1 || {}, s3 = d.step3 || {};
  const g = s1.grade || {}, t = s3.temperature || {};
  const tr = s1.turnover, pl = s1.pools || {};
  const cands = (d.step2 && d.step2.candidates) || [];
  const cards = [
    { k: "大盘档位", v: g.label || "--", cls: g.cls || "flat",
      sub: g.avg_chg != null ? `主要指数均涨跌 ${fmtSigned(g.avg_chg)}` : "" },
    { k: "情绪温度", v: t.score != null ? String(t.score) : "--", cls: t.cls || "flat",
      sub: t.label || "数据不足" },
    { k: "两市成交额", v: tr ? fmtAmount(tr.total) : "--", cls: "flat",
      sub: tr ? `沪 ${fmtAmount(tr.sh)} · 深 ${fmtAmount(tr.sz)}` : "指数行情不可用" },
    { k: "涨停 / 跌停 / 炸板", v: pl.zt != null ? `${pl.zt} / ${pl.dt ?? "--"} / ${pl.zb ?? "--"}` : "--",
      cls: "flat",
      sub: pl.estimated ? "按全市场涨跌幅估算（无连板/炸板）"
        : pl.zb_rate != null ? `炸板率 ${pl.zb_rate}% · 高度 ${pl.height} 板` : "涨停池数据不可用" },
    { k: "主线候选", v: String(cands.length), cls: cands.length ? "up" : "flat",
      sub: cands.length ? cands[0].name : "暂无板块满足条件" },
  ];
  return cards.map(c => `<div class="rv-ov-card">
      <span class="rv-ov-k">${c.k}</span>
      <b class="rv-ov-v rv-c-${c.cls}">${esc(c.v)}</b>
      <span class="rv-ov-sub">${esc(c.sub)}</span>
    </div>`).join("");
}

function rvIndicesHTML(indices) {
  if (!indices || !indices.length) return `<div class="rv-empty">指数行情暂不可用</div>`;
  return indices.map(i => {
    const cls = chgClass(i.change_pct);
    return `<div class="rv-idx">
      <span class="rv-idx-name">${esc(i.name)}</span>
      <b class="rv-idx-price num ${cls}">${fmtPrice(i.price)}</b>
      <span class="rv-idx-chg num ${cls}">${fmtSigned(i.change_pct)}</span>
      <span class="rv-idx-amt num">成交 ${fmtAmount(i.amount)}</span>
    </div>`;
  }).join("");
}

function rvBreadthHTML(b) {
  if (!b) return `<div class="rv-empty">涨跌家数暂不可用（东财全市场接口不可达，稍后会自动重试或点「重新取数」）</div>`;
  const n = Math.max(1, b.total);
  const w = x => (x / n * 100).toFixed(1);
  return `<div class="rv-breadth-head">
      <span>上涨 <b class="num up">${b.up}</b></span>
      <span>平盘 <b class="num flat">${b.flat}</b></span>
      <span>下跌 <b class="num down">${b.down}</b></span>
      <span class="rv-breadth-total">全市场 ${b.total} 只 · 上涨占比 ${(b.up_ratio * 100).toFixed(1)}%</span>
    </div>
    <div class="rv-breadth-bar">
      <i class="rv-b-up" style="width:${w(b.up)}%"></i><i class="rv-b-flat" style="width:${w(b.flat)}%"></i><i class="rv-b-down" style="width:${w(b.down)}%"></i>
    </div>`;
}

function rvReasonsHTML(reasons) {
  if (!reasons || !reasons.length) return "";
  return `<ul class="rv-reason-list">${reasons.map(r => `<li>${esc(r)}</li>`).join("")}</ul>`;
}

function rvCandidatesHTML(cands) {
  if (!cands || !cands.length) {
    return `<div class="rv-empty">暂无板块进入主线候选（筛选口径见下方结论）</div>`;
  }
  return cands.map(c => `<div class="rv-cand">
      <div class="rv-cand-top">
        <span class="rv-cand-kind">${esc(c.kind)}</span>
        <b class="rv-cand-name">${esc(c.name)}</b>
        <span class="rv-cand-chg num up">${fmtSigned(c.chg)}</span>
      </div>
      <div class="rv-cand-meta">
        <span>主力 <b class="num ${c.fund == null ? "flat" : c.fund > 0 ? "up" : "down"}">${c.fund == null ? "--" : fmtFund(c.fund)}</b></span>
        <span>${c.up != null ? `涨/跌 <b class="num">${c.up}/${c.down}</b>` : (c.count != null ? `成分 <b class="num">${c.count}</b> 家` : "涨/跌 <b>--</b>")}</span>
        <span>领涨 <b>${esc(c.leader || "--")}</b>${c.leader_chg != null ? ` <i class="num ${chgClass(c.leader_chg)}">${fmtSigned(c.leader_chg)}</i>` : ""}</span>
      </div>
      <div class="rv-tags">${(c.tags || []).map(t => `<span class="rv-tag">${esc(t)}</span>`).join("")}</div>
    </div>`).join("");
}

function rvBoardTableHTML(items, emptyText) {
  if (!items || !items.length) return `<div class="rv-empty">${esc(emptyText || "板块数据暂不可用")}</div>`;
  const head = `<div class="rv-tr rv-th">
      <span class="rv-td-name">板块</span><span class="rv-td">涨跌</span>
      <span class="rv-td">主力净流入</span><span class="rv-td">涨/跌家数</span>
      <span class="rv-td rv-td-leader">领涨股</span></div>`;
  return `<div class="rv-tbl">${head}${items.map(b => `<div class="rv-tr">
      <span class="rv-td-name">${esc(b.name)}</span>
      <span class="rv-td num ${chgClass(b.chg)}">${fmtSigned(b.chg)}</span>
      <span class="rv-td num ${b.fund == null ? "flat" : b.fund > 0 ? "up" : b.fund < 0 ? "down" : "flat"}">${b.fund == null ? "--" : fmtFund(b.fund)}</span>
      <span class="rv-td num">${b.up != null ? `${b.up}/${b.down}` : (b.count != null ? `${b.count} 家` : "--")}</span>
      <span class="rv-td rv-td-leader">${esc(b.leader || "--")}</span>
    </div>`).join("")}</div>`;
}

function rvTempHTML(t) {
  if (!t || t.score == null) {
    return `<div class="rv-empty">${esc((t && t.reasons && t.reasons[0]) || "情绪数据暂不可用")}</div>`;
  }
  const s = Math.max(0, Math.min(100, Number(t.score)));
  return `<div class="rv-temp-score">
      <b class="num rv-c-${t.cls}">${s}</b><span>/ 100</span>
      <span class="rv-pill rv-${t.cls}">${esc(t.label)}</span>
    </div>
    <div class="rv-temp-track">
      <i class="rv-temp-mark" style="left:${s}%"></i>
    </div>
    <div class="rv-temp-scale"><span>0 冰点</span><span>30</span><span>45 中性</span><span>65 活跃</span><span>80 亢奋</span><span>100</span></div>`;
}

function rvLadderHTML(step3) {
  const ladder = step3.ladder || [];
  if (!ladder.length) return `<div class="rv-empty">暂无连板数据</div>`;
  return `<div class="rv-ladder-row">${ladder.map(x => `<span class="rv-ladder-item"><b class="num">${x.lbc} 板</b><i>× ${x.count}</i></span>`).join("")}</div>`;
}

function rvHighHTML(high) {
  if (!high || !high.length) return `<div class="rv-sub-note">无 3 板及以上高位股</div>`;
  return `<div class="rv-chips">${high.map(h => `<span class="rv-chip"><b>${esc(h.name)}</b><i class="num up">${h.lbc} 板</i>${h.industry ? `<em>${esc(h.industry)}</em>` : ""}</span>`).join("")}</div>`;
}

function rvPrevZtHTML(p) {
  if (!p) return `<div class="rv-empty">昨日涨停数据暂不可用</div>`;
  const cls = chgClass(p.avg_chg);
  const samples = (p.samples || []).map(s => `<span class="rv-chip"><b>${esc(s.name)}</b><i class="num ${chgClass(s.chg)}">${s.chg == null ? "--" : fmtSigned(s.chg)}</i></span>`).join("");
  return `<div class="rv-pz-stats">
      <div><small>平均涨幅</small><b class="num ${cls}">${fmtSigned(p.avg_chg)}</b></div>
      <div><small>上涨占比</small><b class="num">${(p.up_ratio * 100).toFixed(0)}%</b></div>
      <div><small>晋级率</small><b class="num">${p.promote_rate}%</b><i>${p.promote}/${p.count}</i></div>
    </div>
    <div class="rv-chips">${samples}</div>
    <div class="rv-sub-note">昨日（${esc(p.date)}）涨停 ${p.count} 家今日表现 · 晋级率 = 今日继续涨停数 / 昨日涨停数</div>`;
}

function rvPoolsHTML(step3) {
  const zt = step3.zt_top || [], dt = step3.dt_top || [];
  const chips = (arr, suffix) => arr.length
    ? arr.map(x => `<span class="rv-chip"><b>${esc(x.name)}</b><i class="num">${suffix(x)}</i>${x.industry ? `<em>${esc(x.industry)}</em>` : ""}</span>`).join("")
    : `<span class="rv-sub-note">暂无</span>`;
  return `<div class="rv-pool-grid">
      <div class="rv-table-wrap"><div class="rv-sub-head">涨停池 · 高位优先</div><div class="rv-chips">${chips(zt, x => `${x.lbc} 板`)}</div></div>
      <div class="rv-table-wrap"><div class="rv-sub-head">跌停池</div><div class="rv-chips">${chips(dt, x => (x.days > 1 ? `${x.days} 连跌` : "跌停"))}</div></div>
    </div>`;
}

function rvHoldingsHTML(holdings) {
  if (!holdings.length) {
    return `<div class="rv-empty">还没有持仓 —— 添加后自动拉取行情、计算盈亏并判定止损/止盈触发</div>`;
  }
  return holdings.map(h => {
    const cur = holdCur(h.market);
    const c = chgClass(h.change_pct);
    const pnlCls = h.pnl_pct == null ? "flat" : (h.pnl_pct > 0 ? "up" : h.pnl_pct < 0 ? "down" : "flat");
    const tCls = chgClass(h.today_pnl);
    const w = h.watch || {};
    const mktTag = h.market && h.market !== "cn_stock" ? ((MARKETS[h.market] || {}).title || h.market) : "";
    const sub = [
      mktTag,
      h.archived ? "按当日留档回放" : "",
      h.thesis ? esc(h.thesis) : "",
      w.status_label ? `自选：${esc(w.status_label)}` : "",
      w.sell_signal ? `止盈信号 ${esc(w.sell_signal)}` : "",
      w.buy_signal ? `加仓信号 ${esc(w.buy_signal)}` : "",
    ].filter(Boolean).join(" · ");
    const pnlSub = !h.shares ? `<i class="num mut">未填数量</i>`
      : h.today_pnl == null ? `<i class="num mut">--</i>`
      : `<i class="num ${chgClass(h.total_pnl)}">累计 ${fmtMoney(h.total_pnl, 2, cur)}</i>`;
    return `<div class="rv-hold" data-hid="${h.id}">
      <div class="rv-hold-main">
        <div class="rv-hold-id">
          <span class="item-name">${esc(h.name)}</span>
          <span class="item-code">${esc(h.code)}${sub ? " · " + sub : ""}</span>
        </div>
        <div class="rv-hold-cell rv-hc-price"><small>现价</small><b class="num ${c}">${fmtPrice(h.price)}</b><i class="num ${c}">${fmtSigned(h.change_pct)}</i></div>
        <div class="rv-hold-cell rv-hc-cost"><small>成本</small><b class="num">${fmtPrice(h.cost)}</b><i class="num ${pnlCls}">${h.pnl_pct == null ? "--" : fmtSigned(h.pnl_pct)}</i></div>
        <div class="rv-hold-cell rv-hc-qty"><small>数量 / 市值</small><b class="num">${h.shares ? fmtShares(h.shares) : "--"}</b><i class="num mut">${h.market_value == null ? "--" : fmtMoneyPlain(h.market_value, 2, cur)}</i></div>
        <div class="rv-hold-cell rv-hc-pnl"><small>今日盈亏</small><b class="num ${tCls}">${fmtMoney(h.today_pnl, 2, cur)}</b>${pnlSub}</div>
        <div class="rv-hold-cell rv-hc-sl"><small>止损 / 止盈</small><b class="num">${fmtPrice(h.stop_loss)}</b><i class="num mut">${fmtPrice(h.take_profit)}</i></div>
        <div class="rv-hold-state">
          <span class="rv-state rv-st-${rvStateClass(h.state_cls)}">${esc(h.state)}</span>
          ${h.stop_dist_pct != null ? `<span class="rv-sub-note num">距止损 ${fmtSigned(h.stop_dist_pct)}</span>` : ""}
        </div>
        <div class="rv-hold-ops">
          <button class="icon-btn" type="button" data-rv-edit="${h.id}" title="编辑条件" aria-label="编辑条件"><span class="ic">${iconSvg("pencil")}</span></button>
          <button class="icon-btn" type="button" data-rv-del="${h.id}" title="删除持仓" aria-label="删除持仓"><span class="ic">${iconSvg("trash-2")}</span></button>
        </div>
      </div>
      <form class="rv-hold-edit" data-edit-form="${h.id}" data-orig="${esc(JSON.stringify({ stop_loss: h.stop_loss ?? null, take_profit: h.take_profit ?? null }))}" hidden>
        ${holdingInputsHTML(
          { cost: h.cost, shares: h.shares, stop_loss: h.stop_loss,
            take_profit: h.take_profit, thesis: h.thesis, note: h.note },
          "rv-hf-thesis", STOP_PH_KEEP, STOP_PH_KEEP)}
        <div class="rv-hold-edit-ops">
          <button class="rv-mini-btn" type="button" data-rv-recalc="${h.id}" title="按默认比例由成本价重算止损/止盈">按默认重算</button>
          <button class="btn-magnetic sm" type="submit"><span>保存</span></button>
        </div>
      </form>
    </div>`;
  }).join("");
}

function rvHoldSummaryHTML(hs) {
  if (!hs || !hs.count) return "";
  const today = hs.today_pnl == null ? ""
    : ` · <span class="rv-hs-today">今日 <b class="num ${chgClass(hs.today_pnl)}">${fmtMoney(hs.today_pnl)}</b></span>`;
  return `<span class="rv-pill rv-pill-lg rv-${hs.stopped ? "danger" : "flat"}">${hs.count} 只 · 止损 ${hs.stopped} · 止盈 ${hs.target}${today}</span>`;
}

function rvPnlDetailHTML(detail) {
  if (!detail || !detail.length) return `<div class="rv-sub-note">该日无逐只明细</div>`;
  return `<div class="rv-hpd-row rv-hpd-hth"><span>标的</span><span class="num">数量</span><span class="num">价格</span><span class="num">涨跌</span><span class="num">今日盈亏</span><span class="num">累计盈亏</span></div>` +
    detail.map(d => {
      const cur = holdCur(d.market);
      return `<div class="rv-hpd-row">
        <span class="rv-hpd-name">${esc(d.name || d.code)}<i>${esc(d.code || "")}</i></span>
        <span class="num mut">${d.shares ? fmtShares(d.shares) : "--"}</span>
        <span class="num">${fmtPrice(d.price)}</span>
        <span class="num ${chgClass(d.change_pct)}">${d.change_pct == null ? "--" : fmtSigned(d.change_pct)}</span>
        <span class="num ${chgClass(d.today_pnl)}">${fmtMoney(d.today_pnl, 2, cur)}</span>
        <span class="num ${chgClass(d.total_pnl)}">${fmtMoney(d.total_pnl, 2, cur)}</span>
      </div>`;
    }).join("");
}

function rvPnlHistHTML(data) {
  const items = (data && data.items) || [];
  const range = [7, 14, 30, 60].map(n =>
    `<button type="button" class="rv-range-btn${n === pnlHistDays ? " is-active" : ""}" data-pnl-days="${n}">近 ${n} 天</button>`).join("");
  const head = `<div class="rv-hp-hist-head">
      <div class="rv-sub-head">每日盈亏统计${data && data.start ? ` · ${esc(data.start)} ~ ${esc(data.end)}` : ""}（按留档价 · 点击行展开逐只明细）</div>
      <div class="rv-range" id="rv-pnl-range" role="group" aria-label="统计区间">${range}</div>
    </div>`;
  if (!items.length) {
    return head + `<div class="rv-empty">该区间暂无每日盈亏记录 —— 交易日收盘后自动留档，打开复盘页也会记录当天</div>`;
  }
  const maxAbs = Math.max(1, ...items.map(r => Math.abs(Number(r.today_pnl) || 0)));
  const th = `<div class="rv-hp-row rv-hp-hth"><span>日期</span><span class="num">当日盈亏</span><span class="num">今日%</span><span class="num">累计盈亏</span><span class="num rv-hp-mv">市值</span></div>`;
  const rows = items.map(r => {
    const open = pnlOpen.has(r.date);
    const tp = r.today_pnl;
    const w = tp == null ? 0 : Math.max(2, Math.min(100, Math.abs(Number(tp)) / maxAbs * 100));
    const dir = tp == null ? "flat" : tp > 0 ? "up" : tp < 0 ? "down" : "flat";
    return `<div class="rv-hp-item${open ? " is-open" : ""}">
        <button type="button" class="rv-hp-row rv-hp-btn" data-pnl-date="${esc(r.date)}" aria-expanded="${open}">
          <span class="num rv-hp-date">${esc(r.date)}</span>
          <span class="rv-hp-bar-cell"><i class="rv-hp-bar ${dir}" style="width:${w}%"></i><b class="num ${chgClass(tp)}">${fmtMoney(tp)}</b></span>
          <span class="num ${chgClass(r.today_pnl_pct)}">${r.today_pnl_pct == null ? "--" : fmtSigned(r.today_pnl_pct)}</span>
          <span class="num ${chgClass(r.total_pnl)}">${fmtMoney(r.total_pnl)}${r.total_pnl_pct == null ? "" : `<i class="rv-hp-subpct num ${chgClass(r.total_pnl_pct)}"> ${fmtSigned(r.total_pnl_pct)}</i>`}</span>
          <span class="num mut rv-hp-mv">${fmtMoneyPlain(r.market_value)}</span>
        </button>
        ${open ? `<div class="rv-hp-detail">${rvPnlDetailHTML(r.detail)}</div>` : ""}
      </div>`;
  }).join("");
  return head + th + rows;
}

function rvHoldPnlHTML(s4) {
  const hs = s4.summary || {};
  if (!hs.count) return "";
  const card = (label, val, cls, sub, subCls) =>
    `<div class="rv-hp-card"><small>${label}</small><b class="num ${cls || ""}">${val}</b><i class="num ${subCls || "mut"}">${sub || "--"}</i></div>`;
  const cards = [
    card("今日盈亏", fmtMoney(hs.today_pnl), chgClass(hs.today_pnl), hs.today_pnl_pct == null ? "--" : fmtSigned(hs.today_pnl_pct), chgClass(hs.today_pnl_pct)),
    card("累计盈亏", fmtMoney(hs.total_pnl), chgClass(hs.total_pnl), hs.total_pnl_pct == null ? "--" : fmtSigned(hs.total_pnl_pct), chgClass(hs.total_pnl_pct)),
    card("持仓市值", fmtMoneyPlain(hs.market_value), "", hs.cost_value == null ? "--" : `成本 ${fmtMoneyPlain(hs.cost_value)}`, "mut"),
  ].join("");
  const hints = [];
  if (hs.shares_missing) {
    hints.push(hs.market_value == null
      ? "填写持仓数量后显示盈亏金额与市值"
      : `${hs.shares_missing} 只未填持仓数量，盈亏金额与市值未计入`);
  }
  if ((s4.holdings || []).some(h => holdCur(h.market) === "$")) hints.push("含美股持仓：汇总金额按原币种直接相加，未换算汇率（美股单只按 $ 显示）");
  if (s4.archived === false) hints.push("该日期无持仓盈亏留档，持仓按最新行情显示");
  else if (s4.archived === true) hints.push("持仓按当日留档价回放");
  const hint = hints.length ? `<div class="rv-sub-note rv-hp-hint">${hints.join("；")}</div>` : "";
  return `<div class="rv-hp-cards">${cards}</div>${hint}
    <div class="rv-hp-hist" id="rv-pnl-hist">${rvPnlHistHTML(pnlHistData)}</div>`;
}

let pnlHistSeq = 0;

async function loadPnlHistory(days) {
  if (days) pnlHistDays = days;
  const box = $("#rv-pnl-hist");
  if (!box) return;
  const seq = ++pnlHistSeq;
  try {
    const q = new URLSearchParams({ days: String(pnlHistDays) });
    if (reviewDate) q.set("end", reviewDate);
    const d = await api("/api/review/holdings/pnl-history?" + q.toString());
    if (seq !== pnlHistSeq) return;
    pnlHistData = d;
    box.innerHTML = rvPnlHistHTML(d);
  } catch (e) {
    if (seq !== pnlHistSeq) return;
    box.innerHTML = `<div class="rv-empty">${esc(e.message || "每日盈亏统计加载失败")}</div>`;
  }
}

function rvDefaultStopTake(cost, defs) {
  const d = defs || holdDefaults;
  const c = Number(cost);
  if (!(c > 0)) return [null, null];
  const sl = Math.round(c * (1 - d.stop_loss_pct / 100) * 1000) / 1000;
  const tp = Math.round(c * (1 + d.take_profit_pct / 100) * 1000) / 1000;
  return [sl > 0 ? sl : null, tp > 0 ? tp : null];
}

function rvUpdateCostPreview() {
  const f = $("#rv-hold-form");
  if (!f) return;
  const costEl = f.querySelector('[name="cost"]');
  const slEl = f.querySelector('[name="stop_loss"]');
  const tpEl = f.querySelector('[name="take_profit"]');
  if (!costEl || !slEl || !tpEl) return;
  const [sl, tp] = rvDefaultStopTake(costEl.value);
  slEl.placeholder = sl != null ? `留空 → ${sl}` : `留空按默认 -${holdDefaults.stop_loss_pct}%`;
  tpEl.placeholder = tp != null ? `留空 → ${tp}` : `留空按默认 +${holdDefaults.take_profit_pct}%`;
}

function applyHoldDefaults(defs) {
  const sl = defs.stop_loss_pct ?? 8, tp = defs.take_profit_pct ?? 15;
  holdDefaults = { stop_loss_pct: sl, take_profit_pct: tp };
  // 默认比例输入框：用户改了还没保存时不能被自动刷新盖回去
  setValIfClean($("#rv-def-sl"), sl);
  setValIfClean($("#rv-def-tp"), tp);
  rvUpdateCostPreview();
}

function rvSuggestHTML(list) {
  if (!list || !list.length) {
    return `<div class="rv-empty">暂无候选观察项（添加持仓或自选后会按年线 / 止损位自动生成）</div>`;
  }
  return `<div class="rv-sub-head">候选观察变量（系统按持仓 / 自选 / 主线生成，可复制到下方计划）</div>
    <ul class="rv-suggest-list">${list.map(s => `<li>${esc(s)}</li>`).join("")}</ul>`;
}

function rvMlHistHTML(d) {
  const items = d.items || [];
  if (!d.snapshot_days) {
    return `<div class="rv-empty">所选区间（${esc(d.start)} ~ ${esc(d.end)}）暂无复盘快照 —— 系统在每个交易日收盘后自动留档，也可每日打开复盘页生成</div>`;
  }
  if (!items.length) {
    return `<div class="rv-empty">区间内 ${d.snapshot_days} 个交易日快照均无主线候选上榜</div>`;
  }
  return items.map(it => {
    const kindCls = it.kind === "概念" ? "concept" : "industry";
    const dates = (it.dates || []).map(x => `<span class="rv-ml-date num">${esc(String(x).slice(5))}</span>`).join("");
    const tags = (it.top_tags || []).map(t => `<span class="rv-tag">${esc(t)}</span>`).join("");
    const chgCls = it.avg_chg == null ? "flat" : it.avg_chg > 0 ? "up" : it.avg_chg < 0 ? "down" : "flat";
    const fundCls = it.total_fund == null ? "flat" : it.total_fund > 0 ? "up" : it.total_fund < 0 ? "down" : "flat";
    return `<div class="rv-ml-item">
      <div class="rv-ml-top">
        <span class="rv-ml-kind rv-ml-${kindCls}">${esc(it.kind || "板块")}</span>
        <b class="rv-ml-name">${esc(it.name)}</b>
        <span class="rv-ml-days"><b class="num">${it.days}</b> 天上榜</span>
        ${it.cur_streak >= 2 ? `<span class="rv-ml-streak is-cur">当前连续 ${it.cur_streak} 天</span>` : ""}
        ${it.max_streak >= 2 && it.max_streak !== it.cur_streak ? `<span class="rv-ml-streak">最长连续 ${it.max_streak} 天</span>` : ""}
        <span class="rv-ml-stats">
          <span>均涨 <b class="num ${chgCls}">${it.avg_chg == null ? "--" : fmtSigned(it.avg_chg)}</b></span>
          <span>累计主力 <b class="num ${fundCls}">${it.total_fund == null ? "--" : fmtFund(it.total_fund)}</b></span>
        </span>
      </div>
      <div class="rv-ml-dates">${dates}</div>
      ${tags ? `<div class="rv-tags">${tags}</div>` : ""}
    </div>`;
  }).join("");
}

function rvMlByDateHTML(d) {
  const rows = d.by_date || [];
  if (!rows.length) return `<div class="rv-empty">区间内暂无快照</div>`;
  return rows.map(r => {
    const cs = r.candidates || [];
    return `<div class="rv-ml-day">
      <b class="num">${esc(r.date)}</b>
      <div class="rv-ml-day-cands">${cs.length
        ? cs.map(c => `<span class="rv-chip"><b>${esc(c.name)}</b>${c.chg == null ? "" : `<i class="num ${chgClass(c.chg)}">${fmtSigned(c.chg)}</i>`}</span>`).join("")
        : `<span class="rv-sub-note">无候选</span>`}</div>
    </div>`;
  }).join("");
}

let mlHistDays = 30;
let mlHistSeq = 0;

async function loadMainlineHistory(days) {
  if (days) mlHistDays = days;
  const box = $("#rv-ml-list");
  if (!box) return;
  const seq = ++mlHistSeq;
  box.innerHTML = `<div class="rv-sub-note">加载中…</div>`;
  try {
    const q = new URLSearchParams({ days: String(mlHistDays) });
    if (reviewDate) q.set("end", reviewDate);
    const d = await api("/api/review/mainlines?" + q.toString());
    if (seq !== mlHistSeq) return;                 // 快速切区间时丢弃过期响应
    const items = d.items || [];
    $("#rv-ml-meta").textContent = `${d.start} ~ ${d.end} · 有效快照 ${d.snapshot_days} 个交易日 · ${items.length} 个题材上榜`;
    box.innerHTML = rvMlHistHTML(d);
    $("#rv-ml-bydate").innerHTML = rvMlByDateHTML(d);
  } catch (e) {
    if (seq !== mlHistSeq) return;
    $("#rv-ml-meta").textContent = "";
    box.innerHTML = `<div class="rv-empty">${esc(e.message || "历史主线统计加载失败")}</div>`;
  }
}

function rvEtfSummaryHTML(d) {
  const s = d.summary;
  if (!s) return `<div class="rv-empty">该日期暂无 ETF 资金数据</div>`;
  const netCls = !s.has_net ? "flat" : s.net_subscribe > 0 ? "up" : s.net_subscribe < 0 ? "down" : "flat";
  const pulseCls = s.burst_buy > s.burst_sell ? "up" : s.burst_sell > s.burst_buy ? "down" : "flat";
  const cards = [
    { k: "合计成交额", v: fmtAmount(s.amount), cls: "flat",
      sub: s.avg_amount20 ? `近20日均 ${fmtAmount(s.avg_amount20)} · 放量 ${s.ratio ?? "--"}×` : "近20日基线不足" },
    { k: "份额净申赎", v: s.has_net ? fmtFund(s.net_subscribe) : "--", cls: netCls,
      sub: s.has_net ? "份额变化 × 当日均价（一级市场口径）" : (d.shares_from ? `份额记录自 ${d.shares_from} 起` : "尚无份额记录") },
    { k: "放量脉冲（买 / 卖）", v: `${fmtAmount(s.burst_buy)} / ${fmtAmount(s.burst_sell)}`, cls: pulseCls,
      sub: `买 ${s.buy_cnt} 只 · 卖 ${s.sell_cnt} 只 · 共 ${s.etf_cnt} 只` },
    { k: "判定（疑似口径）", v: s.label, cls: s.cls, sub: `评分 ${s.score} · 阈值见下方说明` },
  ];
  return cards.map(c => `<div class="rv-ov-card">
      <span class="rv-ov-k">${c.k}</span>
      <b class="rv-ov-v rv-c-${c.cls}">${esc(c.v)}</b>
      <span class="rv-ov-sub">${esc(c.sub)}</span>
    </div>`).join("");
}

function rvEtfTimelineHTML(timeline) {
  if (!timeline || !timeline.length) {
    return `<div class="rv-empty">当日无明显放量脉冲（阈值：单位时间成交额 ≥ 近 20 日日均 × 4）</div>`;
  }
  const cls = dir => dir === "疑似买入" ? "up" : dir === "疑似卖出" ? "down" : "flat";
  return timeline.map(t => `<div class="rv-etf-tl-row">
      <b class="num">${esc(t.time)}</b>
      <span class="rv-pill rv-${cls(t.dir)}">${esc(t.dir)}</span>
      <b class="num ${cls(t.dir)}">${fmtAmount(t.amount)}</b>
      <span class="rv-etf-tl-names">${esc((t.names || []).join(" · "))}</span>
    </div>`).join("");
}

function rvEtfTableHTML(items) {
  if (!items || !items.length) return `<div class="rv-empty">暂无 ETF 明细</div>`;
  const head = `<div class="rv-etf-tr rv-etf-th">
      <span>ETF</span><span>涨跌</span><span>成交额</span><span class="rv-etf-c-ratio">放量</span>
      <span>净申赎</span><span class="rv-etf-c-burst">脉冲 买/卖</span><span>判定</span></div>`;
  return `<div class="rv-etf-tbl">${head}${items.map(it => {
    const chgCls = chgClass(it.chg_pct);
    const ratioCls = it.ratio == null ? "mut" : it.ratio >= 1.5 ? "up" : it.ratio < 0.8 ? "mut" : "";
    const netCls = it.net_subscribe == null ? "mut" : it.net_subscribe > 0 ? "up" : it.net_subscribe < 0 ? "down" : "flat";
    const vCls = it.verdict === "疑似买入" ? "up" : it.verdict === "疑似卖出" ? "down" : "flat";
    const bursts = it.bursts || [];
    const bLine = bursts.length
      ? `<div class="rv-etf-bursts">${bursts.slice(0, 6).map(b =>
          `<span class="rv-etf-burst ${b.dir === "下砸" ? "is-sell" : "is-buy"}"><b class="num">${esc(b.start)}${b.end !== b.start ? "–" + esc(b.end) : ""}</b> ${fmtAmount(b.amount)} ${esc(b.dir)}${b.tail ? " · 尾盘" : ""}</span>`).join("")}${bursts.length > 6 ? `<span class="rv-sub-note">+${bursts.length - 6}</span>` : ""}</div>`
      : "";
    return `<div class="rv-etf-row">
      <div class="rv-etf-tr">
        <span class="rv-etf-name"><span class="rv-etf-grp">${esc(it.group || "")}</span><b>${esc(it.name)}</b><i class="num">${esc(it.code)}</i></span>
        <span class="num ${chgCls}">${fmtSigned(it.chg_pct)}</span>
        <span class="num">${fmtAmount(it.amount)}</span>
        <span class="num rv-etf-c-ratio ${ratioCls}">${it.ratio == null ? "--" : it.ratio + "×"}</span>
        <span class="num ${netCls}">${it.net_subscribe == null ? "--" : fmtFund(it.net_subscribe)}</span>
        <span class="num rv-etf-c-burst">${(it.burst_buy || it.burst_sell) ? `${fmtAmount(it.burst_buy)} / ${fmtAmount(it.burst_sell)}` : "--"}</span>
        <span><span class="rv-pill rv-${vCls}">${esc(it.verdict)}</span></span>
      </div>${bLine}</div>`;
  }).join("")}</div>`;
}

function rvEtfFlowHistoryHTML(h) {
  const days = h.dates || [];
  const meta = $("#rv-etf-hist-meta");
  if (meta) {
    const t = h.totals;
    meta.textContent = days.length && t
      ? `${h.start} ~ ${h.end} · 数据 ${h.data_days} 天 · 区间成交 ${fmtAmount(t.amount)} · 平均放量 ${t.ratio ?? "--"}× · 脉冲 买 ${fmtAmount(t.burst_buy)} / 卖 ${fmtAmount(t.burst_sell)} · 买入日 ${t.buy_days} / 卖出日 ${t.sell_days}`
      : `${h.start} ~ ${h.end} · 暂无数据`;
  }
  const box = $("#rv-etf-hist");
  const byBox = $("#rv-etf-bycode");
  if (!days.length) {
    box.innerHTML = `<div class="rv-empty">所选区间暂无 ETF 资金数据（仅交易日采集）</div>`;
    if (byBox) byBox.innerHTML = "";
    return;
  }
  const head = `<div class="rv-etf-hr rv-etf-hth">
      <span>日期</span><span class="num">成交额</span><span class="num rv-etf-c-ratio">放量</span>
      <span class="num">净申赎</span><span class="num rv-etf-c-burst">脉冲 买/卖</span><span class="rv-etf-hth-c">判定</span></div>`;
  box.innerHTML = head + days.map(d => {
    const net = d.has_net
      ? `<span class="num ${d.net_subscribe > 0 ? "up" : d.net_subscribe < 0 ? "down" : "flat"}">${fmtFund(d.net_subscribe)}</span>`
      : `<span class="num mut">--</span>`;
    const pulse = d.has_bursts
      ? `<span class="num"><i class="up">${fmtAmount(d.burst_buy)}</i> / <i class="down">${fmtAmount(d.burst_sell)}</i></span>`
      : `<span class="num mut">--</span>`;
    return `<div class="rv-etf-hr">
      <b class="num">${esc(String(d.date).slice(5))}</b>
      <span class="num">${fmtAmount(d.amount)}</span>
      <span class="num rv-etf-c-ratio">${d.ratio == null ? "--" : d.ratio + "×"}</span>
      ${net}
      <span class="num rv-etf-c-burst">${pulse}</span>
      <span class="rv-pill rv-${d.cls}">${esc(d.label)}</span>
    </div>`;
  }).join("");
  if (byBox) {
    const byCode = (h.by_code || []).slice().sort((a, b) =>
      ((b.burst_buy || 0) + Math.abs(b.net_subscribe || 0)) -
      ((a.burst_buy || 0) + Math.abs(a.net_subscribe || 0))).slice(0, 6);
    byBox.innerHTML = byCode.length
      ? `<div class="rv-sub-head rv-etf-bc-head">按 ETF 聚合（区间 · 取前 6）</div><div class="rv-etf-bc">${byCode.map(c => `<span class="rv-chip">
          <b>${esc(c.name)}</b>
          ${c.net_subscribe != null ? `<i class="num ${c.net_subscribe > 0 ? "up" : c.net_subscribe < 0 ? "down" : "flat"}">净 ${fmtFund(c.net_subscribe)}</i>` : ""}
          <i class="num up">买 ${fmtAmount(c.burst_buy)}</i>
          <i class="num down">卖 ${fmtAmount(c.burst_sell)}</i>
          <em>均放量 ${c.avg_ratio ?? "--"}× · 买 ${c.buy_days} 天 / 卖 ${c.sell_days} 天</em>
        </span>`).join("")}</div>`
      : "";
  }
}

let etfFlowSeq = 0;
let etfHistSeq = 0;
let etfHistDays = 30;
let etfPinnedDate = "";   // 用户在复盘页显式选了历史日期时，ETF 资金跟随该日期；否则用「当天」（盘中实时）

function renderEtfFlow(d) {
  const meta = $("#rv-etf-meta");
  if (meta) {
    meta.textContent = `${d.date}${d.asof ? " · 更新 " + String(d.asof).slice(11, 16) : ""}${d.shares_from ? " · 份额记录自 " + d.shares_from : ""}`;
  }
  const notes = $("#rv-etf-notes");
  if (notes) {
    if (d.notes && d.notes.length) {
      notes.hidden = false;
      notes.innerHTML = d.notes.map(n => `<span>${esc(n)}</span>`).join("");
    } else notes.hidden = true;
  }
  $("#rv-etf-summary").innerHTML = rvEtfSummaryHTML(d);
  $("#rv-etf-timeline").innerHTML = rvEtfTimelineHTML(d.timeline);
  $("#rv-etf-table").innerHTML = rvEtfTableHTML(d.items);
}

async function loadEtfFlow(force = false) {
  const box = $("#rv-etf-summary");
  if (!box) return;
  const seq = ++etfFlowSeq;
  box.innerHTML = `<div class="rv-sub-note">加载中…</div>`;
  try {
    const q = new URLSearchParams();
    if (etfPinnedDate) q.set("date", etfPinnedDate);
    if (force) q.set("refresh", "1");
    const d = await api("/api/review/etf-flow" + (q.toString() ? "?" + q.toString() : ""));
    if (seq !== etfFlowSeq) return;
    renderEtfFlow(d);
    loadEtfFlowHistory();
  } catch (e) {
    if (seq !== etfFlowSeq) return;
    $("#rv-etf-meta").textContent = "";
    $("#rv-etf-timeline").innerHTML = "";
    $("#rv-etf-table").innerHTML = "";
    box.innerHTML = `<div class="rv-empty">${esc(e.message || "ETF 资金数据加载失败")}</div>`;
  }
}

async function loadEtfFlowHistory() {
  const box = $("#rv-etf-hist");
  if (!box) return;
  const seq = ++etfHistSeq;
  try {
    const q = new URLSearchParams({ days: String(etfHistDays) });
    if (etfPinnedDate) q.set("end", etfPinnedDate);
    const h = await api("/api/review/etf-flow/history?" + q.toString());
    if (seq !== etfHistSeq) return;
    rvEtfFlowHistoryHTML(h);
  } catch (e) {
    if (seq !== etfHistSeq) return;
    box.innerHTML = `<div class="rv-empty">${esc(e.message || "历史资金力度加载失败")}</div>`;
  }
}

function rvHistoryHTML(items, cur) {
  if (!items || !items.length) return `<div class="rv-empty">暂无历史复盘快照 —— 每个交易日首次打开复盘会自动留档</div>`;
  return items.map(it => `<button type="button" class="rv-hist-item${it.date === cur ? " is-active" : ""}" data-rv-date="${esc(it.date)}">
      <b class="num">${esc(it.date)}</b>
      <span>大盘 ${esc(it.market_grade || "--")}</span>
      <span>情绪 ${it.sentiment_score ?? "--"}${it.sentiment_label ? " " + esc(it.sentiment_label) : ""}</span>
      <i>${it.has_plan ? "已写计划" : "未写计划"}</i>
    </button>`).join("");
}

function renderReview(d) {
  const s1 = d.step1 || {}, s2 = d.step2 || {}, s3 = d.step3 || {}, s4 = d.step4 || {}, s5 = d.step5 || {};
  const dt = $("#rv-date");
  if (d.date) { dt.value = d.date; dt.max = d.today || d.date; }
  // 默认显示「最新复盘日」（交易日盘中=当天，休市/开盘前=上一交易日盘后）；
  // 选到更早的日期即为回看历史，给出提示与「回到最新」入口
  const isHist = !!(d.today && d.date && d.date < d.today);
  const btnToday = $("#rv-date-today");
  if (btnToday) btnToday.hidden = !isHist;
  const dateNote = $("#rv-date-note");
  if (dateNote) {
    const msgs = [];
    if (isHist) {
      msgs.push(`正在回看历史复盘 ${d.date}（最新复盘日 ${d.today}）`);
      if (s4.archived === true) msgs.push("持仓按当日留档价回放");
      else if (s4.archived === false) msgs.push("该日无持仓盈亏留档，持仓按最新行情显示");
    }
    dateNote.hidden = !msgs.length;
    dateNote.textContent = msgs.join(" · ");
  }
  $("#rv-asof").textContent = d.asof ? `数据截至 ${d.asof}${d.cached ? " · 快照" : " · 刚刚更新"}` : "";
  const notes = $("#rv-notes");
  if (d.notes && d.notes.length) {
    notes.hidden = false;
    notes.innerHTML = d.notes.map(n => `<span>${esc(n)}</span>`).join("");
  } else notes.hidden = true;
  $("#rv-overview").innerHTML = rvOverviewHTML(d);

  const g = s1.grade || {};
  $("#rv-grade").innerHTML = `<span class="rv-pill rv-pill-lg rv-${g.cls || "flat"}">${esc(g.label || "--")}</span>`;
  $("#rv-indices").innerHTML = rvIndicesHTML(s1.indices);
  $("#rv-us").innerHTML = (s1.us_indices || []).length
    ? `<span class="rv-us-cap">美股隔夜</span>` + s1.us_indices.map(i => `<span class="rv-us-item"><em>${esc(i.name)}</em><b class="num">${fmtPrice(i.price)}</b><i class="num ${chgClass(i.change_pct)}">${fmtSigned(i.change_pct)}</i></span>`).join("")
    : "";
  $("#rv-breadth").innerHTML = rvBreadthHTML(s1.breadth);
  $("#rv-step1-reasons").innerHTML = rvReasonsHTML(g.reasons);

  const cands = s2.candidates || [];
  $("#rv-mainline-count").innerHTML = `<span class="rv-pill rv-pill-lg rv-${cands.length ? "up" : "flat"}">${cands.length} 个候选</span>`;
  $("#rv-candidates").innerHTML = rvCandidatesHTML(cands);
  $("#rv-mainline-concl").textContent = s2.conclusion || "";
  $("#rv-ind-table").innerHTML = rvBoardTableHTML((s2.industries || []).slice(0, 8), "行业板块数据暂不可用");
  $("#rv-con-table").innerHTML = rvBoardTableHTML((s2.concepts || []).slice(0, 8), "概念板块数据暂不可用");
  $("#rv-losers").innerHTML = (s2.losers || []).length
    ? `<span class="rv-us-cap">领跌行业</span>` + s2.losers.map(b => `<span class="rv-chip"><b>${esc(b.name)}</b><i class="num ${chgClass(b.chg)}">${fmtSigned(b.chg)}</i></span>`).join("")
    : "";

  const t = s3.temperature || {};
  $("#rv-temp-head").innerHTML = `<span class="rv-pill rv-pill-lg rv-${t.cls || "flat"}">${esc(t.label || "--")}${t.score != null ? " · " + t.score : ""}</span>`;
  $("#rv-temp").innerHTML = rvTempHTML(t);
  $("#rv-ladder").innerHTML = rvLadderHTML(s3);
  $("#rv-high").innerHTML = rvHighHTML(s3.high);
  $("#rv-prevzt").innerHTML = rvPrevZtHTML(s3.prev_zt);
  $("#rv-pools").innerHTML = rvPoolsHTML(s3);
  $("#rv-step3-reasons").innerHTML = rvReasonsHTML(t.reasons);

  const hs = s4.summary || {};
  $("#rv-hold-summary").innerHTML = rvHoldSummaryHTML(hs);
  // 历史日期的持仓状态按留档回放，不代表此刻真实状态，给出提示
  const holdNote = $("#rv-hold-date-note");
  if (holdNote) {
    const txt = !isHist ? ""
      : s4.archived === true ? `以下持仓为 ${d.date} 当日留档价回放（非实时）`
      : s4.archived === false ? `${d.date} 无持仓盈亏留档，以下为最新行情（非当日数据）` : "";
    holdNote.textContent = txt;
    holdNote.hidden = !txt;
  }
  /* 持仓列表整块重建：记下展开的编辑表单（输入值 / 焦点 / 光标）并在重建后
     还原——60s 自动刷新不再关掉正在编辑的表单、冲掉改到一半的止损价 */
  const rvKey = f => f.dataset.editForm;
  const editSnap = snapshotForms("#rv-holdings", ".rv-hold-edit", rvKey);
  $("#rv-holdings").innerHTML = rvHoldingsHTML(s4.holdings || []);
  restoreForms("#rv-holdings", ".rv-hold-edit", editSnap, rvKey);
  pnlHistData = s4.pnl_history || { items: [] };
  $("#rv-hold-pnl").innerHTML = rvHoldPnlHTML(s4);
  applyHoldDefaults(s4.defaults || {});

  $("#rv-suggest").innerHTML = rvSuggestHTML(s5.suggestions);
  /* 计划与笔记：只写「干净」的字段。之前每次渲染（含 60s 自动刷新）都把
     已保存的内容盖回去，正在写的计划不到一分钟就被冲掉 */
  const plan = s5.plan || {};
  setValIfClean($("#rv-plan-summary"), plan.summary || "");
  setValIfClean($("#rv-plan-watch"), plan.watch_items || "");
  setValIfClean($("#rv-plan-if"), plan.if_then || "");
  const pn = plan.notes || {};
  $$("#panel-review [data-note]").forEach(el => { setValIfClean(el, pn[el.dataset.note] || ""); });
}

/* 复盘加载序号：当日快照过期时要重采，请求可能很慢；用户此时点了历史日期
   （缓存秒回），慢请求晚到会把页面又拉回当天，而 ETF 区块还停在历史日期 */
let reviewSeq = 0;
async function loadReview(refresh = false) {
  const seq = ++reviewSeq;
  const q = new URLSearchParams();
  if (reviewDate) q.set("date", reviewDate);
  if (refresh) q.set("refresh", "1");
  let data;
  try {
    data = await api("/api/review" + (q.toString() ? "?" + q.toString() : ""));
  } catch (e) {
    if (seq !== reviewSeq) return;     // 已被更新的请求取代：过期的失败不提示、不回滚日期
    throw e;
  }
  if (seq !== reviewSeq) return;
  reviewState = data;
  reviewDate = data.date;
  renderReview(data);
  loadReviewHistory();
  loadMainlineHistory();
  loadEtfFlow(refresh);
  if (pnlHistDays !== 14) loadPnlHistory();   // 保持用户选的统计区间
}

async function loadReviewHistory() {
  try {
    const r = await api("/api/review/history?limit=30");
    $("#rv-history").innerHTML = rvHistoryHTML(r.items || [], reviewDate);
  } catch (_) { /* 历史加载失败不阻塞当前复盘 */ }
}

async function saveReviewPlan() {
  const msg = $("#rv-plan-msg");
  msg.hidden = true;
  const notes = {};
  $$("#panel-review [data-note]").forEach(el => { notes[el.dataset.note] = el.value; });
  const body = {
    date: reviewDate,
    summary: $("#rv-plan-summary").value,
    watch_items: $("#rv-plan-watch").value,
    if_then: $("#rv-plan-if").value,
    notes,
  };
  try {
    await api("/api/review/plan", { method: "PUT", body });
    // 保存成功：值仍等于刚保存内容的字段才算「干净」（期间又改过的不算），
    // 之后的自动刷新才会用服务端内容覆盖它们
    const saved = { "#rv-plan-summary": body.summary, "#rv-plan-watch": body.watch_items,
                    "#rv-plan-if": body.if_then };
    Object.keys(saved).forEach(sel => {
      const el = $(sel);
      if (el && el.value === saved[sel]) delete el.dataset.dirty;
    });
    $$("#panel-review [data-note]").forEach(el => {
      if (el.value === notes[el.dataset.note]) delete el.dataset.dirty;
    });
    msg.textContent = "已保存";
    msg.classList.add("ok");
    msg.hidden = false;
    loadReviewHistory();
    setTimeout(() => { msg.hidden = true; }, 2600);
  } catch (e) {
    msg.textContent = e.message;
    msg.classList.remove("ok");
    msg.hidden = false;
  }
}

function initReview() {
  const panel = $("#panel-review");
  if (!panel) return;
  $("#rv-refresh").addEventListener("click", async () => {
    const btn = $("#rv-refresh");
    btn.classList.add("busy");
    try { await loadReview(true); toast("已重新取数"); }
    catch (e) { toast(e.message, true); }
    finally { setTimeout(() => btn.classList.remove("busy"), 450); }
  });
  $("#rv-date").addEventListener("change", e => {
    const v = e.target.value;
    if (!v) return;
    reviewDate = v;
    etfPinnedDate = v;
    loadReview().catch(err => {
      toast(err.message, true);
      reviewDate = reviewState ? reviewState.date : "";
      etfPinnedDate = reviewDate;
      if (reviewState) renderReview(reviewState);
    });
  });
  const btnToday = $("#rv-date-today");
  if (btnToday) btnToday.addEventListener("click", () => {
    reviewDate = "";
    etfPinnedDate = "";
    pnlOpen.clear();
    loadReview().catch(err => toast(err.message, true));
  });
  const costInp = $("#rv-hold-form [name=cost]");
  if (costInp) costInp.addEventListener("input", rvUpdateCostPreview);
  $("#rv-plan-save").addEventListener("click", saveReviewPlan);
  $$("#rv-ml-range [data-days]").forEach(btn => btn.addEventListener("click", () => {
    $$("#rv-ml-range [data-days]").forEach(b => b.classList.toggle("is-active", b === btn));
    loadMainlineHistory(Number(btn.dataset.days));
  }));
  $$("#rv-etf-range [data-days]").forEach(btn => btn.addEventListener("click", () => {
    $$("#rv-etf-range [data-days]").forEach(b => b.classList.toggle("is-active", b === btn));
    etfHistDays = Number(btn.dataset.days);
    loadEtfFlowHistory();
  }));
  const etfWrap = $("#rv-etf"), etfToggle = $("#rv-etf-toggle");
  if (etfWrap && etfToggle) {
    const applyEtfCollapsed = collapsed => {
      etfWrap.classList.toggle("is-collapsed", collapsed);
      etfToggle.setAttribute("aria-expanded", String(!collapsed));
    };
    let collapsed = false;
    try { collapsed = localStorage.getItem("rvEtfCollapsed") === "1"; } catch (_) { /* 隐私模式忽略 */ }
    applyEtfCollapsed(collapsed);
    etfToggle.addEventListener("click", () => {
      collapsed = !etfWrap.classList.contains("is-collapsed");
      applyEtfCollapsed(collapsed);
      try { localStorage.setItem("rvEtfCollapsed", collapsed ? "1" : "0"); } catch (_) { /* ignore */ }
    });
  }
  $("#rv-hold-form").addEventListener("submit", async e => {
    e.preventDefault();
    const msg = $("#rv-hold-msg");
    msg.hidden = true;
    const fd = new FormData(e.target);
    const body = {
      market: fd.get("market") || "cn_stock",
      code: String(fd.get("code") || "").trim(),
      cost: formNum(fd, "cost"), shares: formNum(fd, "shares"),
      stop_loss: formNum(fd, "stop_loss"), take_profit: formNum(fd, "take_profit"),
      thesis: String(fd.get("thesis") || "").trim(),
    };
    if (!body.code) { msg.textContent = "请填写代码"; msg.hidden = false; return; }
    const btn = $("#rv-hold-add");
    btn.disabled = true;
    try {
      const r = await api("/api/review/holdings", { method: "POST", body });
      e.target.reset();
      await loadReview();
      toast(r && r.watchlist_added ? "已添加持仓，并同步到自选"
        : r && r.watchlist_error ? `已添加持仓（自选同步失败：${r.watchlist_error}）`
        : "已添加持仓");
    } catch (err) {
      msg.textContent = err.message;
      msg.hidden = false;
    } finally { btn.disabled = false; }
  });
  panel.addEventListener("click", async e => {
    const pnlRange = e.target.closest("[data-pnl-days]");
    if (pnlRange) { loadPnlHistory(Number(pnlRange.dataset.pnlDays)); return; }
    const pnlRow = e.target.closest("[data-pnl-date]");
    if (pnlRow) {
      const ds = pnlRow.dataset.pnlDate;
      if (pnlOpen.has(ds)) pnlOpen.delete(ds); else pnlOpen.add(ds);
      const box = $("#rv-pnl-hist");
      if (box) box.innerHTML = rvPnlHistHTML(pnlHistData || { items: [] });
      return;
    }
    const recalc = e.target.closest("[data-rv-recalc]");
    if (recalc) {
      const form = recalc.closest(".rv-hold-edit");
      if (!form) return;
      const cost = form.querySelector('[name="cost"]').value;
      const [sl, tp] = rvDefaultStopTake(cost);
      if (sl == null) { toast("请先填写成本价", true); return; }
      form.querySelector('[name="stop_loss"]').value = sl;
      form.querySelector('[name="take_profit"]').value = tp;
      toast(`已按默认 -${holdDefaults.stop_loss_pct}% / +${holdDefaults.take_profit_pct}% 重算`);
      return;
    }
    const hist = e.target.closest("[data-rv-date]");
    if (hist) {
      reviewDate = hist.dataset.rvDate;
      etfPinnedDate = reviewDate;
      loadReview().catch(err => toast(err.message, true));
      return;
    }
    const edit = e.target.closest("[data-rv-edit]");
    if (edit) {
      const form = $(".rv-hold-edit", edit.closest(".rv-hold"));
      if (form) form.hidden = !form.hidden;
      return;
    }
    const del = e.target.closest("[data-rv-del]");
    if (del) {
      const row = del.closest(".rv-hold");
      armIcon(del, "", async () => {
        row.classList.add("removing");
        try {
          await api(`/api/review/holdings/${del.dataset.rvDel}`, { method: "DELETE" });
          toast("已删除持仓");
          await loadReview();
        } catch (err) { warn(err); row.classList.remove("removing"); }
      });
    }
  });
  panel.addEventListener("submit", async e => {
    const form = e.target.closest("[data-edit-form]");
    if (!form) return;
    e.preventDefault();
    const fd = new FormData(form);
    try {
      // 止损 / 止盈没改动就不传：后端靠「未传」识别自动生成的值，改成本价时
      // 才会跟着重算（手工改过 / 清空的照旧保持）
      await api(`/api/review/holdings/${form.dataset.editForm}`, {
        method: "PATCH",
        body: withStopTakeIfChanged({
          cost: formNum(fd, "cost"), shares: formNum(fd, "shares"),
          thesis: String(fd.get("thesis") || "").trim(), note: String(fd.get("note") || "").trim(),
        }, form, JSON.parse(form.dataset.orig || "{}")),
      });
      toast("已保存");
      form.hidden = true;        // 保存成功：表单收起（重渲染时不再还原）
      clearDirty(form);
      await loadReview();
    } catch (err) { warn(err); }
  });
  const defSave = $("#rv-def-save");
  if (defSave) {
    defSave.addEventListener("click", async () => {
      const msg = $("#rv-def-msg");
      const sl = Number($("#rv-def-sl").value), tp = Number($("#rv-def-tp").value);
      if (!(sl > 0) || !(tp > 0)) { toast("默认止损/止盈比例需大于 0", true); return; }
      defSave.disabled = true;
      try {
        const saved = await api("/api/review/holdings/defaults", {
          method: "PUT", body: { stop_loss_pct: sl, take_profit_pct: tp },
        });
        delete $("#rv-def-sl").dataset.dirty;
        delete $("#rv-def-tp").dataset.dirty;
        applyHoldDefaults(saved);
        msg.textContent = `已保存：止损 -${saved.stop_loss_pct}% / 止盈 +${saved.take_profit_pct}%`;
        toast("已保存默认止损/止盈");
      } catch (err) { toast(err.message, true); }
      finally { defSave.disabled = false; }
    });
  }
}

/* ---------------- routing ---------------- */
let currentNav = "dashboard";
function nav(name) {
  if (name === currentNav) return;
  if (name === "admin" && (!me || me.role !== "admin")) return;
  if (name !== "detail") {
    detailSeq++;      // 离开详情页：在途的详情 / 日K / 分时响应作废（否则晚到会把背景切回详情曲线）
    detailSeries = null;
  }
  if (name !== "detail") prevNav = currentNav === "detail" ? prevNav : currentNav;
  // 离开复盘页：清掉已加载标记，自选页改持仓时不再顺带刷新隐藏的复盘面板；
  // 在途的复盘请求同样作废
  if (name !== "review") { reviewSeq++; reviewState = null; }
  currentNav = name;
  const from = $(`.panel.is-active`);
  const to = $(`#panel-${name}`);
  switchView(from, to);
  $$(".rail-item, .tab").forEach(b => b.classList.toggle("is-active", b.dataset.nav === name));
  // 各面板加载失败要给出提示：不 catch 的话面板停在旧内容且毫无反馈
  if (name === "dashboard") { loadDashboard().catch(warn); loadEvents().catch(warn); }
  if (name === "watchlist") loadWatchlist().catch(warn);
  if (name === "review") {
    reviewDate = "";       // 每次进入复盘页都回到默认显示日（当天 / 上一交易日）
    etfPinnedDate = "";
    pnlOpen.clear();
    loadReview().catch(warn);
  }
  if (name === "logs") loadRuns().catch(warn);
  if (name === "admin") { loadAdmin().catch(warn); loadMailSettings(); }
  history.replaceState(null, "", "#/" + name);
}
function openDetail(id) {
  if (currentNav !== "detail") prevNav = currentNav;
  currentNav = "detail";
  const from = $(".panel.is-active");
  const to = $("#panel-detail");
  if (from !== to) switchView(from, to);
  $$(".rail-item, .tab").forEach(b => b.classList.remove("is-active"));
  history.replaceState(null, "", "#/detail/" + id);
  loadDetail(id);
}
function initNav() {
  $$("[data-nav]").forEach(b => b.addEventListener("click", () => nav(b.dataset.nav)));
  /* 不在这里按 location.hash 路由：未登录时会把 /api/review 等打出去吃 401，
     登录表单上先弹一个「未登录」红条。hash 路由统一由登录后的 boot() 处理 */
}

/* ---------------- change password ---------------- */
function initPassword() {
  const dlg = $("#pw-dialog");
  const errEl = $("#pw-error");
  $("#btn-password").addEventListener("click", () => {
    $("#pw-form").reset();
    $("#email-form").reset();
    errEl.hidden = true;
    if (me && me.email) $('input[name="notify_email"]').value = me.email;
    dlg.hidden = false;
  });
  $("#email-save").addEventListener("click", async () => {
    const em = $('input[name="notify_email"]').value.trim();
    const msg = $("#email-msg");
    msg.classList.remove("info"); msg.hidden = true;
    try {
      const r = await api("/api/me/email", { method: "POST", body: { email: em } });
      me.email = r.email;
      msg.textContent = r.email ? "通知邮箱已保存" : "通知邮箱已清除";
      msg.classList.add("info"); msg.hidden = false;
    } catch (err) {
      msg.textContent = err.message; msg.hidden = false;
    }
  });
  $("#email-test").addEventListener("click", async () => {
    const msg = $("#email-msg");
    msg.classList.remove("info"); msg.hidden = true;
    try {
      await api("/api/test-email", { method: "POST" });
      msg.textContent = "测试邮件已发送——查收邮箱确认";
      msg.classList.add("info"); msg.hidden = false;
    } catch (err) {
      msg.textContent = err.message; msg.hidden = false;
    }
  });
  $("#pw-close").addEventListener("click", () => { dlg.hidden = true; });
  dlg.addEventListener("click", e => { if (e.target === dlg) dlg.hidden = true; });
  $("#pw-form").addEventListener("submit", async e => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const nw = fd.get("new_password") || "";
    if (nw !== (fd.get("confirm") || "")) {
      errEl.textContent = "两次输入的新密码不一致";
      errEl.classList.remove("info");
      errEl.hidden = false;
      return;
    }
    try {
      await api("/api/change-password", {
        method: "POST",
        body: { old_password: fd.get("old_password") || "", new_password: nw },
      });
      dlg.hidden = true;
      me = null;
      showAuth();
      toast("密码已修改，请用新密码登录");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("info");
      errEl.hidden = false;
    }
  });
}

/* ---------------- boot ---------------- */
async function boot() {
  try {
    me = await api("/api/me");
  } catch (e) {
    showAuth();
    return;
  }
  showApp();
  const dm = (location.hash || "").match(/^#\/detail\/(\d+)/);
  const h = (location.hash || "").replace("#/", "");
  const isAdmin = me && me.role === "admin";
  $$(".admin-only").forEach(el => { el.hidden = !isAdmin; });
  syncRunOnce();   /* 「立即检测」按钮只在管理员登录时出现 */
  const valid = ["dashboard", "watchlist", "review", "logs", "guide", ...(isAdmin ? ["admin"] : [])];
  currentNav = valid.includes(h) ? h : "dashboard";
  $$(".panel").forEach(p => p.classList.remove("is-active"));
  $(`#panel-${dm ? "detail" : currentNav}`).classList.add("is-active");
  $$(".rail-item, .tab").forEach(b => b.classList.toggle("is-active", b.dataset.nav === currentNav));
  if (currentNav === "dashboard" && !dm) renderSkeleton();
  startIntraday();
  await Promise.all([loadDashboard(), loadEvents()]).catch(warn);
  if (currentNav === "watchlist") loadWatchlist().catch(warn);
  if (currentNav === "review") loadReview().catch(warn);
  if (currentNav === "logs") loadRuns().catch(warn);
  if (currentNav === "admin") loadAdmin().catch(warn);
  if (currentNav === "admin") loadMailSettings();
  startQuotes();
  if (dm) openDetail(dm[1]);
}

function initChrome() {
  $("#dash-groups").addEventListener("click", e => {
    const item = e.target.closest(".item");
    if (item && item.dataset.iid) openDetail(item.dataset.iid);
  });
  $$("#dash-filter .seg-btn").forEach(b => b.addEventListener("click", () => {
    const f = b.dataset.filter;
    if (f === "all") { dashSel = null; applyDashFilter(); return; }
    if (dashSel === null) { dashSel = new Set([f]); applyDashFilter(); return; }
    if (dashSel.has(f)) {
      dashSel.delete(f);
      dashSel = dashSel.size ? dashSel : null;   // 全取消 = 全部
    } else {
      dashSel.add(f);
    }
    applyDashFilter();
  }));
  $("#detail-back").addEventListener("click", () => nav(prevNav || "dashboard"));
  addEventListener("resize", () => {
    if (currentNav !== "detail") return;
    if (intradayState) renderIntraday();
    if (!chartState) return;
    syncChartBox(chartState);
    renderChart(chartState._p == null ? 1 : chartState._p);
  });
  $("#btn-logout").addEventListener("click", async () => {
    await api("/api/logout", { method: "POST" }).catch(() => {});
    me = null;
    $$(".admin-only").forEach(el => { el.hidden = true; });
    if (currentNav === "admin") currentNav = "dashboard";
    showAuth();
  });
  $("#btn-refresh").addEventListener("click", async () => {
    const btn = $("#btn-refresh");
    btn.classList.add("busy");
    try {
      await refreshCurrent();
    } finally {
      setTimeout(() => btn.classList.remove("busy"), 450);
    }
  });
  setInterval(() => {
    if (!document.hidden && me) refreshCurrent().catch(() => {});
  }, 60000);
}
async function refreshCurrent() {
  if (imeComposing) return;     // 输入法组字中：重渲染会打断组字，这一轮跳过
  if (currentNav === "detail" && detailItem) {
    /* 详情页刷新要刷详情自己的四块内容：之前落到 else 分支只拉日志，
       图与分时看起来"刷新没反应" */
    const id = detailItem.id;
    await loadDetail(id);
  }
  else if (currentNav === "dashboard") await Promise.all([loadDashboard(), loadEvents()]);
  else if (currentNav === "watchlist") await loadWatchlist();
  else if (currentNav === "review") await loadReview();
  else if (currentNav === "admin") await loadAdmin();
  else if (currentNav === "guide") { /* 静态说明页，无需刷新 */ }
  else await loadRuns();
}

/* run-once (logs view) —— 管理员专用：后端 /api/run-once 已收紧为 admin 依赖 */
let runOnceBtn = null;
function syncRunOnce() {
  const head = $("#panel-logs .sec-head");
  if (!head) return;
  const isAdmin = !!(me && me.role === "admin");
  if (!isAdmin) {   /* 普通用户不挂按钮（接口也会 403） */
    if (runOnceBtn) { runOnceBtn.remove(); runOnceBtn = null; }
    return;
  }
  if (runOnceBtn) return;
  const btn = document.createElement("button");
  btn.className = "btn-magnetic sm";
  btn.innerHTML = `<span class="ic">${iconSvg("arrow-right")}</span><span>立即检测</span>`;
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    toast("检测运行中……");
    try {
      const r = await api("/api/run-once", { method: "POST" });
      toast(r.status === "ok" ? `检测完成：${r.decision === "wake" ? "有唤醒事件" : "静默"} · ${r.reason || ""}`
        : r.status === "skipped" ? "当前不在交易窗口（已强制运行）" : `错误：${r.reason}`);
      loadRuns();
    } catch (e) { toast(e.message, true); }
    finally { btn.disabled = false; }
  });
  head.appendChild(btn);
  runOnceBtn = btn;
  magnetic(".btn-magnetic");   /* 新按钮同样挂磁吸（已去重） */
}

/* ---------------- start ---------------- */
hydrateIcons(document);
startBackdrop();
initAuth();
initNav();
initAddForm();
initChrome();
initReview();
initMailSettings();
initPassword();
renderChips();
magnetic(".btn-magnetic");
positionTabInk();
if (document.fonts && document.fonts.ready) document.fonts.ready.then(positionTabInk);
boot();
