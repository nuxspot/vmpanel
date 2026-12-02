// VMPanel — SPA sin dependencias. Rutas por hash (#/...).
"use strict";

const $ = (sel, el = document) => el.querySelector(sel);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const app = $("#app");
let ME = null;
let timers = [];

// ---------------- utilidades ----------------
async function api(method, path, body) {
  const res = await fetch("/api" + path, {
    method, credentials: "same-origin",
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  if (res.status === 401 && path !== "/auth/login") { ME = null; location.hash = "#/login"; throw new Error("sesión expirada"); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    let msg = data.detail;
    if (Array.isArray(msg)) msg = msg.map((d) => `${d.loc?.slice(-1)[0]}: ${d.msg}`).join("; ");
    else if (msg && Array.isArray(msg.errors)) msg = msg.errors.join(" · ");
    throw new Error(msg || res.statusText);
  }
  return data;
}

function toast(msg, err = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (err ? " err" : "");
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.add("hidden"), Math.max(4000, msg.length * 70));  // tiempo para leerlo
}

function modal(html) {
  $("#modal-box").innerHTML = html;
  $("#modal").classList.remove("hidden");
  return $("#modal-box");
}
function closeModal() { $("#modal").classList.add("hidden"); }
$("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });

const fmtMB = (mb) => (mb >= 1024 ? (mb / 1024).toFixed(mb % 1024 ? 1 : 0) + " GB" : mb + " MB");
const fmtBytes = (b) => {
  if (b == null) return "—";
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
  while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return b.toFixed(i ? 1 : 0) + " " + u[i];
};
const LABELS = { running: "encendido", stopped: "apagado", creating: "creando", reinstalling: "reinstalando", deleting: "eliminando",
  error: "error", suspended: "suspendido", paused: "pausado", crashed: "caído", pending: "pendiente", done: "completada", failed: "fallida", admin: "admin",
  restoring: "aplicando cambios", resizing: "cambiando plan", migrating: "migrando", rescuing: "modo rescate…", ready: "listo", reverting: "revirtiendo", manual: "manual", auto: "automático" };
const badge = (s, extra = "", label) => `<span class="badge ${esc(s)} ${extra}">${esc(label || LABELS[s] || s)}</span>`;
const LOCALE = "es-ES";
const BUSY_STATES = ["creating", "reinstalling", "deleting", "restoring", "resizing", "migrating", "rescuing"];
const fmtDate = (s) => new Date(s).toLocaleString(LOCALE);
const vmBadges = (v) => (v.suspended ? badge("suspended", "", v.suspend_reason === "traffic" ? "suspendido (tráfico)" : "suspendido") : badge(v.status, "live"))
  + (v.throttled ? " " + badge("pending", "", "velocidad limitada") : "");
const MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"];
const monthName = (key) => { const [y, m] = key.split("-").map(Number); return `${MONTHS[m - 1]} ${y}`; };
// "2026-11-15" -> "15 nov" (con año si no es el actual)
const fmtDay = (iso, year = false) => new Date(iso + "T00:00:00").toLocaleDateString(LOCALE,
  { day: "numeric", month: "short", ...(year || Number(iso.slice(0, 4)) !== new Date().getFullYear() ? { year: "numeric" } : {}) });
// título de un ciclo de tráfico: el mes natural si empieza el día 1; si no, sus fechas
const periodName = (t) => t.billing_day === 1 ? monthName(t.period_start.slice(0, 7))
  : `${fmtDay(t.period_start)} – ${fmtDay(t.period_end)}`;
const fmtGB = (b) => (b >= 1024 ** 4 ? (b / 1024 ** 4).toFixed(2) + " TB" : (b / 1024 ** 3).toFixed(b >= 100 * 1024 ** 3 ? 0 : 1) + " GB");

// Barras apiladas por día (entrada abajo, salida arriba). Un solo eje, rejilla tenue, tooltip por día.
function trafficChart(days) {
  const max = Math.max(...days.map((d) => d.in + d.out), 3072);  // sin tráfico: escala de 1 KB (no «1 B» repetido)
  // escala "bonita" en la misma unidad que se muestra (KB/MB/GB/TB, base 1024): 1, 2, 2.5 o 5 × 10^n
  const raw = max / 3, unit = 1024 ** Math.max(0, Math.min(4, Math.floor(Math.log(raw) / Math.log(1024))));
  const r = raw / unit, pow = 10 ** Math.floor(Math.log10(r));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * pow).find((v) => v >= r) * unit;
  const top = step * 3;
  const grid = [1, 2, 3].map((i) => `<div class="gl" style="bottom:${(i / 3) * 100}%"><span>${fmtBytes(step * i).replace(".0 ", " ")}</span></div>`).join("");
  const cols = days.map((d, i) => {
    const hin = (d.in / top) * 100, hout = (d.out / top) * 100;
    const segs = (hout > 0 ? `<div class="seg out top" style="height:${hout}%"></div>` : "")
      + (hin > 0 ? `<div class="seg in ${hout > 0 ? "" : "top"}" style="height:${hin}%"></div>` : "");
    return `<div class="col" data-i="${i}" aria-label="${esc(d.day)}">${segs}</div>`;
  }).join("");
  const labels = days.map((d, i) => `<span>${(i + 1) % 5 === 0 || i === 0 ? Number(d.day.slice(8)) : ""}</span>`).join("");
  return `<div class="chart" role="img" aria-label="Tráfico diario del mes">${grid}<div class="baseline"></div><div class="cols">${cols}</div></div><div class="xaxis">${labels}</div>`;
}

// ---------------- gráficas de líneas (rendimiento) ----------------
const PERF_RANGES = [["1h", "1 h"], ["6h", "6 h"], ["24h", "24 h"], ["7d", "7 días"], ["30d", "30 días"], ["1y", "1 año"]];
const fmtRate = (b) => fmtBytes(Math.round(b)) + "/s";
const fmtBits = (bytesPerSec) => {
  const b = bytesPerSec * 8;
  return b >= 1e9 ? (b / 1e9).toFixed(2) + " Gbit/s" : b >= 1e6 ? (b / 1e6).toFixed(1) + " Mbit/s" : b >= 1e3 ? (b / 1e3).toFixed(0) + " kbit/s" : Math.round(b) + " bit/s";
};
// techo «bonito» para 3 líneas de cuadrícula: 1, 2, 2.5 o 5 × 10^n por paso
// unit: 1024 para bytes (se muestran en KB/MB/GB binarios), 1000 para bits, 1 para valores sin unidad
function niceTop(max, unit = 1) {
  if (!(max > 0)) return 1;
  const raw = max / 3;
  const u = unit > 1 ? unit ** Math.max(0, Math.floor(Math.log(raw) / Math.log(unit))) : 1;
  const r = raw / u, pow = 10 ** Math.floor(Math.log10(r));
  const v = [1, 2, 2.5, 5, 10].map((m) => m * pow).find((x) => x >= r);
  return (unit > 1 && v >= 1000 ? u * unit : v * u) * 3;  // «1000 KB» -> 1 MB
}
// cfg: { series: [{ key, label, color }], points: [{ t, ... }], from, to, step, top?, fmt, fmtAxis?, timeFmt, showMax? }
function lineChart(cfg) {
  if (!cfg.points.length) return `<div class="lc-empty">Sin datos en este periodo. Se recogen cada minuto mientras el servidor está encendido.</div>`;
  const W = 1000, H = 1000, span = cfg.to - cfg.from;
  const peak = Math.max(...cfg.points.flatMap((p) => cfg.series.map((s) => p[s.key])));
  const top = cfg.top || (cfg.bits ? niceTop(peak * 8, 1000) / 8 : niceTop(peak, cfg.unit || 1));
  cfg._top = top;
  const X = (t) => ((t - cfg.from) / span) * W, Y = (v) => H - (Math.min(v, top) / top) * H;
  const paths = cfg.series.map((s) => {
    let d = "", prev = null;
    for (const p of cfg.points) {  // hueco si faltan puntos (VM apagada): la línea se corta
      d += `${prev === null || p.t - prev > cfg.step * 2.5 ? "M" : "L"}${X(p.t).toFixed(1)},${Y(p[s.key]).toFixed(1)}`;
      prev = p.t;
    }
    return `<path d="${d}" style="stroke:${s.color}"/>`;
  }).join("");
  const fa = cfg.fmtAxis || cfg.fmt;
  const grid = [1, 2, 3].map((i) => `<div class="gl" style="bottom:${(i / 3) * 100}%"><span>${esc(fa((top * i) / 3))}</span></div>`).join("");
  const ticks = [0, 1 / 3, 2 / 3, 1].map((f) => `<span style="left:${f * 100}%">${esc(cfg.timeFmt(cfg.from + f * span))}</span>`).join("");
  return `<div class="lc"><div class="lc-plot">${grid}<div class="base"></div>
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">${paths}</svg>
      <div class="lc-x hidden"></div>${cfg.series.map(() => `<div class="lc-dot hidden"></div>`).join("")}
      <div class="lc-hover" tabindex="0" role="img" aria-label="${esc(cfg.aria || "")}"></div></div>
    <div class="lc-axis">${ticks}</div></div>`;
}
function bindLineChart(root, cfg) {
  const hov = root.querySelector(".lc-hover"); if (!hov) return;
  const xl = root.querySelector(".lc-x"), dots = [...root.querySelectorAll(".lc-dot")];
  let tip = document.querySelector(".tip");
  if (!tip) { tip = document.createElement("div"); tip.className = "tip hidden"; document.body.appendChild(tip); }
  const pts = cfg.points, span = cfg.to - cfg.from;
  let idx = pts.length - 1;
  const nearest = (t) => {  // búsqueda binaria del punto más cercano en el tiempo
    let lo = 0, hi = pts.length - 1;
    while (lo < hi) { const m = (lo + hi) >> 1; if (pts[m].t < t) lo = m + 1; else hi = m; }
    return lo > 0 && Math.abs(pts[lo - 1].t - t) < Math.abs(pts[lo].t - t) ? lo - 1 : lo;
  };
  const show = (i, clientX, clientY) => {
    idx = i; const p = pts[i]; const fx = (p.t - cfg.from) / span;
    xl.classList.remove("hidden"); xl.style.left = `${fx * 100}%`;
    cfg.series.forEach((s, k) => {
      const d = dots[k]; d.classList.remove("hidden"); d.style.left = `${fx * 100}%`;
      d.style.bottom = `${(Math.min(p[s.key], cfg._top) / cfg._top) * 100}%`; d.style.background = s.color;
    });
    tip.replaceChildren();  // texto con textContent: nunca HTML
    const h = document.createElement("b"); h.textContent = cfg.tipTime(p.t); tip.appendChild(h);
    for (const s of cfg.series) {
      const row = document.createElement("div"); row.className = "row-v";
      const key = document.createElement("i"); key.className = "line"; key.style.background = s.color;
      const v = document.createElement("b"); v.textContent = cfg.fmt(p[s.key]);
      const l = document.createElement("span");
      l.textContent = s.label + (cfg.showMax && p[s.key + "_max"] > p[s.key] ? ` · máx ${cfg.fmt(p[s.key + "_max"])}` : "");
      row.append(key, v, l); tip.appendChild(row);
    }
    tip.classList.remove("hidden");
    const r = hov.getBoundingClientRect();
    const x = clientX ?? r.left + fx * r.width, y = clientY ?? r.top + 10;
    tip.style.left = Math.min(x + 14, window.innerWidth - tip.offsetWidth - 8) + "px";
    tip.style.top = Math.max(8, y - tip.offsetHeight - 10) + "px";
  };
  const hide = () => { tip.classList.add("hidden"); xl.classList.add("hidden"); dots.forEach((d) => d.classList.add("hidden")); };
  hov.onpointermove = (e) => {
    const r = hov.getBoundingClientRect();
    const t = cfg.from + ((e.clientX - r.left) / r.width) * span;
    const i = nearest(t);
    if (Math.abs(pts[i].t - t) > Math.max(cfg.step * 2, span / 60)) return hide();  // sin datos ahí
    show(i, e.clientX, e.clientY);
  };
  hov.onpointerleave = hide; hov.onblur = hide;
  hov.onfocus = () => show(idx);
  hov.onkeydown = (e) => {
    if (e.key === "ArrowLeft" || e.key === "ArrowRight") { e.preventDefault(); show(Math.max(0, Math.min(pts.length - 1, idx + (e.key === "ArrowLeft" ? -1 : 1)))); }
    if (e.key === "Escape") hide();
  };
}

function bindChartTips(root, days) {
  let tip = document.querySelector(".tip");
  if (!tip) { tip = document.createElement("div"); tip.className = "tip hidden"; document.body.appendChild(tip); }
  root.querySelectorAll(".col").forEach((c) => {
    const d = days[Number(c.dataset.i)];
    c.onmousemove = (e) => {
      tip.innerHTML = `<b>${new Date(d.day + "T00:00:00").toLocaleDateString(LOCALE, { day: "numeric", month: "long" })}</b>
        <div><i style="background:var(--series-in)"></i>Entrada ${fmtBytes(d.in)}</div>
        <div><i style="background:var(--series-out)"></i>Salida ${fmtBytes(d.out)}</div>`;
      tip.classList.remove("hidden");
      const x = Math.min(e.clientX + 14, innerWidth - tip.offsetWidth - 8);
      tip.style.left = x + "px"; tip.style.top = (e.clientY - tip.offsetHeight - 10) + "px";
    };
    c.onmouseleave = () => tip.classList.add("hidden");
  });
}

// Formularios: lee los campos con name=..., convirtiendo números y checkboxes
function formData(form) {
  const out = {};
  for (const el of form.elements) {
    if (!el.name) continue;
    if (el.type === "checkbox") out[el.name] = el.checked;
    else if (el.type === "number") out[el.name] = el.value === "" ? null : Number(el.value);
    else if (el.dataset.int !== undefined) out[el.name] = el.value === "" ? null : Number(el.value);
    else out[el.name] = el.value === "" ? null : el.value;
  }
  return out;
}

function field(f, value) {
  const v = value ?? f.value ?? "";
  if (f.type === "checkbox")
    return `<label class="check"><input type="checkbox" name="${f.name}" ${v ? "checked" : ""}> ${esc(f.label)}</label>`;
  let input;
  if (f.options) {
    input = `<select name="${f.name}" ${f.int ? "data-int" : ""}>` +
      f.options.map((o) => `<option value="${esc(o.value)}" ${String(o.value) === String(v) ? "selected" : ""}>${esc(o.label)}</option>`).join("") +
      `</select>`;
  } else if (f.type === "textarea") {
    input = `<textarea name="${f.name}" rows="3" placeholder="${esc(f.placeholder || "")}">${esc(v)}</textarea>`;
  } else {
    input = `<input name="${f.name}" type="${f.type || "text"}" value="${esc(v)}" placeholder="${esc(f.placeholder || "")}" ${f.required ? "required" : ""}>`;
  }
  return `<div class="${f.full ? "full" : ""}"><label>${esc(f.label)}</label>${input}</div>`;
}

// Diálogo genérico de formulario. onSubmit(data) -> promesa
function formModal(title, fields, values, onSubmit, submitLabel = "Guardar") {
  const box = modal(`<h2>${esc(title)}</h2><form><div class="form-grid">${fields.map((f) => field(f, values?.[f.name])).join("")}</div>
    <div class="row" style="margin-top:18px;justify-content:flex-end"><button type="button" class="btn" data-close>Cancelar</button>
    <button class="btn primary">${esc(submitLabel)}</button></div></form>`);
  box.querySelector("[data-close]").onclick = closeModal;
  const form = box.querySelector("form");
  form.onsubmit = async (e) => {
    e.preventDefault();
    const btn = form.querySelector(".primary"); btn.disabled = true;
    try { await onSubmit(formData(form)); } catch (err) { toast(err.message, true); } finally { btn.disabled = false; }
  };
}

function showSecret(title, text) {
  const box = modal(`<h2>${esc(title)}</h2><p class="muted">Guárdala ahora: no se volverá a mostrar.</p>
    <div class="secret">${esc(text)}</div><div class="row" style="margin-top:16px;justify-content:flex-end">
    <button class="btn" data-copy>Copiar</button><button class="btn primary" data-close>Entendido</button></div>`);
  box.querySelector("[data-close]").onclick = closeModal;
  box.querySelector("[data-copy]").onclick = () => navigator.clipboard?.writeText(text).then(() => toast("Copiado"));
}

function confirmBox(text, onYes, danger = true) {
  const box = modal(`<h2>¿Confirmar?</h2><p>${esc(text)}</p><div class="row" style="justify-content:flex-end">
    <button class="btn" data-no>Cancelar</button><button class="btn ${danger ? "danger" : "primary"}" data-yes>Confirmar</button></div>`);
  box.querySelector("[data-no]").onclick = closeModal;
  box.querySelector("[data-yes]").onclick = async () => { closeModal(); try { await onYes(); } catch (e) { toast(e.message, true); } };
}

// ---------------- layout ----------------
function shell(active, content) {
  const link = (href, label) => `<a href="#${href}" class="${active === href ? "active" : ""}">${label}</a>`;
  let nav = `<div class="sec">Cliente</div>${link("/", "Mis servidores")}${link("/account", "Mi cuenta")}`;
  if (ME.is_admin) {
    nav += `<div class="sec">Administración</div>${link("/admin", "Resumen")}${link("/admin/vms", "Servidores virtuales")}
      ${link("/admin/nodes", "Nodos")}${link("/admin/plans", "Planes")}${link("/admin/templates", "Plantillas de SO")}
      ${link("/admin/ips", "Pools de IP")}${link("/admin/backups", "Backups")}${link("/admin/isos", "ISOs")}${link("/admin/storages", "Destinos de backup")}${link("/admin/traffic", "Tráfico")}${link("/admin/users", "Usuarios")}${link("/admin/tasks", "Tareas")}${link("/admin/audit", "Auditoría")}${link("/admin/settings", "Ajustes")}`;
  }
  app.innerHTML = `<div class="layout"><nav class="side"><div class="brand"><span class="dot"></span>VMPanel</div>${nav}
    <div class="foot">${esc(ME.email)}<br><a href="#" id="logout" style="padding:0;color:inherit;text-decoration:underline">Cerrar sesión</a></div></nav>
    <main class="main">${content}</main></div>`;
  $("#logout").onclick = async (e) => { e.preventDefault(); await api("POST", "/auth/logout"); ME = null; location.hash = "#/login"; };
}

// ---------------- vistas: autenticación ----------------
function viewLogin() {
  app.innerHTML = `<div class="login card"><div class="brand" style="color:var(--text);padding:0 0 14px"><span class="dot"></span>VMPanel</div>
    <form><div id="step1"><label>Email</label><input name="email" type="email" required autofocus><label>Contraseña</label>
    <input name="password" type="password" required></div>
    <div id="step2" class="hidden"><label>Código de verificación</label>
      <input name="code" inputmode="numeric" autocomplete="one-time-code" placeholder="123456">
      <p class="muted" style="font-size:12px;margin:6px 0 0">El código de 6 cifras de tu app de autenticación, o un código de recuperación.</p></div>
    <button class="btn primary" style="width:100%;margin-top:18px;justify-content:center">Entrar</button></form></div>`;
  $("form").onsubmit = async (e) => {
    e.preventDefault();
    const d = formData(e.target);
    if (!d.code) delete d.code;
    try { await api("POST", "/auth/login", d); ME = await api("GET", "/me"); location.hash = "#/"; }
    catch (err) {
      if (err.message === "2fa_required") {
        $("#step1").classList.add("hidden"); $("#step2").classList.remove("hidden"); $("input[name=code]").focus();
      } else toast(err.message, true);
    }
  };
}

function showCodes(title, codes) {
  const box = modal(`<h2>${esc(title)}</h2><p class="muted">Guárdalos en un lugar seguro. Cada uno sirve <b>una sola vez</b> para entrar si pierdes el móvil.
    No se volverán a mostrar.</p><div class="secret" style="columns:2;font-size:15px">${codes.map((c) => `<div>${esc(c)}</div>`).join("")}</div>
    <div class="row" style="justify-content:flex-end;margin-top:16px"><button class="btn" data-copy>Copiar</button><button class="btn primary" data-close>Los he guardado</button></div>`);
  box.querySelector("[data-copy]").onclick = () => navigator.clipboard?.writeText(codes.join("\n")).then(() => toast("Copiados"));
  box.querySelector("[data-close]").onclick = closeModal;
}

function renderTwoFactor() {
  const el = $("#twofa"); if (!el) return;
  el.innerHTML = ME.has_2fa
    ? `<p>${badge("done", "", "activada")} Te pediremos un código de tu app al iniciar sesión.</p>
       <p class="muted">Códigos de recuperación sin usar: <b>${ME.recovery_left}</b></p>
       <div class="row"><button class="btn" id="tf-codes">Generar códigos nuevos</button><button class="btn danger" id="tf-off">Desactivar</button></div>`
    : `<p class="muted">Protege tu cuenta con un código de tu móvil (Google Authenticator, Authy, 1Password, Bitwarden…) además de la contraseña.</p>
       <button class="btn primary" id="tf-on">Activar verificación en dos pasos</button>`;
  const confirmFields = [{ name: "password", label: "Contraseña", type: "password", full: true },
    { name: "code", label: "Código de la app (o de recuperación)", full: true }];
  if (ME.has_2fa) {
    $("#tf-off").onclick = () => formModal("Desactivar la verificación en dos pasos", confirmFields, null, async (d) => {
      await api("POST", "/me/2fa/disable", d); closeModal(); ME = await api("GET", "/me"); renderTwoFactor(); toast("2FA desactivado"); }, "Desactivar");
    $("#tf-codes").onclick = () => formModal("Códigos de recuperación nuevos", confirmFields, null, async (d) => {
      const r = await api("POST", "/me/2fa/recovery", d); ME = await api("GET", "/me"); renderTwoFactor(); showCodes("Códigos de recuperación nuevos", r.recovery_codes); }, "Generar");
  } else {
    $("#tf-on").onclick = () => formModal("Activar la verificación en dos pasos", [{ name: "password", label: "Tu contraseña actual", type: "password", full: true }], null, async (d) => {
      const r = await api("POST", "/me/2fa/setup", d);
      const box = modal(`<h2>Escanea el código</h2><p class="muted">Con tu app de autenticación. Si no puedes escanearlo, introduce esta clave a mano:</p>
        <div style="background:#fff;padding:10px;border-radius:8px;width:220px;margin:0 auto">${r.qr_svg}</div>
        <div class="secret" style="text-align:center;margin-top:10px">${esc(r.secret.replace(/(.{4})/g, "$1 ").trim())}</div>
        <form><label>Código de 6 cifras que muestra la app</label><input name="code" inputmode="numeric" autocomplete="one-time-code" required>
        <div class="row" style="justify-content:flex-end;margin-top:16px"><button type="button" class="btn" data-close>Cancelar</button><button class="btn primary">Activar</button></div></form>`);
      const svg = box.querySelector("svg"); if (svg) { svg.setAttribute("width", "200"); svg.setAttribute("height", "200"); }
      box.querySelector("[data-close]").onclick = closeModal;
      box.querySelector("form").onsubmit = async (e) => {
        e.preventDefault();
        try {
          const res = await api("POST", "/me/2fa/enable", formData(e.target));
          ME = await api("GET", "/me"); renderTwoFactor(); showCodes("2FA activado: códigos de recuperación", res.recovery_codes);
        } catch (err) { toast(err.message, true); }
      };
    }, "Continuar");
  }
}

async function renderApiKeys() {
  const el = $("#apikeys"); if (!el) return;
  const keys = await api("GET", "/me/apikeys");
  el.innerHTML = `<p class="muted" style="margin-top:0">Para usar la API desde scripts o integraciones (p. ej. WHMCS): <span class="mono">Authorization: Bearer &lt;clave&gt;</span>.
      Una clave tiene tus mismos permisos${ME.is_admin ? " (eres administrador: acceso completo)" : ""}. Documentación: <a href="/api/docs" target="_blank">/api/docs</a></p>
    ${keys.length ? `<div class="table-wrap"><table><thead><tr><th>Nombre</th><th>Clave</th><th>Permisos</th><th>Último uso</th><th></th></tr></thead><tbody>
      ${keys.map((k) => `<tr><td><b>${esc(k.name)}</b></td><td class="mono" style="font-size:12px">${esc(k.prefix)}</td>
        <td>${k.read_only ? "solo lectura" : "lectura y escritura"}${k.allowed_ips ? `<div class="muted" style="font-size:12px">desde ${esc(k.allowed_ips)}</div>` : ""}</td>
        <td class="muted" style="font-size:12px">${k.last_used_at ? fmtDate(k.last_used_at) + " · " + esc(k.last_used_ip) : "nunca"}</td>
        <td style="text-align:right"><button class="btn sm danger" data-revoke="${k.id}">Revocar</button></td></tr>`).join("")}</tbody></table></div>` : ""}
    <button class="btn primary" id="key-new" style="margin-top:10px">+ Nueva clave</button>`;
  $("#key-new").onclick = () => formModal("Nueva clave de API", [
    { name: "name", label: "Nombre (para qué es)", required: true, placeholder: "WHMCS", full: true },
    { name: "allowed_ips", label: "IPs o redes permitidas (coma; vacío = cualquiera)", placeholder: "203.0.113.5, 10.0.0.0/24", full: true },
    { name: "read_only", label: "Solo lectura", type: "checkbox" },
  ], null, async (d) => { const r = await api("POST", "/me/apikeys", d); closeModal(); showSecret(`Clave de API «${r.name}»`, r.key); renderApiKeys(); }, "Crear");
  el.querySelectorAll("[data-revoke]").forEach((b) => (b.onclick = () => confirmBox("Lo que use esta clave dejará de funcionar inmediatamente.", async () => {
    await api("DELETE", `/me/apikeys/${b.dataset.revoke}`); toast("Clave revocada"); renderApiKeys(); })));
}

function viewAccount() {
  shell("/account", `<h1>Mi cuenta</h1><div class="card" style="max-width:460px"><h2>Cambiar contraseña</h2><form>
    <label>Contraseña actual</label><input type="password" name="current_password" required>
    <label>Nueva contraseña (mín. 8)</label><input type="password" name="new_password" minlength="8" required>
    <button class="btn primary" style="margin-top:16px">Guardar</button></form></div>
    <div class="card" style="max-width:460px"><h2>Avisos por email</h2>
    <label class="check"><input type="checkbox" id="notify" ${ME.notify_email ? "checked" : ""}> Recibir avisos en ${esc(ME.email)}</label>
    <p class="muted" style="margin-bottom:0">Por ejemplo, cuando un servidor se acerca a su límite de tráfico o un backup falla.</p></div>
    <div class="card" style="max-width:760px"><h2>Verificación en dos pasos</h2><div id="twofa"></div></div>
    <div class="card" style="max-width:760px"><h2>Claves de API</h2><div id="apikeys" class="muted">Cargando…</div></div>
    <div class="card" style="max-width:760px"><h2>Actividad reciente de tu cuenta</h2>
      <p class="muted" style="margin-top:0">Inicios de sesión y cambios de seguridad. Si ves algo que no reconoces, cambia la contraseña y activa el 2FA.</p>
      <div id="activity" class="muted">Cargando…</div></div>`);
  api("GET", "/me/activity").then((rows) => {
    const el = $("#activity"); if (!el) return;
    el.innerHTML = rows.length ? `<div class="table-wrap"><table><tbody>${rows.map((r) => `<tr>
      <td class="muted" style="font-size:12px;white-space:nowrap">${fmtDate(r.created_at)}</td><td>${esc(AUDIT_LABELS[r.action] || r.action)}</td>
      <td>${r.success ? "" : badge("failed", "", "fallido")} <span class="muted" style="font-size:12px">${esc(r.detail)}</span></td>
      <td class="mono" style="font-size:12px">${esc(r.ip)}</td></tr>`).join("")}</tbody></table></div>` : "Sin actividad registrada.";
  }).catch(() => {});
  renderTwoFactor(); renderApiKeys();
  $("#notify").onchange = async (e) => {
    try { const r = await api("POST", "/me/notifications", { notify_email: e.target.checked }); ME.notify_email = r.notify_email; toast("Preferencia guardada"); }
    catch (err) { toast(err.message, true); }
  };
  $("main form").onsubmit = async (e) => {
    e.preventDefault();
    try { await api("POST", "/me/password", formData(e.target)); e.target.reset(); toast("Contraseña actualizada"); }
    catch (err) { toast(err.message, true); }
  };
}

// ---------------- vistas: servidores (cliente) ----------------
function vmTable(vms, admin) {
  if (!vms.length) return `<div class="empty">No hay servidores todavía.</div>`;
  return `<div class="table-wrap"><table><thead><tr><th>Hostname</th><th>Estado</th><th>IP</th><th>SO</th><th>Recursos</th>
    ${admin ? "<th>Nodo</th><th>Usuario</th>" : ""}<th></th></tr></thead><tbody>
    ${vms.map((v) => `<tr><td><a href="#/vm/${v.id}"><b>${esc(v.hostname)}</b></a></td>
      <td>${vmBadges(v)}</td><td class="mono">${esc(v.ips.join(", ") || "—")}</td>
      <td>${esc(v.os || "—")}</td><td class="muted">${v.vcpus} vCPU · ${fmtMB(v.ram_mb)} · ${v.disk_gb} GB</td>
      ${admin ? `<td>${esc(v.node)}</td><td>${esc(v.user)}</td>` : ""}
      <td style="text-align:right"><a class="btn sm" href="#/vm/${v.id}">Gestionar</a></td></tr>`).join("")}
    </tbody></table></div>`;
}

async function viewMyVMs() {
  const vms = await api("GET", "/vms");
  shell("/", `<h1>Mis servidores</h1><div class="card">${vmTable(vms, false)}</div>`);
  if (vms.some((v) => BUSY_STATES.includes(v.status))) timers.push(setTimeout(route, 4000));
}

async function viewVM(id) {
  let vm = await api("GET", `/vms/${id}?sync=true`);
  const templates = await api("GET", "/templates");
  const busy = () => BUSY_STATES.includes(vm.status);

  const render = () => {
    const locked = busy() || (vm.suspended && !ME.is_admin);
    const diskLocked = locked || vm.rescue;  // en modo rescate: nada que toque el disco o su definición
    const ct = vm.virt === "lxc";  // contenedor: sin consola VNC, ISOs, rescate ni migración en caliente
    shell(ME.is_admin && vm.user_id !== ME.id ? "/admin/vms" : "/", `
      <div class="row between"><h1>${esc(vm.hostname)} ${vmBadges(vm)}${ct ? " " + badge("stopped", "", "contenedor LXC") : ""}</h1>
      <div class="row">
        <button class="btn" data-act="start" ${locked || vm.status === "running" ? "disabled" : ""}>▶ Encender</button>
        <button class="btn" data-act="reboot" ${locked ? "disabled" : ""}>↻ Reiniciar</button>
        <button class="btn" data-act="shutdown" ${locked || vm.status !== "running" ? "disabled" : ""}>⏻ Apagar</button>
        <button class="btn danger" data-act="stop" ${locked || vm.status !== "running" ? "disabled" : ""}>■ Forzar apagado</button>
        ${ct ? "" : `<button class="btn primary" id="console" ${locked || vm.status !== "running" ? "disabled" : ""}>🖥 Consola VNC</button>`}
      </div></div>
      ${vm.suspended ? `<div class="card" style="border-color:var(--err)">Este servidor está suspendido. Contacta con soporte.</div>` : ""}
      ${vm.rescue ? `<div class="notice err" style="margin:0 0 18px">🛟 <b>Modo rescate activo.</b> Entra por SSH a ${esc(vm.ipv4 || vm.ipv6 || "su IP")} como root
        con la contraseña de rescate. Tu disco está en <span class="mono">/dev/vdb</span> (p. ej. <span class="mono">mount /dev/vdb1 /mnt</span>).
        Snapshots, backups y reinstalación están bloqueados hasta que salgas.
        <button class="btn sm" id="rescue-exit" ${busy() ? "disabled" : ""} style="margin-left:8px">Salir del modo rescate</button></div>` : ""}
      <div class="grid" id="stats">${["CPU", "RAM", "Disco (lectura / escritura)", "Red (RX / TX)"].map((k) => `<div class="stat"><div class="k">${k}</div><div class="v">—</div></div>`).join("")}</div>
      <div class="card" id="traffic"><h2>Tráfico</h2><div class="muted">Cargando…</div></div>
      <div class="card" id="perf"><div class="perf-head"><h2 style="margin:0">Rendimiento</h2>
        <div class="perf-ranges" role="group" aria-label="Periodo">${PERF_RANGES.map(([k, l]) => `<button class="btn sm" data-range="${k}">${l}</button>`).join("")}
          <button class="btn sm" id="perf-table">Ver tabla</button></div></div>
        <div id="perf-body" class="muted" style="margin-top:12px">Cargando…</div></div>
      <div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(320px,1fr))">
        <div class="card"><h2>Información</h2><div class="kv">
          <div>IPv4</div><div class="mono">${esc(vm.ipv4 || "—")}${vm.gateway ? `<div class="muted" style="font-size:12px">gateway ${esc(vm.gateway)}</div>` : ""}</div>
          <div>IPv6</div><div class="mono">${esc(vm.ipv6 || "—")}${vm.gateway6 ? `<div class="muted" style="font-size:12px">gateway ${esc(vm.gateway6)}</div>` : ""}
            </div>
          ${vm.ip_list.length > (vm.ipv4 ? 1 : 0) + (vm.ipv6 ? 1 : 0) ? `<div>Adicionales</div><div>${vm.ip_list.filter((i) => !i.primary).length} IP · <a href="#ips-card" onclick="document.getElementById('ips-card').scrollIntoView();return false">ver</a></div>` : ""}
          <div>Sistema</div><div>${esc(vm.os || "—")}</div>
          <div>Plan</div><div>${esc(vm.plan || "—")}</div>
          <div>Recursos</div><div>${vm.vcpus} vCPU · ${fmtMB(vm.ram_mb)} RAM · ${vm.disk_gb} GB disco</div>
          <div>Red</div><div>${vm.net_speed_mbps ? vm.net_speed_mbps + " Mbit/s" : "sin límite"}</div>
          <div>Usuario SSH</div><div><span class="mono">root</span> <button class="btn sm" id="rootpw" ${diskLocked || vm.status !== "running" ? "disabled" : ""}>Cambiar contraseña</button></div>
          <div>${ct ? "Instalado" : "Agente QEMU"}</div><div id="guest" class="muted">${vm.status === "running" ? "comprobando…" : "—"}</div>
          ${ME.is_admin ? `<div>Nodo</div><div>${esc(vm.node)}</div><div>Cliente</div><div>${esc(vm.user)}</div><div>UUID</div><div class="mono" style="font-size:12px">${esc(vm.uuid)}</div><div>Modo de red</div><div>${vm.network_mode === "routed" ? "enrutada (sin bridge)" : "bridge"}</div><div>MAC</div><div class="mono" style="font-size:12px">${esc(vm.mac)}${vm.mac_pending ? `<div style="font-family:system-ui;color:var(--warn)">⚠ su IP tiene otra MAC virtual (se aplica reiniciando la VM).${ME.is_admin && !locked && vm.status === "running" ? ` <button class="btn sm" data-applynet>Aplicar ahora sin reinstalar</button>` : ""}</div>` : ""}</div>` : ""}
        </div></div>
        <div class="card"><h2>Reinstalar sistema operativo</h2>
          <p class="muted">Se borrarán todos los datos del disco.</p><form id="reinstall">
          <label>Sistema operativo</label><select name="template_id" data-int>${templates.filter((t) => (t.virt || "kvm") === (vm.virt || "kvm")).map((t) => `<option value="${t.id}" ${t.id === vm.template_id ? "selected" : ""}>${esc(t.name)}</option>`).join("")}</select>
          <label>Contraseña root (vacío = generar)</label><input name="password" type="password" minlength="8" autocomplete="new-password">
          <label>Clave SSH pública (opcional)</label><textarea name="ssh_key" rows="2" placeholder="ssh-ed25519 AAAA..."></textarea>
          <button class="btn danger" style="margin-top:14px" ${diskLocked ? "disabled" : ""}>Reinstalar</button></form>
        </div>
      </div>
      <div class="card" id="ips-card"><div class="row between"><h2 style="margin:0">Direcciones IP</h2>
        ${ME.is_admin ? `<div class="row"><button class="btn sm" id="ip-add4" ${busy() ? "disabled" : ""}>+ IPv4 adicional</button>
          <button class="btn sm" id="ip-add6" ${busy() ? "disabled" : ""}>+ IPv6</button></div>` : ""}</div>
        <div id="ips" class="muted" style="margin-top:10px">Cargando…</div></div>
      ${ME.is_admin ? `<div class="card"><h2>Administración</h2><div class="row">
        ${vm.suspended ? `<button class="btn" id="unsuspend">Reactivar</button>` : `<button class="btn" id="suspend" ${busy() ? "disabled" : ""}>Suspender</button>`}
        <button class="btn" id="resize" ${diskLocked ? "disabled" : ""}>Cambiar plan</button>
        <button class="btn" id="migrate" ${diskLocked ? "disabled" : ""}>Migrar a otro nodo</button>
        <a class="btn" href="#/admin/audit?vm_id=${vm.id}">Historial de auditoría</a>
        <button class="btn danger" id="delete" ${vm.status === "deleting" ? "disabled" : ""}>Eliminar servidor</button></div></div>` : ""}
      <div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(320px,1fr))">
        <div class="card"><div class="row between"><h2>Snapshots</h2><span class="muted" id="snap-count"></span></div>
          <p class="muted" style="margin-top:0">Puntos de restauración rápidos dentro del disco. Si la VM está encendida también guardan la memoria.</p>
          <div class="row" style="flex-wrap:nowrap"><input id="snap-desc" maxlength="200" placeholder="Descripción (p. ej. antes de actualizar)">
          <button class="btn primary" id="snap-new" ${diskLocked ? "disabled" : ""} style="white-space:nowrap">+ Snapshot</button></div>
          <div id="snapshots" class="muted" style="margin-top:12px">Cargando…</div></div>
        <div class="card"><div class="row between"><h2>Backups</h2><span class="muted" id="backup-count"></span></div>
          <p class="muted" style="margin-top:0" id="backup-policy">Copias completas del disco, guardadas fuera de la VM.</p>
          <button class="btn primary" id="backup-new" ${diskLocked ? "disabled" : ""}>+ Crear backup ahora</button>
          <div id="backups" class="muted" style="margin-top:12px">Cargando…</div></div>
      </div>
      ${ct ? `<div class="card muted">Es un <b>contenedor LXC</b>: comparte el núcleo del nodo, arranca en segundos y no tiene consola VNC,
        ISOs ni modo rescate. Se accede por SSH; si pierdes el acceso, reinstálalo o restaura un backup.</div>` : `<div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(320px,1fr))">
        <div class="card"><h2>ISO</h2>
          <p class="muted" style="margin-top:0">Monta una ISO para instalar tu propio sistema desde la consola VNC o usar sus herramientas.</p>
          <div class="kv" style="grid-template-columns:auto 1fr;margin-bottom:10px"><div>Montada</div><div>${vm.iso ? `<b>${esc(vm.iso.name)}</b>${vm.boot_iso ? " · arranca desde ella" : ""}` : "ninguna"}</div></div>
          <div class="row" style="flex-wrap:nowrap"><select id="iso-sel"><option value="">Cargando…</option></select>
            <button class="btn primary" id="iso-mount" ${diskLocked ? "disabled" : ""} style="white-space:nowrap">Montar</button></div>
          <label class="check"><input type="checkbox" id="iso-boot"> Arrancar desde la ISO (reinicia la VM)</label>
          ${vm.iso ? `<button class="btn" id="iso-eject" style="margin-top:10px" ${diskLocked ? "disabled" : ""}>Expulsar ISO${vm.boot_iso ? " y arrancar del disco" : ""}</button>` : ""}
        </div>
        <div class="card"><h2>Modo rescate</h2>
          <p class="muted" style="margin-top:0">Arranca un sistema limpio con tu misma IP y acceso SSH, con tu disco conectado como <span class="mono">/dev/vdb</span>
            para reparar el sistema o recuperar datos. Tu disco no se modifica.</p>
          ${vm.rescue ? `<p><b>Activo.</b></p>` : `<button class="btn" id="rescue-enter" ${locked ? "disabled" : ""}>Entrar en modo rescate</button>`}
        </div>
      </div>`}
      <div class="card"><h2>Tareas recientes</h2><div id="tasks" class="muted">Cargando…</div></div>`);

    document.querySelectorAll("[data-act]").forEach((b) => (b.onclick = async () => {
      const act = b.dataset.act;
      const go = async () => { b.disabled = true; vm = await api("POST", `/vms/${id}/action`, { action: act }); toast("Acción enviada: " + act); render(); };
      if (act === "stop") confirmBox("Forzar el apagado es como desenchufar el servidor.", go); else go().catch((e) => { toast(e.message, true); b.disabled = false; });
    }));
    if ($("#console")) $("#console").onclick = () => window.open(`/console/${id}`, `vnc${id}`, "width=1060,height=820");
    $("#reinstall").onsubmit = (e) => {
      e.preventDefault();
      const data = formData(e.target);
      confirmBox(`Se reinstalará ${vm.hostname} y se perderán todos los datos.`, async () => {
        const r = await api("POST", `/vms/${id}/reinstall`, data);
        showSecret("Contraseña root", r.password);
        vm = await api("GET", `/vms/${id}`); render();
      });
    };
    if (ME.is_admin) {
      const s = $("#suspend"), u = $("#unsuspend");
      if (s) s.onclick = () => confirmBox("El servidor se apagará y el cliente no podrá usarlo.", async () => { vm = await api("POST", `/admin/vms/${id}/suspend`); render(); });
      if (u) u.onclick = async () => { vm = await api("POST", `/admin/vms/${id}/unsuspend`); render(); };
      $("#resize").onclick = async () => {
        const o = await api("GET", "/admin/options");
        const plans = o.plans.filter((p) => p.disk_gb >= vm.disk_gb);
        formModal(`Cambiar el plan de ${vm.hostname}`, [
          { name: "plan_id", label: "Nuevo plan", int: true, full: true, options: plans.map((p) => ({ value: p.id,
            label: `${p.name} — ${p.vcpus} vCPU, ${fmtMB(p.ram_mb)}, ${p.disk_gb} GB${p.name === vm.plan ? " (actual)" : ""}` })) },
        ], null, async (d) => {
          const p = plans.find((x) => x.id === d.plan_id);
          const restart = vm.status === "running" && (p.vcpus !== vm.vcpus || p.ram_mb !== vm.ram_mb);
          closeModal();
          confirmBox(`${vm.hostname} pasará a ${p.name}.` + (restart ? " Para cambiar vCPU/RAM se apagará ordenadamente y volverá a arrancar (1-2 minutos sin servicio)." : "")
            + (p.disk_gb > vm.disk_gb ? " El disco se ampliará en caliente." : ""), async () => {
            await api("POST", `/admin/vms/${id}/resize`, { plan_id: p.id }); toast("Cambiando plan…"); vm = await api("GET", `/vms/${id}`); render();
          }, false);
        }, "Continuar");
        const note = document.createElement("p"); note.className = "muted";
        note.textContent = `Solo aparecen los planes con al menos ${vm.disk_gb} GB de disco: un disco no se puede reducir sin perder datos.`;
        $("#modal-box form").prepend(note);
      };
      $("#migrate").onclick = async () => {
        const o = await api("GET", "/admin/options");
        const nodes = o.nodes.filter((n) => n.id !== vm.node_id);
        if (!nodes.length) return toast("No hay otros nodos habilitados", true);
        const canLive = vm.status === "running" && !vm.iso && vm.virt !== "lxc";
        formModal(`Migrar ${vm.hostname}`, [
          { name: "node_id", label: "Nodo destino", int: true, full: true, options: nodes.map((n) => ({ value: n.id, label: n.name })) },
          ...(canLive ? [{ name: "live", label: "En caliente: sin apagarla (conserva sus IPs; sin snapshots)", type: "checkbox", value: true, full: true },
            { name: "bandwidth_mib", label: "Límite de la copia en MB/s (0 = sin límite)", type: "number", value: 0, int: true, full: true }] : []),
        ], null, async (d) => {
          closeModal();
          const live = !!d.live;
          if (!live) delete d.bandwidth_mib;
          const text = live
            ? `${vm.hostname} seguirá funcionando mientras se copian su disco y su memoria al nodo destino (cifrado). `
              + "Al final se pausa una fracción de segundo y continúa en el destino con las mismas IPs. Sus backups locales también se copian."
            : `${vm.hostname} se apagará, se copiará al nodo destino (disco, snapshots y backups locales) y arrancará allí. `
              + "Estará sin servicio mientras dure la copia. Si sus IPs pertenecen a un pool de este nodo, recibirá IPs del destino.";
          confirmBox(text, async () => {
            const r = await api("POST", `/admin/vms/${id}/migrate`, d);
            toast(r.live ? "Migrando en caliente… el progreso aparece en las tareas" : r.new_ips.length ? `Migrando: ${r.new_ips.join(", ")} se sustituirán por IPs del destino` : "Migrando…");
            vm = await api("GET", `/vms/${id}`); render();
          }, false);
        }, "Continuar");
      };
      const addIp = (family) => async () => {
        try { vm = await api("POST", `/admin/vms/${id}/ips`, { family }); toast(`IPv${family} añadida. Aplícala dentro de la VM con «Aplicar ahora sin reinstalar».`); render(); }
        catch (e) { toast(e.message, true); }
      };
      $("#ip-add4").onclick = addIp(4); $("#ip-add6").onclick = addIp(6);
      $("#delete").onclick = () => confirmBox(`Se eliminará ${vm.hostname} y su disco de forma permanente.`, async () => {
        await api("DELETE", `/admin/vms/${id}`); toast("Eliminación en curso"); location.hash = "#/admin/vms";
      });
    }
    $("#snap-new").onclick = async () => {
      try {
        await api("POST", `/vms/${id}/snapshots`, { description: $("#snap-desc").value });
        $("#snap-desc").value = ""; toast("Creando snapshot…"); refreshLists();
      } catch (e) { toast(e.message, true); }
    };
    $("#backup-new").onclick = async () => {
      try { await api("POST", `/vms/${id}/backups`); toast("Backup en curso. Puede tardar varios minutos."); refreshLists(); }
      catch (e) { toast(e.message, true); }
    };
    $("#rootpw").onclick = () => formModal("Cambiar contraseña de root", [
      { name: "password", label: "Nueva contraseña (vacío = generar una)", type: "password", full: true }], null, async (d) => {
        const r = await api("POST", `/vms/${id}/password`, d);
        closeModal(); showSecret("Nueva contraseña de root", r.password);
      }, "Cambiar");
    bindApplyNet();
    api("GET", `/isos?vm_id=${id}`).then((isos) => {
      const sel = $("#iso-sel"); if (!sel) return;
      sel.innerHTML = isos.length ? isos.map((i) => `<option value="${i.id}" ${vm.iso && vm.iso.id === i.id ? "selected" : ""}>${esc(i.name)}</option>`).join("")
        : `<option value="">No hay ISOs disponibles</option>`;
      if (!isos.length) $("#iso-mount").disabled = true;
    }).catch(() => {});
    if ($("#iso-mount")) $("#iso-mount").onclick = () => {
      const boot = $("#iso-boot").checked, isoId = Number($("#iso-sel").value);
      const go = async () => {
        try {
          const r = await api("POST", `/vms/${id}/iso`, { iso_id: isoId, boot, restart: true });
          toast(r.restarted ? "ISO montada: la VM ha arrancado desde ella (abre la consola)" : r.pending_restart ? "ISO montada: estará disponible tras reiniciar la VM" : "ISO montada");
          vm = r.vm; render();
        } catch (e) { toast(e.message, true); }
      };
      boot && vm.status === "running" ? confirmBox("La VM se apagará ordenadamente y arrancará desde la ISO.", go, false) : go();
    };
    const ej = $("#iso-eject");
    if (ej) ej.onclick = async () => {
      try { const r = await api("POST", `/vms/${id}/iso`, { iso_id: null }); toast("ISO expulsada" + (vm.boot_iso ? ": el próximo arranque será desde el disco" : "")); vm = r.vm; render(); }
      catch (e) { toast(e.message, true); }
    };
    const re = $("#rescue-enter");
    if (re) re.onclick = () => formModal("Entrar en modo rescate", [
      { name: "password", label: "Contraseña root del rescate (vacío = generar)", type: "password", full: true },
      { name: "ssh_key", label: "Clave SSH pública (opcional)", type: "textarea", full: true },
    ], null, async (d) => {
      const r = await api("POST", `/vms/${id}/rescue`, d);
      closeModal();
      showSecret(`Rescate (${r.template}) — contraseña de root`, r.password);
      const box = $("#modal-box"); const p = document.createElement("p");
      p.innerHTML = `En 1-2 minutos: <span class="mono">ssh root@${esc(r.ip || "IP")}</span>. Tu disco: <span class="mono">/dev/vdb</span>.`;
      box.insertBefore(p, box.querySelector(".row"));
      vm = await api("GET", `/vms/${id}`); render();
    }, "Entrar");
    const rx = $("#rescue-exit");
    if (rx) rx.onclick = () => confirmBox("La VM se apagará y arrancará de nuevo desde su disco. Se borra el sistema de rescate.", async () => {
      await api("DELETE", `/vms/${id}/rescue`); toast("Saliendo del modo rescate…"); vm = await api("GET", `/vms/${id}`); render(); }, false);
    loadGuest();
    loadTasks(); loadStats(); refreshLists(); loadTraffic(); loadIps(); loadPerf();
    document.querySelectorAll("[data-range]").forEach((x) => (x.onclick = () => { perfRange = x.dataset.range; try { localStorage.setItem("perfRange", perfRange); } catch { /* sin almacenamiento */ } loadPerf(); }));
    $("#perf-table").onclick = () => { perfTable = !perfTable; loadPerf(); };
  };

  const rowBtns = (it, readyActions) => it.status === "ready" ? readyActions
    : it.status === "failed" ? `<button class="btn sm danger" data-del="${it.id}">Quitar</button>` : "";
  const busyItem = (it) => ["creating", "reverting", "deleting", "pending", "running", "restoring"].includes(it.status);

  async function loadSnapshots() {
    const r = await api("GET", `/vms/${id}/snapshots`);
    const el = $("#snapshots"); if (!el) return [];
    $("#snap-count").textContent = `${r.items.filter((s) => s.status !== "failed").length} / ${r.max}`;
    el.innerHTML = r.items.length ? `<table><tbody>${r.items.map((s) => `<tr>
      <td><b>${esc(s.description || "Snapshot #" + s.id)}</b><div class="muted" style="font-size:12px">${fmtDate(s.created_at)}${s.with_memory ? " · con memoria" : ""}</div></td>
      <td>${badge(s.status)}</td><td style="text-align:right;white-space:nowrap">${rowBtns(s,
        `<button class="btn sm" data-revert="${s.id}">Revertir</button> <button class="btn sm danger" data-del="${s.id}">Borrar</button>`)}</td></tr>`).join("")}</tbody></table>`
      : "Sin snapshots.";
    el.querySelectorAll("[data-revert]").forEach((b) => (b.onclick = () => confirmBox(
      "La VM volverá al estado del snapshot. Se perderán los cambios posteriores.", async () => {
        await api("POST", `/vms/${id}/snapshots/${b.dataset.revert}/revert`); vm = await api("GET", `/vms/${id}`); render();
      })));
    el.querySelectorAll("[data-del]").forEach((b) => (b.onclick = () => confirmBox("¿Borrar este snapshot?", async () => {
      await api("DELETE", `/vms/${id}/snapshots/${b.dataset.del}`); refreshLists();
    })));
    return r.items;
  }

  async function loadBackups() {
    const r = await api("GET", `/vms/${id}/backups`);
    const el = $("#backups"); if (!el) return [];
    $("#backup-count").textContent = `${r.items.filter((b) => b.kind === "manual" && b.status !== "failed").length} / ${r.max} manuales`;
    const how = r.incremental ? "Copias incrementales del disco: cada backup solo guarda lo que ha cambiado, pero se restaura por sí solo."
      : "Copias completas del disco.";
    $("#backup-policy").textContent = r.auto_keep
      ? `${how} Backup automático diario a las ${String(r.auto_hour).padStart(2, "0")}:00; se conservan los últimos ${r.auto_keep}.`
      : `${how} Se guardan fuera de la VM. Tu plan no incluye backups automáticos.`;
    dlBusy = r.items.some((b) => b.download.state === "preparing");
    const dlBtn = (b) => {
      if (!r.can_download) return "";
      const d = b.download;
      if (d.state === "ready") return `<a class="btn sm" href="/api/vms/${id}/backups/${b.id}/download" download
        title="qcow2 · ${d.until ? "disponible hasta " + esc(fmtDate(d.until)) : ""}">⬇ ${fmtBytes(d.size_bytes)}</a> `;
      if (d.state === "preparing") return `<button class="btn sm" disabled>Preparando descarga…</button> `;
      return `<button class="btn sm" data-dl="${b.id}" ${d.state === "failed" ? 'title="El último intento falló: vuelve a intentarlo"' : ""}>Descargar</button> `;
    };
    const sizeTxt = (b) => !b.size_bytes ? "" : " · " + fmtBytes(b.size_bytes)
      + (b.format === "incremental" && b.new_bytes < b.size_bytes ? ` (+${fmtBytes(b.new_bytes)} nuevos)` : "");
    el.innerHTML = r.items.length ? `<table><tbody>${r.items.map((b) => `<tr>
      <td><b>${fmtDate(b.created_at)}</b><div class="muted" style="font-size:12px">${badge(b.kind)} ${b.format === "incremental" ? badge("incremental", "", "incremental") + " " : ""}${esc(b.os)}${sizeTxt(b)}${b.location ? " · 📍 " + esc(b.location) : ""}</div>
      ${b.status === "ready" && b.message ? `<div style="font-size:12px;color:var(--warn)">${esc(b.message)}</div>` : ""}
      ${b.status === "failed" && b.message ? `<div style="font-size:12px;color:var(--err)">${esc(b.message)}</div>` : ""}</td>
      <td>${badge(b.status)}</td><td style="text-align:right;white-space:nowrap">${rowBtns(b,
        `${dlBtn(b)}<button class="btn sm" data-restore="${b.id}">Restaurar</button> <button class="btn sm danger" data-del="${b.id}">Borrar</button>`)}</td></tr>`).join("")}</tbody></table>`
      : "Sin backups.";
    el.querySelectorAll("[data-dl]").forEach((x) => (x.onclick = async () => {
      x.disabled = true;
      try {
        await api("POST", `/vms/${id}/backups/${x.dataset.dl}/download`);
        toast("Preparando la descarga. Cuando esté lista aparecerá el botón ⬇.");
        refreshLists();
      } catch (e) { toast(e.message, true); x.disabled = false; }
    }));
    el.querySelectorAll("[data-restore]").forEach((b) => (b.onclick = () => confirmBox(
      "Se apagará la VM y su disco se sustituirá por el del backup. Se perderán los datos actuales y los snapshots.", async () => {
        await api("POST", `/vms/${id}/backups/${b.dataset.restore}/restore`); vm = await api("GET", `/vms/${id}`); render();
      })));
    el.querySelectorAll("[data-del]").forEach((b) => (b.onclick = () => confirmBox("¿Borrar este backup?", async () => {
      await api("DELETE", `/vms/${id}/backups/${b.dataset.del}`); refreshLists();
    })));
    return r.items;
  }

  async function loadGuest() {
    const el = $("#guest"); if (!el || vm.status !== "running") return;
    const g = await api("GET", `/vms/${id}/guest`).catch(() => ({ available: false }));
    if (!$("#guest")) return;
    $("#guest").innerHTML = g.container ? `<span>${esc(g.os || "—")}</span>`
      : g.available ? `${badge("running", "", "activo")} <span class="muted">${esc(g.os || "")}</span>`
      : `<span class="muted">no disponible</span> <span class="muted" style="font-size:12px">(sin él no se puede cambiar la contraseña ni la red sin reinstalar)</span>`;
    if (!g.available) { const b = $("#rootpw"); if (b) { b.disabled = true; b.title = "Requiere el agente de QEMU dentro de la VM"; } }
  }

  let tick = 0, showTable = false;
  function bindApplyNet() {
    document.querySelectorAll("[data-applynet]").forEach((b) => (b.onclick = () => confirmBox(
      vm.mac_pending ? "Se configurará la red dentro de la VM y se reiniciará para cambiar su MAC (unos segundos sin servicio)."
        : "Se configurará la red dentro de la VM sin reiniciarla (corte de red de unos segundos).", async () => {
        await api("POST", `/admin/vms/${id}/apply-network`); toast("Aplicando la red…"); vm = await api("GET", `/vms/${id}`); render();
      }, false)));
  }

  async function loadPerf() {
    let h;
    try { h = await api("GET", `/vms/${id}/stats/history?range=${perfRange}`); } catch { return; }
    const el = $("#perf-body"); if (!el) return;
    document.querySelectorAll("[data-range]").forEach((x) => x.classList.toggle("on", x.dataset.range === perfRange));
    $("#perf-table").textContent = perfTable ? "Ver gráficas" : "Ver tabla";
    const short = ["1h", "6h", "24h"].includes(perfRange);
    const timeFmt = (t) => { const d = new Date(t * 1000);
      return short ? d.toLocaleTimeString(LOCALE, { hour: "2-digit", minute: "2-digit" })
        : perfRange === "1y" ? d.toLocaleDateString(LOCALE, { month: "short", year: "2-digit" }) : d.toLocaleDateString(LOCALE, { day: "numeric", month: "short" }); };
    const tipTime = (t) => { const d = new Date(t * 1000);
      return h.step >= 86400 ? d.toLocaleDateString(LOCALE, { day: "numeric", month: "long", year: "numeric" })
        : d.toLocaleString(LOCALE, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) + (h.step > 60 ? ` (+${h.step >= 3600 ? h.step / 3600 + " h" : h.step / 60 + " min"})` : ""); };
    const memTop = h.mem_total_mb ? niceTop(h.mem_total_mb, 1024) : undefined;  // la RAM total siempre cabe
    const charts = [
      { title: "CPU", series: [{ key: "cpu", label: `CPU (${h.vcpus} vCPU)`, color: "var(--series-in)" }], top: 100, fmt: (v) => `${(+v).toFixed(v < 10 ? 1 : 0)} %` },
      { title: "Memoria", series: [{ key: "mem_mb", label: "En uso", color: "var(--series-in)" }], top: memTop, fmt: (v) => fmtMB(Math.round(v)) },
      { title: "Disco", series: [{ key: "disk_r", label: "Lectura", color: "var(--series-in)" }, { key: "disk_w", label: "Escritura", color: "var(--series-out)" }], fmt: fmtRate, unit: 1024,
        fmtAxis: (v) => fmtRate(v).replace(".0 ", " ") },
      { title: "Red", series: [{ key: "net_rx", label: "Entrada", color: "var(--series-in)" }, { key: "net_tx", label: "Salida", color: "var(--series-out)" }], fmt: fmtBits, bits: true,
        fmtAxis: (v) => fmtBits(v).replace(".0 ", " ") },
    ];
    if (vm.virt === "lxc") charts.splice(2, 1);  // Incus no da la E/S de disco de cada contenedor
    const last = h.points[h.points.length - 1];
    if (perfTable) {  // la misma información sin depender del color ni del ratón
      const rows = charts.flatMap((c) => c.series.map((s) => [c.title + (c.series.length > 1 ? " · " + s.label : ""), h.summary[s.key], c.fmt]));
      el.className = "";
      el.innerHTML = h.points.length ? `<div class="table-wrap"><table><thead><tr><th>Métrica</th><th>Media</th><th>Máximo</th><th>Último</th></tr></thead><tbody>
        ${rows.map(([n, sm, f]) => `<tr><td>${esc(n)}</td><td>${sm.avg == null ? "—" : esc(f(sm.avg))}</td><td>${sm.max == null ? "—" : esc(f(sm.max))}</td><td>${sm.last == null ? "—" : esc(f(sm.last))}</td></tr>`).join("")}
        </tbody></table></div><p class="muted" style="font-size:12px;margin-bottom:0">${h.points.length} puntos de ${h.step >= 3600 ? h.step / 3600 + " h" : h.step / 60 + " min"} en el periodo.</p>`
        : `<div class="lc-empty">Sin datos en este periodo.</div>`;
      return;
    }
    el.className = "perf-grid";
    el.innerHTML = charts.map((c, i) => `<div data-chart="${i}"><div class="perf-title"><h3>${c.title}</h3>
        ${c.series.length > 1 ? `<div class="legend">${c.series.map((s) => `<span><i class="line" style="background:${s.color}"></i>${esc(s.label)}</span>`).join("")}</div>`
          : last ? `<div class="now">último <b>${esc(c.fmt(last[c.series[0].key]))}</b>${c.series[0].key === "mem_mb" && h.mem_total_mb ? ` de ${fmtMB(h.mem_total_mb)}` : ""}</div>` : ""}</div>
      ${lineChart({ ...c, points: h.points, from: h.from, to: h.to, step: h.step, timeFmt, aria: `${c.title}: gráfica del periodo` })}</div>`).join("");
    charts.forEach((c, i) => bindLineChart(el.querySelector(`[data-chart="${i}"]`),
      { ...c, points: h.points, from: h.from, to: h.to, step: h.step, timeFmt, tipTime, showMax: h.step > 60 }));
  }

  async function loadIps() {
    let r;
    try { r = await api("GET", `/vms/${id}/ips`); } catch { return; }
    const el = $("#ips"); if (!el) return;
    const st = (i) => !i.rdns ? "" : i.rdns_status === "ok" ? badge("running", "", "publicado")
      : i.rdns_status === "pending" ? badge("pending", "", "publicando…")
      : i.rdns_status.startsWith("error") ? (ME.is_admin ? `${badge("error", "", "error")}<div class="muted" style="font-size:12px">${esc(i.rdns_status.slice(7))}</div>`
        : badge("pending", "", "pendiente (soporte)"))
      : `<span class="muted" style="font-size:12px">${ME.is_admin ? "guardado (sin PowerDNS: exporta el CSV en Ajustes)" : "solicitado"}</span>`;
    el.className = "";
    el.innerHTML = (r.pending ? `<div class="notice" style="margin:0 0 10px">⚠ Las IPs han cambiado y aún no están configuradas dentro del servidor.
        ${ME.is_admin && !busy() && vm.status === "running" ? `<button class="btn sm" data-applynet>Aplicar ahora sin reinstalar</button>` : "Se aplicarán al reinstalarlo."}</div>` : "")
      + (r.items.length ? `<div class="table-wrap"><table><thead><tr><th>IP</th><th>Tipo</th><th>DNS inverso (PTR)</th><th></th></tr></thead><tbody>
      ${r.items.map((i) => `<tr><td class="mono">${esc(i.address)}</td>
        <td>${badge(i.primary ? "running" : "stopped", "", i.primary ? "principal" : "adicional")} <span class="muted" style="font-size:12px">IPv${i.family}</span></td>
        <td>${i.rdns ? `<span class="mono">${esc(i.rdns)}</span> ${st(i)}` : `<span class="muted">—</span>`}</td>
        <td style="text-align:right;white-space:nowrap">${r.can_edit_rdns ? `<button class="btn sm" data-rdns="${i.id}">DNS inverso</button>` : ""}
          ${ME.is_admin ? ` <button class="btn sm danger" data-ipdel="${i.id}" ${busy() ? "disabled" : ""}>Quitar</button>` : ""}</td></tr>`).join("")}
      </tbody></table></div>` : `<div class="muted">Sin IPs.</div>`);
    el.querySelectorAll("[data-rdns]").forEach((b) => (b.onclick = () => {
      const ip = r.items.find((i) => String(i.id) === b.dataset.rdns);
      const box = modal(`<h2>DNS inverso de ${esc(ip.address)}</h2><form id="rdf"><p class="muted" style="margin-top:0">Nombre que devuelve la IP en una consulta inversa
        (importante para el correo). Vacío = sin PTR.${r.require_forward && !ME.is_admin ? ` El nombre tiene que resolver ya a ${esc(ip.address)}.` : ""}</p>
        ${field({ name: "rdns", label: "Nombre (p. ej. mail.ejemplo.com)" }, ip.rdns)}
        <div class="row" style="justify-content:flex-end;margin-top:14px"><button type="button" class="btn" data-no>Cancelar</button><button class="btn primary">Guardar</button></div></form>`);
      box.querySelector("[data-no]").onclick = closeModal;
      box.querySelector("#rdf").onsubmit = async (e) => {
        e.preventDefault();
        try { await api("PUT", `/vms/${id}/ips/${ip.id}/rdns`, { rdns: formData(e.target).rdns || "" }); closeModal(); toast("DNS inverso guardado"); loadIps(); }
        catch (err) { toast(err.message, true); }
      };
    }));
    el.querySelectorAll("[data-ipdel]").forEach((b) => (b.onclick = () => {
      const ip = r.items.find((i) => String(i.id) === b.dataset.ipdel);
      confirmBox(`Se quitará ${ip.address} de este servidor${ip.primary ? " (es su IP principal: la siguiente pasará a principal)" : ""}. `
        + "No se dará a otro servidor hasta aplicar la red o reinstalar.", async () => { vm = await api("DELETE", `/admin/vms/${id}/ips/${ip.id}`); render(); });
    }));
    bindApplyNet();
    if (r.items.some((i) => i.rdns_status === "pending")) timers.push(setTimeout(loadIps, 4000));
  }

  async function loadTraffic() {
    let t;
    try { t = await api("GET", `/vms/${id}/traffic`); } catch { return; }
    const el = $("#traffic"); if (!el) return;
    const pct = t.percent;
    const cls = pct == null ? "" : pct >= 100 ? "over" : pct >= 80 ? "warn" : "";
    const reset = fmtDay(t.resets_on);
    const actionTxt = { throttle: `la velocidad se reducirá a ${t.throttle_mbps} Mbit/s hasta el ${reset}`,
      suspend: `el servidor se suspenderá hasta el ${reset}`, none: "no se aplica ninguna restricción" }[t.action];
    let notice = "";
    if (t.suspended_traffic) notice = `<div class="notice err">⛔ Servidor suspendido por superar el tráfico del periodo. Se reactivará automáticamente el ${reset}.</div>`;
    else if (t.throttled) notice = `<div class="notice">⚠ Has superado el tráfico del periodo: la velocidad está limitada a ${t.throttle_mbps} Mbit/s hasta el ${reset}.</div>`;
    else if (t.exempt) notice = `<div class="notice">ℹ Sin límite de tráfico en este periodo (excepción del administrador).</div>`;
    else if (pct != null && pct >= 100) notice = `<div class="notice err">⚠ Has superado el tráfico del periodo (${pct}%). ${t.action === "none"
      ? "Tu plan no aplica restricciones." : "En breve " + actionTxt + "."}</div>`;
    else if (pct != null && pct >= 80) notice = `<div class="notice">⚠ Has usado el ${pct}% del tráfico del periodo. Al llegar al 100% ${actionTxt}.</div>`;
    const hist = t.history.filter((h) => h.used > 0 || h.start === t.period_start);
    const histName = (h) => t.billing_day === 1 ? monthName(h.month) : `desde el ${fmtDay(h.start, true)}`;
    el.innerHTML = `<div class="row between"><h2 style="margin:0">Tráfico · ${periodName(t)}</h2>
        <div class="legend"><span><i style="background:var(--series-in)"></i>Entrada</span><span><i style="background:var(--series-out)"></i>Salida</span></div></div>
      <div class="traffic-grid">
        <div>
          <div class="hero">${fmtGB(t.used)} <small>${t.limit ? "de " + fmtGB(t.limit) : "· sin límite"}</small></div>
          ${t.limit ? `<div class="bar lg"><i class="${cls}" style="width:${Math.min(100, pct)}%"></i></div><div class="muted">${pct}% usado</div>` : ""}
          <div class="kv" style="grid-template-columns:auto 1fr;margin-top:12px;font-size:13px">
            <div>Entrada</div><div>${fmtBytes(t.in)}</div><div>Salida</div><div>${fmtBytes(t.out)}</div>
            <div>Cuenta</div><div>${t.count_mode === "out" ? "solo salida" : "entrada + salida"}</div>
            <div>Se reinicia</div><div>el ${fmtDay(t.resets_on, true)} <span class="muted">(día ${t.billing_day} de cada mes)</span>
              ${ME.is_admin ? `<button class="btn sm" id="t-cycle" style="margin-left:4px">Cambiar</button>` : ""}</div></div>
          ${notice}
          ${ME.is_admin ? `<div class="row" style="margin-top:12px"><button class="btn sm" id="t-reset">Poner a cero este periodo</button>
            <button class="btn sm" id="t-exempt">${t.exempt ? "Restaurar límite" : "Sin límite este periodo"}</button></div>` : ""}
        </div>
        <div>${trafficChart(t.days)}
          <div class="row between" style="margin-top:8px"><span class="muted" style="font-size:12px">Por día (UTC)</span>
          <button class="btn sm" id="t-table">${showTable ? "Ocultar tabla" : "Ver tabla"}</button></div>
          <div id="t-tablewrap" class="${showTable ? "" : "hidden"}" style="margin-top:8px"><div class="table-wrap"><table>
            <thead><tr><th>Periodo</th><th>Entrada</th><th>Salida</th><th>Contabilizado</th></tr></thead><tbody>
            ${hist.map((h) => `<tr><td>${histName(h)}</td><td>${fmtBytes(h.in)}</td><td>${fmtBytes(h.out)}</td><td><b>${fmtGB(h.used)}</b></td></tr>`).join("")}
            </tbody></table></div>
            <div class="table-wrap" style="margin-top:8px"><table><thead><tr><th>Día</th><th>Entrada</th><th>Salida</th></tr></thead><tbody>
            ${t.days.filter((d) => !d.future).map((d) => `<tr><td>${fmtDay(d.day)}</td><td>${fmtBytes(d.in)}</td><td>${fmtBytes(d.out)}</td></tr>`).join("")}
            </tbody></table></div></div>
        </div>
      </div>`;
    bindChartTips(el, t.days);
    $("#t-table").onclick = () => { showTable = !showTable; loadTraffic(); };
    if (ME.is_admin) {
      $("#t-cycle").onclick = () => {
        const box = modal(`<h2>Ciclo de tráfico</h2><form id="cyc"><p class="muted" style="margin-top:0">Día del mes en que se reinicia el contador
          (normalmente el de la fecha de facturación). Si un mes no tiene ese día, se usa el último del mes.</p>
          ${field({ name: "billing_day", label: "Día (1-31)", type: "number" }, t.billing_day)}
          <div class="row" style="justify-content:flex-end;margin-top:14px"><button type="button" class="btn" data-no>Cancelar</button>
          <button class="btn primary">Guardar</button></div></form>`);
        box.querySelector("[data-no]").onclick = closeModal;
        box.querySelector("#cyc").onsubmit = async (e) => {
          e.preventDefault();
          try { await api("PUT", `/admin/vms/${id}/billing-day`, { billing_day: Number(formData(e.target).billing_day) }); closeModal(); toast("Ciclo cambiado"); vm = await api("GET", `/vms/${id}`); render(); }
          catch (err) { toast(err.message, true); }
        };
      };
      $("#t-reset").onclick = () => confirmBox("Se pondrá a cero el tráfico de este periodo y se quitará la limitación si la había.", async () => {
        await api("POST", `/admin/vms/${id}/traffic/reset`); vm = await api("GET", `/vms/${id}`); render(); });
      $("#t-exempt").onclick = async () => {
        await api("POST", `/admin/vms/${id}/traffic/exempt?exempt=${!t.exempt}`); vm = await api("GET", `/vms/${id}`); render(); };
    }
  }

  let listsBusy = false, dlBusy = false, perfTable = false;
  let perfRange = "24h";
  try { perfRange = localStorage.getItem("perfRange") || "24h"; } catch { /* sin almacenamiento */ }
  if (!PERF_RANGES.some(([k]) => k === perfRange)) perfRange = "24h";
  async function refreshLists() {
    try {
      const [s, b] = await Promise.all([loadSnapshots(), loadBackups()]);
      const wasBusy = listsBusy;
      listsBusy = [...s, ...b].some(busyItem);
      if (wasBusy && !listsBusy) { vm = await api("GET", `/vms/${id}`); render(); return; }  // reactivar botones
      if (listsBusy) {  // bloquear acciones mientras hay operaciones en curso (el servidor también lo impide)
        document.querySelectorAll("[data-act], #reinstall button, #snap-new, #backup-new, [data-revert], [data-restore]")
          .forEach((x) => (x.disabled = true));
      }
      loadTasks();
    } catch (e) { /* vista cambiada */ }
  }

  async function loadTasks() {
    const tasks = await api("GET", `/vms/${id}/tasks`);
    const el = $("#tasks"); if (!el) return;
    el.innerHTML = tasks.length ? `<table><tbody>${tasks.map((t) => `<tr><td>${esc(t.action)}</td><td>${badge(t.status)}</td>
      <td class="muted">${fmtDate(t.created_at)}</td><td class="muted">${esc(t.message)}</td></tr>`).join("")}</tbody></table>` : "Sin tareas.";
  }

  async function loadStats() {
    const el = $("#stats"); if (!el) return;
    let s;
    try { s = await api("GET", `/vms/${id}/stats`); } catch { s = {}; }
    if (!$("#stats")) return;
    const cards = el.querySelectorAll(".stat .v");
    if (s.state !== "running") { cards.forEach((c) => (c.textContent = "—")); return; }
    const ramPct = s.ram_used_mb != null && s.ram_total_mb ? (s.ram_used_mb / s.ram_total_mb) * 100 : null;
    cards[0].innerHTML = `${s.cpu_percent}%<div class="bar"><i style="width:${Math.min(100, s.cpu_percent)}%"></i></div>`;
    cards[1].innerHTML = ramPct == null ? "—" : `${fmtMB(s.ram_used_mb)}<div class="bar"><i style="width:${ramPct.toFixed(0)}%"></i></div>`;
    cards[2].innerHTML = vm.virt === "lxc" ? `<span class="muted" style="font-size:14px;font-weight:400">no disponible en contenedores</span>`
      : `<span style="font-size:17px">${fmtBytes(s.disk_read_bytes)} / ${fmtBytes(s.disk_write_bytes)}</span>`;
    cards[3].innerHTML = `<span style="font-size:17px">${fmtBytes(s.net_rx_bytes)} / ${fmtBytes(s.net_tx_bytes)}</span>`;
  }

  render();
  // refresco periódico: estado mientras está ocupada, estadísticas siempre
  timers.push(setInterval(async () => {
    if (busy()) {
      try { vm = await api("GET", `/vms/${id}`); } catch { return; }
      if (!busy()) render(); else loadTasks();
    } else {
      loadStats();
      if (listsBusy || dlBusy) refreshLists();
      if (++tick % 12 === 0) { loadTraffic(); if (["1h", "6h"].includes(perfRange) && !document.querySelector(".tip:not(.hidden)")) loadPerf(); }  // cada minuto
    }
  }, 5000));
}

// ---------------- vistas: administración ----------------
async function viewAdmin() {
  const [o, nodes] = await Promise.all([api("GET", "/admin/overview"), api("GET", "/admin/nodes")]);
  const stat = (k, v) => `<div class="stat"><div class="k">${k}</div><div class="v">${v}</div></div>`;
  shell("/admin", `<h1>Resumen</h1><div class="grid">${stat("Servidores", `${o.vms_running} / ${o.vms}`)}${stat("Nodos", o.nodes)}
    ${stat("Usuarios", o.users)}${stat("IPs libres", `${o.ips_free} / ${o.ips_total}`)}${stat("Tareas en curso / en cola", o.tasks_queued)}${stat("Tareas fallidas", o.tasks_failed)}</div>
    <div class="card"><h2>Nodos</h2>${nodesTable(nodes, false)}</div>`);
  checkHealth(nodes);
}

function nodesTable(nodes, actions) {
  if (!nodes.length) return `<div class="empty">Sin nodos. Añade uno en «Nodos».</div>`;
  const pct = (u, l) => (l ? `${u} / ${l} <div class="bar"><i style="width:${Math.min(100, (u / l) * 100)}%"></i></div>` : `${u}`);
  return `<div class="table-wrap"><table><thead><tr><th>Nombre</th><th>Estado</th><th>VMs</th><th>vCPU</th><th>RAM (MB)</th><th>Disco (GB)</th>${actions ? "<th></th>" : ""}</tr></thead><tbody>
    ${nodes.map((n) => `<tr><td><b>${esc(n.name)}</b> ${n.enabled ? "" : badge("stopped", "", "deshabilitado")}<div class="muted mono" style="font-size:12px">${esc(n.api_url)}</div></td>
      <td id="health-${n.id}"><span class="badge">comprobando…</span></td><td>${n.usage.vms}</td>
      <td>${pct(n.usage.vcpus, n.cpu_limit)}</td><td>${pct(n.usage.ram_mb, n.ram_limit_mb)}</td><td>${pct(n.usage.disk_gb, n.disk_limit_gb)}</td>
      ${actions ? `<td style="text-align:right;white-space:nowrap"><button class="btn sm" data-edit="${n.id}">Editar</button> <button class="btn sm danger" data-del="${n.id}">Borrar</button></td>` : ""}</tr>`).join("")}
    </tbody></table></div>`;
}

function checkHealth(nodes) {
  nodes.forEach(async (n) => {
    const h = await api("GET", `/admin/nodes/${n.id}/health`).catch((e) => ({ online: false, error: e.message }));
    const el = $(`#health-${n.id}`); if (!el) return;
    el.innerHTML = h.online
      ? `${badge("running", "live", "online")} <span class="muted" style="font-size:12px">${h.cpus} CPU · ${fmtMB(h.ram_free_mb)} libres · ${h.disk_free_gb} GB libres${h.storage ? " (" + esc(h.storage) + ")" : ""}</span>
        ${h.live_migration ? `<div class="muted" style="font-size:12px">✓ migración en caliente preparada</div>` : ""}`
      : `<span class="badge error" title="${esc(h.error)}">offline</span>`;
  });
}

async function viewAdminVMs() {
  const vms = await api("GET", "/vms?all=true");
  shell("/admin/vms", `<div class="row between"><h1>Servidores virtuales</h1><button class="btn primary" id="new">+ Crear servidor</button></div>
    <div class="card">${vmTable(vms, true)}</div>`);
  $("#new").onclick = async () => {
    const o = await api("GET", "/admin/options");
    const missing = [];
    if (!o.nodes.length) missing.push(o.disabled?.nodes ? `hay ${o.disabled.nodes} nodo(s) pero deshabilitado(s): actívalo en Nodos → Editar → «Habilitado para nuevas VMs»` : "crea un nodo (Nodos)");
    if (!o.plans.length) missing.push("crea un plan (Planes)");
    if (!o.templates.length) missing.push(o.disabled?.templates ? `hay ${o.disabled.templates} plantilla(s) pero inactiva(s): actívala en Plantillas de SO → Editar → «Activa»` : "crea una plantilla de SO (Plantillas de SO)");
    if (!o.users.length) missing.push("crea un usuario");
    if (missing.length) return toast("Para crear un servidor: " + missing.join(" · "), true);
    formModal("Crear servidor", [
      { name: "hostname", label: "Hostname", required: true, placeholder: "srv1.ejemplo.com" },
      { name: "user_id", label: "Cliente", int: true, options: o.users.map((u) => ({ value: u.id, label: u.email })) },
      { name: "plan_id", label: "Plan", int: true, options: o.plans.map((p) => ({ value: p.id, label: `${p.name} (${p.vcpus} vCPU, ${fmtMB(p.ram_mb)}, ${p.disk_gb} GB)` })) },
      { name: "template_id", label: "Sistema operativo", int: true, options: o.templates.map((t) => ({ value: t.id, label: t.name + (t.virt === "lxc" ? " (contenedor LXC)" : "") })) },
      { name: "node_id", label: "Nodo", int: true, options: [{ value: "", label: "Automático (más libre)" }, ...o.nodes.map((n) => ({ value: n.id, label: n.name }))] },
      { name: "password", label: "Contraseña root (vacío = generar)", type: "password" },
      { name: "ssh_key", label: "Clave SSH pública (opcional)", type: "textarea" },
      { name: "assign_ip", label: "Asignar IPv4 del pool", type: "checkbox", value: true },
      { name: "assign_ipv6", label: "Asignar también IPv6 (si hay pool IPv6 compatible)", type: "checkbox", value: true },
    ], null, async (d) => {
      const r = await api("POST", "/admin/vms", d);
      closeModal(); showSecret(`Contraseña root de ${r.vm.hostname}`, r.password); route();
    }, "Crear");
  };
  if (vms.some((v) => BUSY_STATES.includes(v.status))) timers.push(setTimeout(() => { if ($("#modal").classList.contains("hidden")) route(); }, 4000));
}

// CRUD genérico para nodos/planes/plantillas/usuarios
async function viewCrud({ path, title, endpoint, columns, fields, extra }) {
  const items = await api("GET", endpoint);
  shell(path, `<div class="row between"><h1>${title}</h1><button class="btn primary" id="new">+ Añadir</button></div>
    <div class="card">${extra?.table ? extra.table(items) : items.length ? `<div class="table-wrap"><table><thead><tr>${columns.map((c) => `<th>${c[1]}</th>`).join("")}<th></th></tr></thead><tbody>
    ${items.map((it) => `<tr>${columns.map((c) => `<td>${c[2] ? c[2](it[c[0]], it) : esc(it[c[0]])}</td>`).join("")}
    <td style="text-align:right;white-space:nowrap"><button class="btn sm" data-edit="${it.id}">Editar</button> <button class="btn sm danger" data-del="${it.id}">Borrar</button></td></tr>`).join("")}
    </tbody></table></div>` : `<div class="empty">Vacío.</div>`}</div>${extra?.below || ""}`);
  const flds = fields();
  $("#new").onclick = () => formModal(`Añadir — ${title}`, flds(null), null, async (d) => { await api("POST", endpoint, d); closeModal(); toast("Creado"); route(); });
  document.querySelectorAll("[data-edit]").forEach((b) => (b.onclick = () => {
    const it = items.find((x) => x.id === Number(b.dataset.edit));
    formModal(`Editar — ${title}`, flds(it), it, async (d) => { await api("PUT", `${endpoint}/${it.id}`, d); closeModal(); toast("Guardado"); route(); });
  }));
  document.querySelectorAll("[data-del]").forEach((b) => (b.onclick = () => confirmBox("¿Eliminar este elemento?", async () => {
    await api("DELETE", `${endpoint}/${b.dataset.del}`); toast("Eliminado"); route();
  })));
  extra?.after?.(items);
}

const viewNodes = () => viewCrud({
  path: "/admin/nodes", title: "Nodos", endpoint: "/admin/nodes",
  extra: { table: (items) => nodesTable(items, true), after: checkHealth,
    below: `<div class="card muted">Instala el agente en cada servidor Ubuntu con <span class="mono">scripts/install-agent.sh</span>; te mostrará la URL y el token.</div>` },
  fields: () => (it) => [
    { name: "name", label: "Nombre", required: true },
    { name: "api_url", label: "URL del agente", required: true, placeholder: "https://10.0.0.2:8443" },
    { name: "api_token", label: it ? "Token del agente (reintroducir)" : "Token del agente", required: true, type: "password" },
    { name: "bridge", label: "Bridge de red", value: "br0" },
    { name: "migration_address", label: "IP para migrar en caliente (red privada; vacío = la de la URL)", placeholder: "10.0.0.2" },
    { name: "tls_cert", label: "Certificado TLS del agente (PEM, lo muestra install-agent.sh)", type: "textarea", full: true, placeholder: "-----BEGIN CERTIFICATE-----" },
    { name: "cpu_limit", label: "Límite vCPU (0 = sin límite)", type: "number", value: 0 },
    { name: "ram_limit_mb", label: "Límite RAM MB (0 = sin límite)", type: "number", value: 0 },
    { name: "disk_limit_gb", label: "Límite disco GB (0 = sin límite)", type: "number", value: 0 },
    { name: "enabled", label: "Habilitado para nuevas VMs", type: "checkbox", value: true },
  ],
});

const viewPlans = async () => { const storages = await api("GET", "/admin/storages"); return viewCrud({
  path: "/admin/plans", title: "Planes", endpoint: "/admin/plans",
  columns: [["name", "Nombre"], ["vcpus", "vCPU"], ["ram_mb", "RAM", fmtMB], ["disk_gb", "Disco", (v) => v + " GB"],
    ["net_speed_mbps", "Red", (v) => (v ? v + " Mbit/s" : "∞")],
    ["bandwidth_gb", "Tráfico/mes", (v, it) => (v ? `${v} GB · ${{ throttle: "limita", suspend: "suspende", none: "avisa" }[it.overage_action]}` : "∞")], ["cpu_percent", "Límite CPU", (v) => (v ? v + "%" : "—")],
    ["max_snapshots", "Snapshots"], ["max_backups", "Backups"], ["auto_backups_keep", "Auto diarios", (v) => (v ? `${v} días` : "—")], ["extra_ipv4", "IPs extra", (v) => v || "—"],
    ["backup_storage_id", "Destino backups", (v) => (v ? esc(storages.find((s) => s.id === v)?.name || "?") : "solo nodo")]],
  fields: () => () => [
    { name: "name", label: "Nombre", required: true }, { name: "vcpus", label: "vCPU", type: "number", value: 1 },
    { name: "ram_mb", label: "RAM (MB)", type: "number", value: 1024 }, { name: "disk_gb", label: "Disco (GB)", type: "number", value: 20 },
    { name: "net_speed_mbps", label: "Velocidad red Mbit/s (0 = sin límite)", type: "number", value: 0 },
    { name: "cpu_percent", label: "Límite CPU % (0 = sin límite)", type: "number", value: 0 },
    { name: "bandwidth_gb", label: "Tráfico mensual GB (0 = ilimitado)", type: "number", value: 0 },
    { name: "overage_action", label: "Al superar el tráfico", options: [{ value: "throttle", label: "Reducir velocidad" },
      { value: "suspend", label: "Suspender hasta fin de mes" }, { value: "none", label: "Nada (solo informar)" }], value: "throttle" },
    { name: "throttle_mbps", label: "Velocidad reducida (Mbit/s)", type: "number", value: 1 },
    { name: "max_snapshots", label: "Máximo de snapshots", type: "number", value: 2 },
    { name: "max_backups", label: "Máximo de backups manuales", type: "number", value: 2 },
    { name: "auto_backups_keep", label: "Backups diarios a conservar (0 = sin backups automáticos)", type: "number", value: 0, full: true },
    { name: "extra_ipv4", label: "IPv4 adicionales al crear el servidor (además de la principal)", type: "number", value: 0, full: true },
    { name: "backup_storage_id", label: "Destino de los backups", int: true, full: true,
      options: [{ value: "", label: "Solo en el nodo" }, ...storages.map((s) => ({ value: s.id, label: `${s.name} (${s.kind.toUpperCase()})` }))] },
  ],
}); };

const viewTemplates = () => viewCrud({
  path: "/admin/templates", title: "Plantillas de SO", endpoint: "/admin/templates",
  columns: [["name", "Nombre"], ["virt", "Tipo", (v) => (v === "lxc" ? badge("stopped", "", "contenedor LXC") : "VM KVM")],
    ["filename", "Imagen", (v) => `<span class="mono">${esc(v)}</span>`], ["enabled", "Activa", (v) => (v ? "Sí" : "No")]],
  extra: { below: `<div class="card muted"><b>VM KVM:</b> la imagen cloud (.img / .qcow2) debe existir en <span class="mono">/var/lib/vmpanel/templates/</span>
    de cada nodo (descárgalas con <span class="mono">scripts/download-templates.sh</span>).<br><b>Contenedor LXC:</b> una imagen de Incus con cloud-init,
    p. ej. <span class="mono">images:ubuntu/24.04/cloud</span> o <span class="mono">images:debian/12/cloud</span>; el nodo la descarga la primera vez.</div>` },
  fields: () => (it) => [
    { name: "name", label: "Nombre visible", required: true, placeholder: "Ubuntu 24.04 LTS" },
    { name: "virt", label: "Tipo", options: [{ value: "kvm", label: "VM KVM" }, { value: "lxc", label: "Contenedor LXC (Incus)" }], value: "kvm" },
    { name: "filename", label: "Imagen (archivo en el nodo o imagen de Incus)", required: true, placeholder: "ubuntu-24.04.img · images:ubuntu/24.04/cloud" },
    { name: "enabled", label: "Activa", type: "checkbox", value: true },
  ],
});

const viewUsers = () => viewCrud({
  path: "/admin/users", title: "Usuarios", endpoint: "/admin/users",
  columns: [["email", "Email"], ["is_admin", "Rol", (v) => (v ? badge("admin") : "cliente")], ["vms", "VMs", (v, it) => `${v} / ${it.max_vms}`],
    ["has_2fa", "2FA", (v, it) => (v ? `${badge("done", "", "activo")} <button class="btn sm" data-reset2fa="${it.id}">Quitar</button>` : `<span class="muted">—</span>`)]],
  extra: { after: () => document.querySelectorAll("[data-reset2fa]").forEach((b) => (b.onclick = () => confirmBox(
    "Se quitará la verificación en dos pasos de este usuario (por ejemplo, si perdió el móvil y los códigos de recuperación). Podrá entrar solo con su contraseña y volver a activarla.",
    async () => { await api("POST", `/admin/users/${b.dataset.reset2fa}/2fa/reset`); toast("2FA quitado"); route(); }))) },
  fields: () => (it) => [
    { name: "email", label: "Email", required: true, type: "email" },
    { name: "password", label: it ? "Nueva contraseña (vacío = no cambiar)" : "Contraseña", type: "password" },
    { name: "max_vms", label: "Máximo de VMs", type: "number", value: 5 },
    { name: "is_admin", label: "Administrador", type: "checkbox" },
  ],
});

async function viewIPs(openPool) {
  const [pools, nodes] = await Promise.all([api("GET", "/admin/ippools"), api("GET", "/admin/nodes")]);
  const nodeName = (id) => (id ? nodes.find((n) => n.id === id)?.name || id : "Todos");
  shell("/admin/ips", `<div class="row between"><h1>Pools de IP</h1><button class="btn primary" id="new">+ Añadir pool</button></div>
    <div class="card">${pools.length ? `<div class="table-wrap"><table><thead><tr><th>Nombre</th><th>Nodo</th><th>Red</th><th>Uso</th><th>MAC virtuales</th><th></th></tr></thead><tbody>
    ${pools.map((p) => `<tr><td><b>${esc(p.name)}</b> ${badge("stopped", "", "IPv" + p.family)}</td><td>${esc(nodeName(p.node_id))}</td><td>${p.mode === "routed" ? `${badge("stopped", "", "enrutado")}<div class="muted" style="font-size:12px">IPs /${p.prefix} · gw ${esc(p.gateway)}</div>`
        : `${badge("stopped", "", "bridge")}<div class="muted mono" style="font-size:12px">gw ${esc(p.gateway)}/${p.prefix}</div>`}</td>
      <td>${p.used} / ${p.total}<div class="bar"><i style="width:${p.total ? (p.used / p.total) * 100 : 0}%"></i></div></td>
      <td>${p.mode === "routed" || p.family === 6 ? `<span class="muted">no necesarias</span>` : `${p.with_mac} / ${p.total} con MAC`} ${p.require_mac ? `<div>${badge("pending", "", "exige MAC")}</div>
        <div class="muted" style="font-size:12px">${p.free_usable} IPs libres asignables</div>` : ""}</td>
      <td style="text-align:right;white-space:nowrap"><button class="btn sm" data-ips="${p.id}">Ver IPs</button>
        <button class="btn sm" data-edit="${p.id}">Editar</button> <button class="btn sm danger" data-del="${p.id}">Borrar</button></td></tr>`).join("")}
    </tbody></table></div>` : `<div class="empty">Sin pools.</div>`}</div><div id="iplist"></div>
    <div class="card muted">Si tu proveedor bloquea las MAC desconocidas (Hetzner, OVH…), pide una <b>MAC virtual</b> para cada IP adicional,
      asígnala aquí y marca el pool como «exige MAC». Las VMs usarán la MAC de su IP. Para IPs sueltas (/32) indica prefijo 32 y el gateway del proveedor.
      <br><br>Alternativa sin MAC virtuales ni bridge: crea el pool en <b>modo enrutado</b>. El nodo responde por las IPs de sus VMs y las enruta;
      el proveedor solo ve la MAC del servidor. Funciona con IPs adicionales sueltas y con subredes enrutadas al servidor.
      <br><br><b>IPv6:</b> crea un pool con un rango IPv6 (p. ej. de tu /64: 2001:db8:1::100 – 2001:db8:1::1ff) en el mismo modo que el de IPv4.
      Cada VM recibe una dirección; en modo enrutado su gateway es fe80::1 y el nodo responde por ella (proxy NDP).</div>`);
  const nodeOpts = [{ value: "", label: "Todos los nodos" }, ...nodes.map((n) => ({ value: n.id, label: n.name }))];
  const commonFields = [
    { name: "name", label: "Nombre", required: true },
    { name: "node_id", label: "Nodo", int: true, options: nodeOpts },
    { name: "mode", label: "Modo de red", full: true, value: "bridge", options: [
      { value: "bridge", label: "Bridge (br0; MAC virtual si el proveedor la exige)" },
      { value: "routed", label: "Enrutado (sin bridge ni MAC virtuales)" }] },
    { name: "gateway", label: "Gateway (enrutado: se ignora)", placeholder: "203.0.113.1 · fe80::1" },
    { name: "prefix", label: "Prefijo (vacío: 24 IPv4 / 64 IPv6)", type: "number", value: "" },
    { name: "dns", label: "DNS (separados por coma)", value: "1.1.1.1,8.8.8.8", full: true },
    { name: "require_mac", label: "El proveedor exige MAC virtuales: no asignar IPs sin MAC", type: "checkbox" },
  ];
  $("#new").onclick = () => formModal("Nuevo pool de IP", [
    commonFields[0], commonFields[1],
    { name: "first_ip", label: "Primera IP", required: true, placeholder: "203.0.113.10" },
    { name: "last_ip", label: "Última IP", required: true, placeholder: "203.0.113.50" },
    ...commonFields.slice(2),
  ], null, async (d) => { await api("POST", "/admin/ippools", d); closeModal(); toast("Pool creado"); route(); });
  document.querySelectorAll("[data-edit]").forEach((b) => (b.onclick = () => {
    const p = pools.find((x) => x.id === Number(b.dataset.edit));
    formModal(`Editar pool «${p.name}»`, commonFields, p, async (d) => {
      await api("PUT", `/admin/ippools/${p.id}`, d); closeModal(); toast("Guardado"); route(); });
  }));
  document.querySelectorAll("[data-del]").forEach((b) => (b.onclick = () => confirmBox("¿Eliminar el pool y sus IPs?", async () => { await api("DELETE", `/admin/ippools/${b.dataset.del}`); route(); })));
  const showIps = async (poolId) => {
    const p = pools.find((x) => x.id === poolId);
    const ips = await api("GET", `/admin/ippools/${poolId}/ips`);
    $("#iplist").innerHTML = `<div class="card"><div class="row between"><h2 style="margin:0">IPs de «${esc(p.name)}»</h2>
        <button class="btn" id="import">Importar MACs</button></div>
      <div class="table-wrap" style="margin-top:12px"><table><thead><tr><th>IP</th><th>MAC virtual</th><th>Servidor</th><th></th></tr></thead><tbody>
      ${ips.map((i) => `<tr><td class="mono">${esc(i.address)}</td>
        <td class="mono">${i.mac ? esc(i.mac) : `<span class="muted" style="font-family:system-ui">${p.require_mac ? "sin MAC — no se asignará" : "—"}</span>`}
          ${i.mac_pending ? `<div style="font-family:system-ui;font-size:12px;color:var(--warn)">⚠ la VM aún usa otra MAC (aplícala desde la ficha de la VM o al reinstalar)</div>` : ""}</td>
        <td>${i.vm_id ? `<a href="#/vm/${i.vm_id}">${esc(i.vm)}</a>` : i.stale_on
          ? `<span style="color:var(--warn)">en cuarentena: ${esc(i.stale_on)} aún la tiene configurada (hasta aplicar su red o reinstalarla)</span>` : `<span class="muted">libre</span>`}</td>
        <td style="text-align:right"><button class="btn sm" data-mac="${i.id}">${i.mac ? "Cambiar MAC" : "Poner MAC"}</button></td></tr>`).join("")}
      </tbody></table></div></div>`;
    $("#iplist").scrollIntoView({ behavior: "smooth", block: "start" });
    $("#import").onclick = () => {
      const box = modal(`<h2>Importar MACs virtuales</h2>
        <p class="muted">Una línea por IP con su MAC, tal como te la da el proveedor. Se admiten «:» o «-» y el orden «IP MAC» o «MAC IP».
          Se aplica todo o nada: si una línea es incorrecta no se cambia ninguna.</p>
        <textarea id="macs" rows="10" class="mono" placeholder="203.0.113.10 00:50:56:00:12:34&#10;203.0.113.11 00:50:56:00:12:35"></textarea>
        <div class="row" style="justify-content:flex-end;margin-top:14px"><button class="btn" data-close>Cancelar</button><button class="btn primary" id="doimport">Importar</button></div>`);
      box.querySelector("[data-close]").onclick = closeModal;
      box.querySelector("#doimport").onclick = async () => {
        try {
          const r = await api("POST", `/admin/ippools/${poolId}/macs`, { text: box.querySelector("#macs").value });
          closeModal();
          toast(`${r.updated} MACs asignadas` + (r.pending ? ` · ${r.pending} VMs tienen el cambio pendiente de aplicar` : ""));
          await viewIPs(poolId);
        } catch (e) { toast(e.message, true); }
      };
    };
    document.querySelectorAll("[data-mac]").forEach((b) => (b.onclick = () => {
      const ip = ips.find((x) => x.id === Number(b.dataset.mac));
      formModal(`MAC virtual de ${ip.address}`, [{ name: "mac", label: "MAC (vacío = quitar)", placeholder: "00:50:56:00:12:34", full: true }], ip, async (d) => {
        const r = await api("PUT", `/admin/ips/${ip.id}`, d);
        closeModal();
        toast(r.mac_pending ? `MAC guardada. Aplícala en ${ip.vm} con «Aplicar ahora» o al reinstalar.` : "MAC guardada");
        await viewIPs(poolId);
      });
    }));
  };
  document.querySelectorAll("[data-ips]").forEach((b) => (b.onclick = () => showIps(Number(b.dataset.ips))));
  if (openPool) await showIps(openPool);
}

async function viewBackups() {
  const r = await api("GET", "/admin/backups");
  // en los incrementales, lo que ocupa de verdad cada uno es lo que añadió (el resto lo comparte)
  const total = r.items.filter((b) => b.status === "ready").reduce((a, b) => a + (b.format === "incremental" ? b.new_bytes : b.size_bytes), 0);
  shell("/admin/backups", `<div class="row between"><h1>Backups</h1><button class="btn" id="run">Ejecutar backups automáticos ahora</button></div>
    <div class="grid"><div class="stat"><div class="k">Backups disponibles</div><div class="v">${r.items.filter((b) => b.status === "ready").length}</div></div>
    <div class="stat"><div class="k">Espacio ocupado</div><div class="v">${fmtBytes(total)}</div></div>
    <div class="stat"><div class="k">Ronda automática diaria</div><div class="v">${String(r.auto_hour).padStart(2, "0")}:00</div></div></div>
    <div class="card">${r.items.length ? `<div class="table-wrap"><table><thead><tr><th>Fecha</th><th>Servidor</th><th>Nodo</th><th>Tipo</th><th>Tamaño</th><th>Ubicación</th><th>Estado</th></tr></thead><tbody>
    ${r.items.map((b) => `<tr><td>${fmtDate(b.created_at)}</td><td><a href="#/vm/${b.vm_id}">${esc(b.hostname)}</a></td><td>${esc(b.node)}</td>
      <td>${badge(b.kind)}${b.format === "incremental" ? " " + badge("incremental", "", "incremental") : ""}</td>
      <td>${b.size_bytes ? fmtBytes(b.size_bytes) : "—"}${b.format === "incremental" && b.size_bytes ? `<div class="muted" style="font-size:12px">+${fmtBytes(b.new_bytes)} nuevos</div>` : ""}</td><td>${esc(b.location || "—")}
        ${b.status === "ready" && b.message ? `<div style="font-size:12px;color:var(--warn)">${esc(b.message)}</div>` : ""}</td>
      <td>${badge(b.status)}${b.status === "failed" ? `<div class="muted" style="font-size:12px">${esc(b.message)}</div>` : ""}</td></tr>`).join("")}
    </tbody></table></div>` : `<div class="empty">Sin backups.</div>`}</div>
    <div class="card muted">Los backups se guardan en <span class="mono">/var/lib/vmpanel/backups</span> de cada nodo. Monta ahí un NFS o un disco aparte
      para que sobrevivan a un fallo del nodo. Los backups automáticos se configuran por plan.</div>`);
  $("#run").onclick = async () => { await api("POST", "/admin/backups/run"); toast("Ronda de backups iniciada"); setTimeout(route, 2000); };
  if (r.items.some((b) => ["pending", "running", "restoring", "deleting"].includes(b.status))) timers.push(setTimeout(route, 5000));
}

async function viewTraffic() {
  const r = await api("GET", "/admin/traffic");
  const total = r.items.reduce((a, v) => a + v.used, 0);
  const over = r.items.filter((v) => v.percent != null && v.percent >= 100).length;
  const near = r.items.filter((v) => v.percent != null && v.percent >= 80 && v.percent < 100).length;
  const stat = (k, v) => `<div class="stat"><div class="k">${k}</div><div class="v">${v}</div></div>`;
  shell("/admin/traffic", `<h1>Tráfico del periodo actual</h1>
    <div class="grid">${stat("Tráfico total", fmtGB(total))}${stat("Por encima del límite", over)}${stat("Por encima del 80%", near)}
      ${stat("Se contabiliza", r.count_mode === "out" ? "Salida" : "Entrada + salida")}</div>
    <div class="card">${r.items.length ? `<div class="table-wrap"><table><thead><tr><th>Servidor</th><th>Cliente</th><th>Entrada</th><th>Salida</th>
      <th style="min-width:180px">Uso del periodo</th><th>Se reinicia</th><th>Estado</th><th></th></tr></thead><tbody>
    ${r.items.map((v) => {
      const cls = v.percent == null ? "" : v.percent >= 100 ? "over" : v.percent >= 80 ? "warn" : "";
      const state = v.suspended_traffic ? badge("error", "", "suspendido") : v.throttled ? badge("pending", "", "limitado")
        : v.exempt ? badge("stopped", "", "sin límite este periodo") : "";
      return `<tr><td><a href="#/vm/${v.id}"><b>${esc(v.hostname)}</b></a><div class="muted" style="font-size:12px">${esc(v.node)}</div></td>
        <td>${esc(v.user)}</td><td>${fmtBytes(v.in)}</td><td>${fmtBytes(v.out)}</td>
        <td><b>${fmtGB(v.used)}</b> <span class="muted">${v.limit ? "/ " + fmtGB(v.limit) + " · " + v.percent + "%" : "· sin límite"}</span>
          ${v.limit ? `<div class="bar"><i class="${cls}" style="width:${Math.min(100, v.percent)}%"></i></div>` : ""}</td>
        <td style="white-space:nowrap">${fmtDay(v.resets_on)}<div class="muted" style="font-size:12px">día ${v.billing_day}</div></td>
        <td>${state}</td><td style="text-align:right"><button class="btn sm" data-reset="${v.id}" ${v.used ? "" : "disabled"}>Poner a cero</button></td></tr>`;
    }).join("")}</tbody></table></div>` : `<div class="empty">Sin servidores.</div>`}</div>
    <div class="card muted">Los contadores se leen de los nodos cada pocos minutos. Cada servidor tiene su ciclo: del día de su
      ciclo (1 = mes natural) al anterior del mes siguiente, en UTC. Al empezar el ciclo nuevo se levantan automáticamente las
      limitaciones y suspensiones por tráfico. El ciclo de cada servidor se cambia en su página.</div>`);
  document.querySelectorAll("[data-reset]").forEach((b) => (b.onclick = () => confirmBox("¿Poner a cero el tráfico de su periodo actual?", async () => {
    await api("POST", `/admin/vms/${b.dataset.reset}/traffic/reset`); toast("Tráfico reiniciado"); route(); })));
  timers.push(setTimeout(route, 60000));
}

// ---------------- auditoría ----------------
const AUDIT_LABELS = {
  "auth.login": "Inicio de sesión", "auth.logout": "Cierre de sesión", "auth.acceso_directo": "Acceso directo (WHMCS)",
  "2fa.preparar": "2FA: preparar", "2fa.activar": "2FA activado", "2fa.desactivar": "2FA desactivado", "2fa.códigos_nuevos": "2FA: códigos nuevos",
  "apikey.crear": "Clave de API creada", "apikey.revocar": "Clave de API revocada", "cuenta.contraseña": "Contraseña cambiada", "cuenta.avisos": "Avisos por email",
  "vm.crear": "Crear VM", "vm.eliminar": "Eliminar VM", "vm.energía": "Encender/apagar/reiniciar", "vm.reinstalar": "Reinstalar", "vm.consola": "Abrir consola VNC",
  "vm.contraseña_root": "Contraseña root", "vm.iso": "Montar/expulsar ISO", "vm.rescate_entrar": "Entrar en rescate", "vm.rescate_salir": "Salir de rescate",
  "vm.snapshot_crear": "Crear snapshot", "vm.snapshot_revertir": "Revertir snapshot", "vm.snapshot_borrar": "Borrar snapshot",
  "vm.backup_crear": "Crear backup", "vm.backup_restaurar": "Restaurar backup", "vm.backup_borrar": "Borrar backup",
  "vm.suspender": "Suspender VM", "vm.reactivar": "Reactivar VM", "vm.cambiar_plan": "Cambiar plan", "vm.migrar": "Migrar VM",
  "vm.aplicar_red": "Aplicar red", "vm.ipv6_asignar": "Asignar IPv6", "vm.ipv6_quitar": "Quitar IPv6",
  "vm.tráfico_reset": "Tráfico a cero", "vm.tráfico_exención": "Exención de tráfico",
  "usuario.crear": "Crear usuario", "usuario.editar": "Editar usuario", "usuario.eliminar": "Eliminar usuario", "usuario.2fa_quitar": "Quitar 2FA a usuario",
  "usuario.acceso_directo_emitir": "Emitir acceso directo", "ajustes.guardar": "Guardar ajustes",
  "nodo.crear": "Crear nodo", "nodo.editar": "Editar nodo", "nodo.eliminar": "Eliminar nodo",
};

async function viewAudit(query) {
  const f = Object.fromEntries(query.entries());
  const page = Number(f.page || 1);
  const qs = new URLSearchParams(Object.entries(f).filter(([k, v]) => v && k !== "page"));
  const r = await api("GET", `/admin/audit?${qs}&page=${page}&per_page=50`);
  const pages = Math.max(1, Math.ceil(r.total / r.per_page));
  const go = (p) => { const q = new URLSearchParams(qs); if (p > 1) q.set("page", p); location.hash = `#/admin/audit${q.toString() ? "?" + q : ""}`; };
  shell("/admin/audit", `<div class="row between"><h1>Auditoría</h1><div class="row">
      <button class="btn" id="verify">Verificar integridad</button><a class="btn" href="/api/admin/audit.csv?${qs}">Exportar CSV</a></div></div>
    <div class="card"><form id="af" class="form-grid" style="grid-template-columns:repeat(auto-fit,minmax(150px,1fr));align-items:end">
      ${field({ name: "user", label: "Usuario (email)" }, f.user)}${field({ name: "action", label: "Acción contiene" }, f.action)}
      ${field({ name: "vm_id", label: "VM #" }, f.vm_id)}${field({ name: "ip", label: "IP" }, f.ip)}
      ${field({ name: "since", label: "Desde", type: "date" }, f.since)}${field({ name: "until", label: "Hasta", type: "date" }, f.until)}
      ${field({ name: "failed", label: "Solo fallidas", type: "checkbox" }, f.failed === "true")}
      <div class="row"><button class="btn primary">Filtrar</button><a class="btn" href="#/admin/audit">Limpiar</a></div></form></div>
    <div class="card">${r.items.length ? `<div class="table-wrap"><table><thead><tr><th>Fecha</th><th>Usuario</th><th>Acción</th><th>Objetivo</th><th>Resultado</th><th>IP</th></tr></thead><tbody>
      ${r.items.map((e) => `<tr><td class="muted" style="font-size:12px;white-space:nowrap">${fmtDate(e.created_at)}</td>
        <td>${esc(e.user || "—")}<div class="muted" style="font-size:12px">${esc(e.via)}</div></td>
        <td>${esc(AUDIT_LABELS[e.action] || e.action)}</td>
        <td>${e.vm_id ? `<a href="#/vm/${e.vm_id}">${esc(e.target)}</a>` : esc(e.target)}</td>
        <td>${e.success ? badge("done", "", "correcto") : badge("failed", "", "fallido")}<div class="muted" style="font-size:12px">${esc(e.detail)}</div></td>
        <td class="mono" style="font-size:12px">${esc(e.ip)}</td></tr>`).join("")}</tbody></table></div>
      <div class="row between" style="margin-top:12px"><span class="muted">${r.total} entradas · página ${page} de ${pages}</span>
        <div class="row"><button class="btn sm" id="prev" ${page <= 1 ? "disabled" : ""}>← Anterior</button><button class="btn sm" id="next" ${page >= pages ? "disabled" : ""}>Siguiente →</button></div></div>`
      : `<div class="empty">Sin entradas con esos filtros.</div>`}</div>`);
  $("#af").onsubmit = (e) => {
    e.preventDefault(); const d = formData(e.target); const q = new URLSearchParams();
    for (const [k, v] of Object.entries(d)) if (v !== null && v !== false && v !== "") q.set(k, v === true ? "true" : v);
    location.hash = `#/admin/audit${q.toString() ? "?" + q : ""}`;
  };
  const pv = $("#prev"), nx = $("#next");
  if (pv) pv.onclick = () => go(page - 1);
  if (nx) nx.onclick = () => go(page + 1);
  $("#verify").onclick = async () => {
    const v = await api("GET", "/admin/audit/verify");
    v.ok ? toast(`Integridad correcta: ${v.checked} entradas encadenadas sin alteraciones`)
      : toast(`¡Registro alterado! Entrada #${v.bad_id}: ${v.reason} (comprobadas ${v.checked} antes)`, true);
  };
}

// ---------------- ISOs ----------------
async function viewIsos() {
  shell("/admin/isos", `<div class="row between"><h1>ISOs</h1><button class="btn primary" id="new">+ Añadir ISO</button></div>
    <div class="card" id="isos"><div class="muted">Consultando los nodos…</div></div>
    <div class="card muted">Cada nodo descarga la ISO de la URL a <span class="mono">/var/lib/vmpanel/isos/</span> (con verificación SHA-256 si la indicas).
      También puedes copiar ISOs a mano a esa carpeta y añadirlas aquí con la misma URL de origen.
      Las ISOs públicas las ven los clientes; las privadas, solo los administradores.</div>`);
  const isos = await api("GET", "/admin/isos");
  const el = $("#isos"); if (!el) return;
  el.innerHTML = isos.length ? `<div class="table-wrap"><table><thead><tr><th>Nombre</th><th>Archivo</th><th>Visible</th><th>En los nodos</th><th></th></tr></thead><tbody>
    ${isos.map((i) => `<tr><td><b>${esc(i.name)}</b></td><td class="mono" style="font-size:12px">${esc(i.filename)}</td>
      <td>${i.public ? "clientes" : "solo admin"}</td>
      <td>${Object.entries(i.nodes).map(([n, size]) => `<div style="font-size:12px">${esc(n)}: ${size === null || size === undefined ? `<span class="muted">no está (o descargando)</span>` : badge("done", "", fmtBytes(size))}</div>`).join("") || "—"}</td>
      <td style="text-align:right;white-space:nowrap"><button class="btn sm" data-sync="${i.id}">Descargar donde falte</button>
        <button class="btn sm" data-edit="${i.id}">Editar</button> <button class="btn sm danger" data-del="${i.id}">Borrar</button></td></tr>`).join("")}
    </tbody></table></div>` : `<div class="empty">Sin ISOs.</div>`;
  $("#new").onclick = () => formModal("Añadir ISO", [
    { name: "name", label: "Nombre visible", required: true, placeholder: "SystemRescue 11" },
    { name: "url", label: "URL de descarga", required: true, full: true, placeholder: "https://…/systemrescue.iso" },
    { name: "sha256", label: "SHA-256 (opcional, recomendado)", full: true },
    { name: "public", label: "Visible para los clientes", type: "checkbox", value: true },
  ], null, async (d) => { d.sha256 = d.sha256 || ""; await api("POST", "/admin/isos", d); closeModal(); toast("Descargando en los nodos (ver Tareas)"); route(); });
  el.querySelectorAll("[data-sync]").forEach((b) => (b.onclick = async () => {
    const r = await api("POST", `/admin/isos/${b.dataset.sync}/sync`); toast(r.started.length ? "Descargando en: " + r.started.join(", ") : "Ya está en todos los nodos"); }));
  el.querySelectorAll("[data-edit]").forEach((b) => (b.onclick = () => {
    const it = isos.find((x) => x.id === Number(b.dataset.edit));
    formModal("Editar ISO", [{ name: "name", label: "Nombre visible", required: true }, { name: "public", label: "Visible para los clientes", type: "checkbox" }], it,
      async (d) => { await api("PUT", `/admin/isos/${it.id}`, { ...it, ...d }); closeModal(); route(); });
  }));
  el.querySelectorAll("[data-del]").forEach((b) => (b.onclick = () => confirmBox("Se borrará la ISO de todos los nodos.", async () => {
    await api("DELETE", `/admin/isos/${b.dataset.del}`); toast("Eliminada"); route(); })));
}

// ---------------- destinos remotos de backups ----------------
function storageFields(kind, it) {
  const secret = (name, label) => ({ name, label: it?.["has_" + name] ? `${label} (vacío = no cambiar)` : label, type: name === "private_key" ? "textarea" : "password", full: name === "private_key" });
  const common = [{ name: "name", label: "Nombre", required: true, placeholder: kind === "s3" ? "Backblaze B2" : "Servidor de backups" }];
  const tail = [{ name: "keep_local", label: "Conservar también la copia en el nodo (restauración más rápida)", type: "checkbox", value: true }];
  if (kind === "s3") return [...common,
    { name: "endpoint", label: "Endpoint (vacío = Amazon S3)", placeholder: "https://s3.eu-central-003.backblazeb2.com" },
    { name: "region", label: "Región", placeholder: "eu-central-003" },
    { name: "bucket", label: "Bucket", required: true }, { name: "prefix", label: "Prefijo (carpeta)", placeholder: "vmpanel/" },
    { name: "access_key", label: "Access key", required: true }, secret("secret_key", "Secret key"),
    { name: "path_style", label: "Direccionamiento path-style (MinIO y similares)", type: "checkbox" }, ...tail];
  return [...common,
    { name: "host", label: "Host", required: true }, { name: "port", label: "Puerto", type: "number", value: 22 },
    { name: "username", label: "Usuario", required: true }, { name: "prefix", label: "Ruta remota", placeholder: "/srv/backups/vmpanel" },
    secret("password", "Contraseña (o usa clave privada)"), secret("private_key", "Clave privada (OpenSSH/PEM, sin contraseña)"),
    { name: "host_fingerprint", label: "Huella del servidor (SHA256:…) — recomendada; «Probar» te la muestra", full: true }, ...tail];
}

async function viewStorages() {
  const items = await api("GET", "/admin/storages");
  shell("/admin/storages", `<div class="row between"><h1>Destinos de backup</h1><div class="row">
      <button class="btn primary" data-new="s3">+ S3 / compatible</button><button class="btn primary" data-new="sftp">+ SFTP</button></div></div>
    <div class="card">${items.length ? `<div class="table-wrap"><table><thead><tr><th>Nombre</th><th>Tipo</th><th>Destino</th><th>Copia local</th><th>Usado por</th><th></th></tr></thead><tbody>
    ${items.map((s) => `<tr><td><b>${esc(s.name)}</b></td><td>${s.kind.toUpperCase()}</td>
      <td class="mono" style="font-size:12px">${s.kind === "s3" ? esc(`${s.endpoint || "aws"} · ${s.bucket}/${s.prefix || ""}`) : esc(`${s.username}@${s.host}:${s.port} ${s.prefix || "~"}`)}
        ${s.kind === "sftp" && !s.host_fingerprint ? `<div style="color:var(--warn);font-family:system-ui">⚠ huella del servidor sin fijar</div>` : ""}</td>
      <td>${s.keep_local ? "sí" : "no"}</td><td>${s.plans.length ? esc(s.plans.join(", ")) : "<span class='muted'>ningún plan</span>"}<div class="muted" style="font-size:12px">${s.backups} backups</div></td>
      <td style="text-align:right;white-space:nowrap"><button class="btn sm" data-test="${s.id}">Probar</button> <button class="btn sm" data-edit="${s.id}">Editar</button>
        <button class="btn sm danger" data-del="${s.id}">Borrar</button></td></tr>`).join("")}</tbody></table></div>`
      : `<div class="empty">Sin destinos remotos: los backups se guardan solo en los nodos.</div>`}</div>
    <div class="card muted">Los backups los sube cada nodo directamente al destino, así que el destino debe ser accesible desde los nodos.
      Después asigna el destino a uno o varios planes. Compatible con Amazon S3, Backblaze B2, Wasabi, Cloudflare R2, MinIO y cualquier servidor SFTP.</div>`);
  const save = (kind, it) => formModal(`${it ? "Editar" : "Nuevo"} destino ${kind.toUpperCase()}`, storageFields(kind, it), it,
    async (d) => { await api(it ? "PUT" : "POST", `/admin/storages${it ? "/" + it.id : ""}`, { ...d, kind }); closeModal(); toast("Guardado"); route(); });
  document.querySelectorAll("[data-new]").forEach((b) => (b.onclick = () => save(b.dataset.new)));
  document.querySelectorAll("[data-edit]").forEach((b) => (b.onclick = () => { const it = items.find((x) => x.id === Number(b.dataset.edit)); save(it.kind, it); }));
  document.querySelectorAll("[data-del]").forEach((b) => (b.onclick = () => confirmBox("¿Borrar este destino?", async () => {
    await api("DELETE", `/admin/storages/${b.dataset.del}`); toast("Eliminado"); route(); })));
  document.querySelectorAll("[data-test]").forEach((b) => (b.onclick = async () => {
    const it = items.find((x) => x.id === Number(b.dataset.test));
    b.disabled = true; b.textContent = "Probando…";
    try {
      const res = await api("POST", `/admin/storages/${it.id}/test`);
      const fp = res.find((r) => r.fingerprint)?.fingerprint;
      const box = modal(`<h2>Prueba de «${esc(it.name)}»</h2><table><tbody>${res.map((r) => `<tr><td><b>${esc(r.node)}</b></td>
        <td>${r.ok ? badge("done", "", "correcto") : badge("failed", "", "error")}</td><td class="muted" style="font-size:12px">${esc(r.error || "")}</td></tr>`).join("")}</tbody></table>
        ${fp ? `<p>Huella del servidor SFTP:</p><div class="secret">${esc(fp)}</div>` : ""}
        <div class="row" style="justify-content:flex-end;margin-top:16px">
        ${fp && it.host_fingerprint !== fp ? `<button class="btn" id="pin">Fijar esta huella</button>` : ""}<button class="btn primary" data-close>Cerrar</button></div>`);
      box.querySelector("[data-close]").onclick = closeModal;
      const pin = box.querySelector("#pin");
      if (pin) pin.onclick = async () => { await api("PUT", `/admin/storages/${it.id}`, { ...it, host_fingerprint: fp }); closeModal(); toast("Huella fijada"); route(); };
    } catch (e) { toast(e.message, true); }
    b.disabled = false; b.textContent = "Probar";
  }));
}

// ---------------- ajustes: email ----------------
async function viewSettings() {
  const [s, emails, tpls, keys] = await Promise.all([api("GET", "/admin/settings"), api("GET", "/admin/emails"), api("GET", "/templates"), api("GET", "/admin/apikeys")]);
  const tplOpts = [{ value: "", label: "— sin configurar —" }, ...tpls.map((t) => ({ value: String(t.id), label: t.name }))];
  const bool = (v) => v === true || v === "true";
  shell("/admin/settings", `<h1>Ajustes</h1>
    <div class="card"><h2>Servidor de correo (SMTP)</h2><form id="smtp"><div class="form-grid">
      ${field({ name: "smtp_host", label: "Servidor SMTP", placeholder: "smtp.ejemplo.com" }, s.smtp_host)}
      ${field({ name: "smtp_port", label: "Puerto", type: "number" }, s.smtp_port)}
      ${field({ name: "smtp_security", label: "Seguridad", options: [{ value: "starttls", label: "STARTTLS (587)" }, { value: "ssl", label: "SSL/TLS (465)" }, { value: "none", label: "Ninguna (solo redes de confianza)" }] }, s.smtp_security)}
      ${field({ name: "smtp_user", label: "Usuario" }, s.smtp_user)}
      ${field({ name: "smtp_password", label: s.has_smtp_password ? "Contraseña (vacío = no cambiar)" : "Contraseña", type: "password" }, "")}
      ${field({ name: "mail_from", label: "Remitente", placeholder: "avisos@ejemplo.com" }, s.mail_from)}
      ${field({ name: "mail_from_name", label: "Nombre del remitente" }, s.mail_from_name)}
      ${field({ name: "panel_url", label: "URL del panel (para los enlaces)", placeholder: "https://panel.ejemplo.com" }, s.panel_url)}
      ${field({ name: "admin_emails", label: "Emails de administración (coma; vacío = todos los admins)", full: true }, s.admin_emails)}
    </div><h2 style="margin-top:20px">Avisos activos</h2>
      ${Object.entries(s.events).map(([k, label]) => field({ name: "notify_" + k, label, type: "checkbox" }, bool(s["notify_" + k]))).join("")}
      <h2 style="margin-top:20px">Modo rescate</h2>
      <p class="muted" style="margin-top:0">Sistema que arranca en modo rescate. Si una VM se creó con esa misma plantilla se usa la alternativa
        (dos discos de la misma imagen comparten el UUID del sistema de archivos y el rescate podría arrancar el disco del cliente).</p>
      <div class="form-grid">${field({ name: "rescue_template", label: "Plantilla de rescate", options: tplOpts }, s.rescue_template)}
        ${field({ name: "rescue_template_alt", label: "Alternativa (otra distribución)", options: tplOpts }, s.rescue_template_alt)}</div>
      <h2 style="margin-top:20px">Backups</h2>
      <div class="form-grid">${field({ name: "backup_format", label: "Formato de los backups nuevos", options: [
        { value: "incremental", label: "Incremental (solo los cambios; recomendado)" }, { value: "full", label: "Completo (un qcow2 comprimido por backup)" }] }, s.backup_format)}</div>
      ${field({ name: "backup_download", label: "Los clientes pueden descargar sus backups", type: "checkbox" }, bool(s.backup_download))}
      <h2 style="margin-top:20px">Ciclo del tráfico</h2>
      <div class="form-grid">${field({ name: "billing_cycle", label: "Servidores nuevos", options: [
        { value: "calendar", label: "Mes natural (se reinicia el día 1)" }, { value: "creation", label: "Desde el día de alta de cada servidor" }] }, s.billing_cycle)}</div>
      <p class="muted" style="margin:4px 0 0">Los existentes conservan el suyo (se cambia en la página de cada servidor). El módulo de WHMCS usa la fecha de facturación del servicio.</p>
      <h2 style="margin-top:20px">DNS inverso (rDNS)</h2>
      <p class="muted" style="margin-top:0">Con PowerDNS el panel publica los PTR él solo (necesita las zonas inversas de tus redes).
        Sin él, se guardan y se exportan en CSV para cargarlos en el panel del proveedor.</p>
      <div class="form-grid">${field({ name: "rdns_provider", label: "Publicar en", options: [{ value: "", label: "— ninguno (solo guardar / CSV) —" }, { value: "powerdns", label: "PowerDNS (API)" }] }, s.rdns_provider)}
        ${field({ name: "pdns_url", label: "URL de la API de PowerDNS", placeholder: "http://ns1.ejemplo.com:8081" }, s.pdns_url)}
        ${field({ name: "pdns_api_key", label: s.has_pdns_api_key ? "Clave de la API (vacío = no cambiar)" : "Clave de la API", type: "password" }, "")}
        ${field({ name: "pdns_server", label: "Servidor (server_id)" }, s.pdns_server || "localhost")}
        ${field({ name: "rdns_default", label: "PTR de las IPs nuevas", options: [{ value: "hostname", label: "El nombre del servidor" }, { value: "", label: "Ninguno" }] }, s.rdns_default)}</div>
      ${field({ name: "rdns_client_edit", label: "Los clientes pueden cambiar el DNS inverso de sus IPs", type: "checkbox" }, bool(s.rdns_client_edit))}
      ${field({ name: "rdns_require_forward", label: "Exigir que el nombre resuelva a la IP (evita PTR a dominios ajenos)", type: "checkbox" }, bool(s.rdns_require_forward))}
      <div class="row" style="margin-top:6px"><button type="button" class="btn sm" id="rdns-test">Probar PowerDNS</button>
        <button type="button" class="btn sm" id="rdns-resync">Publicar todos los PTR</button><a class="btn sm" href="/api/admin/rdns.csv">Exportar CSV</a></div>
      <h2 style="margin-top:20px">Registro de auditoría</h2>
      <div class="form-grid">${field({ name: "audit_days", label: "Días que se conserva (0 = siempre)" }, s.audit_days)}</div>
      <div class="row" style="margin-top:18px"><button class="btn primary">Guardar</button></div></form></div>
    <div class="card"><h2>Enviar email de prueba</h2><form id="test" class="row" style="flex-wrap:nowrap">
      <input name="to" type="email" required value="${esc(ME.email)}"><button class="btn" style="white-space:nowrap">Enviar prueba</button></form>
      <p class="muted" style="margin-bottom:0">Guarda los ajustes antes de probar.</p></div>
    <div class="card"><h2>Claves de API de todos los usuarios</h2>${keys.length ? `<div class="table-wrap"><table><thead><tr><th>Usuario</th><th>Nombre</th><th>Permisos</th><th>Último uso</th><th></th></tr></thead><tbody>
      ${keys.map((k) => `<tr><td>${esc(k.user)} ${k.is_admin ? badge("admin") : ""}</td><td><b>${esc(k.name)}</b><div class="mono muted" style="font-size:12px">${esc(k.prefix)}</div></td>
        <td>${k.read_only ? "solo lectura" : "lectura y escritura"}${k.allowed_ips ? `<div class="muted" style="font-size:12px">desde ${esc(k.allowed_ips)}</div>` : `<div style="font-size:12px;color:var(--warn)">desde cualquier IP</div>`}</td>
        <td class="muted" style="font-size:12px">${k.last_used_at ? fmtDate(k.last_used_at) + " · " + esc(k.last_used_ip) : "nunca"}</td>
        <td style="text-align:right"><button class="btn sm danger" data-revoke="${k.id}">Revocar</button></td></tr>`).join("")}</tbody></table></div>`
      : `<div class="empty">Ningún usuario tiene claves de API.</div>`}</div>
    <div class="card"><h2>Últimos emails</h2>${emails.length ? `<div class="table-wrap"><table><thead><tr><th>Fecha</th><th>Para</th><th>Asunto</th><th>Estado</th><th></th></tr></thead><tbody>
      ${emails.map((m) => `<tr><td class="muted">${fmtDate(m.created_at)}</td><td>${esc(m.to)}</td><td>${esc(m.subject)}</td>
        <td>${badge({ sent: "done", pending: "pending", failed: "failed" }[m.status], "", { sent: "enviado", pending: "pendiente", failed: "fallido" }[m.status])}
        ${m.error ? `<div class="muted" style="font-size:12px">${esc(m.error)}</div>` : ""}</td>
        <td>${m.status === "failed" ? `<button class="btn sm" data-retry="${m.id}">Reintentar</button>` : ""}</td></tr>`).join("")}</tbody></table></div>`
      : `<div class="empty">Todavía no se ha enviado ningún email.</div>`}</div>`);
  $("#smtp").onsubmit = async (e) => {
    e.preventDefault();
    try { await api("PUT", "/admin/settings", formData(e.target)); toast("Ajustes guardados"); route(); } catch (err) { toast(err.message, true); }
  };
  $("#rdns-test").onclick = async () => {
    try { const r = await api("POST", "/admin/rdns/test"); toast(`PowerDNS responde: ${r.zones} zonas, ${r.reverse_zones.length} inversas${r.reverse_zones.length ? " (" + r.reverse_zones.slice(0, 3).join(", ") + (r.reverse_zones.length > 3 ? "…" : "") + ")" : ""}`); }
    catch (e) { toast(e.message, true); }
  };
  $("#rdns-resync").onclick = async () => {
    try { const r = await api("POST", "/admin/rdns/resync"); toast(`${r.queued} PTR en cola para publicar`); } catch (e) { toast(e.message, true); }
  };
  $("#test").onsubmit = async (e) => {
    e.preventDefault(); const btn = e.target.querySelector("button"); btn.disabled = true;
    try { await api("POST", "/admin/settings/test-email", formData(e.target)); toast("Email de prueba enviado"); } catch (err) { toast(err.message, true); }
    btn.disabled = false;
  };
  document.querySelectorAll("[data-revoke]").forEach((b) => (b.onclick = () => confirmBox("Lo que use esta clave dejará de funcionar inmediatamente.", async () => {
    await api("DELETE", `/me/apikeys/${b.dataset.revoke}`); toast("Clave revocada"); route(); })));
  document.querySelectorAll("[data-retry]").forEach((b) => (b.onclick = async () => { await api("POST", `/admin/emails/${b.dataset.retry}/retry`); toast("Reintentando…"); setTimeout(route, 2500); }));
}

async function viewTasks() {
  const tasks = await api("GET", "/admin/tasks");
  shell("/admin/tasks", `<h1>Tareas</h1><div class="card">${tasks.length ? `<div class="table-wrap"><table><thead><tr><th>#</th><th>Acción</th><th>VM</th><th>Estado</th><th>Fecha</th><th>Mensaje</th></tr></thead><tbody>
    ${tasks.map((t) => `<tr><td>${t.id}</td><td>${esc(t.action)}</td><td>${t.vm_id ? `<a href="#/vm/${t.vm_id}">#${t.vm_id}</a>` : "—"}</td>
      <td>${badge(t.status)}</td><td class="muted">${fmtDate(t.created_at)}</td><td class="muted">${esc(t.message)}</td></tr>`).join("")}
    </tbody></table></div>` : `<div class="empty">Sin tareas.</div>`}</div>`);
  if (tasks.some((t) => ["pending", "running"].includes(t.status))) timers.push(setTimeout(route, 4000));
}

// ---------------- router ----------------
async function route() {
  timers.forEach((t) => { clearTimeout(t); clearInterval(t); }); timers = [];
  const [h, qs] = (location.hash.slice(1) || "/").split("?");
  const query = new URLSearchParams(qs || "");
  if (h === "/login") return viewLogin();
  if (!ME) {
    try { ME = await api("GET", "/me"); } catch { return; }
  }
  const adminOnly = h.startsWith("/admin");
  if (adminOnly && !ME.is_admin) { location.hash = "#/"; return; }
  try {
    let m;
    if (h === "/") await viewMyVMs();
    else if ((m = h.match(/^\/vm\/(\d+)$/))) await viewVM(Number(m[1]));
    else if (h === "/account") viewAccount();
    else if (h === "/admin") await viewAdmin();
    else if (h === "/admin/vms") await viewAdminVMs();
    else if (h === "/admin/nodes") await viewNodes();
    else if (h === "/admin/plans") await viewPlans();
    else if (h === "/admin/templates") await viewTemplates();
    else if (h === "/admin/ips") await viewIPs();
    else if (h === "/admin/users") await viewUsers();
    else if (h === "/admin/tasks") await viewTasks();
    else if (h === "/admin/backups") await viewBackups();
    else if (h === "/admin/traffic") await viewTraffic();
    else if (h === "/admin/storages") await viewStorages();
    else if (h === "/admin/isos") await viewIsos();
    else if (h === "/admin/audit") await viewAudit(query);
    else if (h === "/admin/settings") await viewSettings();
    else location.hash = "#/";
  } catch (e) { if (ME) toast(e.message, true); }
}

window.addEventListener("hashchange", route);
route();
