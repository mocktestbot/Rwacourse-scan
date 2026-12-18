let AUTH_TOKEN = localStorage.getItem("rwa_v5_token") || localStorage.getItem("rwa_v4_token") || "";
let CURRENT_VIEW = "dashboard";
let SERVERS = [];
let COURSES = [];
let COURSES_LOADED_SLUG = "";
let COURSES_LOADED_TS = 0;
let SELECTED_COURSES = new Set();
let LAST_ERRORS = [];
let hlsInstance = null;
let currentStreamUrl = "";

// Zero-Hang Network & Cache Control
let IS_OFFLINE = !navigator.onLine;
let POLL_TIMER = null;
let POLL_IN_FLIGHT = false;
let VIEW_ABORT = null;
const MIRROR_CACHE = {}; // {"rwa_main::1837": {ts, data}}
let COURSE_RENDER_LIMIT = 40;
let MIRROR_RENDER_LIMIT = 36;
let FILTER_DEBOUNCE = null;

// Mirror Navigation State
let MIRROR_DATA = null;
let MIRROR_SUB_IDX = null;
let MIRROR_CHAP_IDX = null;
let MIRROR_TAB = "videos";
let MIRROR_SHOW_ONLY_SAVED = true;

const VIEW_LABELS = {
  dashboard: "🏠 Dashboard",
  servers: "🌐 Multi-Server & Proxies",
  courses: "📚 Courses & Turbo Scan",
  mirror: "🎓 Course Mirror",
  daily: "⏰ Daily Smart Scanner",
  termux: "📱 Termux Workers & Queue",
  channels: "📢 Channels & Auto-TXT",
  vault: "🛠️ Vault, Mini-Site & VIP",
  errors: "🚨 Error Logs & Console",
};

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { el.style.display = "none"; }, 2800);
}
function copyText(txt) { navigator.clipboard.writeText(txt || "").then(() => toast("📋 Copied!")); }

function syncBarStart() {
  const b = document.getElementById("topSyncBar");
  if (!b) return;
  b.classList.remove("done");
  b.classList.add("active");
}
function syncBarDone() {
  const b = document.getElementById("topSyncBar");
  if (!b) return;
  b.classList.remove("active");
  b.classList.add("done");
  setTimeout(() => b.classList.remove("done"), 260);
}

async function withBtnBusy(btn, fn) {
  if (!btn) return fn();
  btn.classList.add("is-busy");
  try { return await fn(); } finally { btn.classList.remove("is-busy"); }
}

window.addEventListener("offline", () => { IS_OFFLINE = true; toast("😴 Offline — auto-refresh paused"); });
window.addEventListener("online", () => { IS_OFFLINE = false; toast("🌐 Back online!"); if (AUTH_TOKEN) loadViewData(CURRENT_VIEW, false); });

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (AUTH_TOKEN) headers["X-Auth-Token"] = AUTH_TOKEN;
  const fetchOpts = { ...opts, headers };
  if (fetchOpts.body && !(fetchOpts.body instanceof FormData) && typeof fetchOpts.body === "object") {
    headers["Content-Type"] = "application/json";
    fetchOpts.body = JSON.stringify(fetchOpts.body);
  }
  const r = await fetch(path, fetchOpts);
  if (r.status === 401) { doLogout(); throw new Error("Unauthorized"); }
  const ct = r.headers.get("content-type") || "";
  if (ct.includes("application/json")) {
    const j = await r.json();
    if (!r.ok) throw new Error(j.detail || "API Error");
    return j;
  }
  return r;
}

window.addEventListener("DOMContentLoaded", async () => {
  const magic = new URLSearchParams(location.search).get("magic");
  if (magic) { AUTH_TOKEN = magic; localStorage.setItem("rwa_v5_token", magic); history.replaceState({ view: "dashboard" }, "", "/"); }
  if (AUTH_TOKEN) {
    try { enterApp((await api("/api/auth/verify")).user); return; } catch {}
  }
  document.getElementById("loginScreen").style.display = "flex";
});

// Native Phone / Browser Back Button Support!
window.addEventListener("popstate", () => {
  if (!AUTH_TOKEN) return;
  if (document.getElementById("playerModal").style.display === "flex") { closePlayer(); return; }
  if (document.getElementById("editModal").style.display === "flex") { closeEditModal(); return; }
  if (CURRENT_VIEW !== "dashboard" || MIRROR_DATA) {
    goBackInstant(true);
  }
});

async function doLogin() {
  const btn = document.getElementById("loginBtn");
  const username = document.getElementById("loginUser").value.trim();
  const password = document.getElementById("loginPass").value.trim();
  document.getElementById("loginErr").textContent = "";
  await withBtnBusy(btn, async () => {
    try {
      const r = await fetch("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username, password }) });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "Login failed");
      AUTH_TOKEN = j.token;
      localStorage.setItem("rwa_v5_token", AUTH_TOKEN);
      enterApp(j.user);
    } catch (e) { document.getElementById("loginErr").textContent = "❌ " + e.message; }
  });
}

function doLogout() {
  localStorage.removeItem("rwa_v5_token"); localStorage.removeItem("rwa_v4_token"); AUTH_TOKEN = "";
  if (POLL_TIMER) clearInterval(POLL_TIMER);
  document.getElementById("appWrap").style.display = "none";
  document.getElementById("loginScreen").style.display = "flex";
}

async function enterApp(user) {
  document.getElementById("loginScreen").style.display = "none";
  document.getElementById("appWrap").style.display = "block";
  document.getElementById("userBadge").textContent = `👤 ${user.username} (${user.role}) • v5.1 Zero-Lag`;
  try { history.replaceState({ v: "dashboard" }, ""); } catch {}
  await loadServersDropdown();
  loadViewData("dashboard", false);
  // Pre-warm courses cache silently in background after 1.5s so Courses & Mirror open in 0ms!
  setTimeout(() => { if (AUTH_TOKEN && !COURSES.length) loadCoursesData(false, true); }, 1500);

  if (POLL_TIMER) clearInterval(POLL_TIMER);
  POLL_TIMER = setInterval(() => {
    if (!AUTH_TOKEN || IS_OFFLINE || document.hidden || POLL_IN_FLIGHT) return;
    if (CURRENT_VIEW === "dashboard" || CURRENT_VIEW === "termux" || CURRENT_VIEW === "errors") {
      backgroundPoll();
    }
  }, 7000);
}

async function backgroundPoll() {
  POLL_IN_FLIGHT = true;
  try {
    if (CURRENT_VIEW === "dashboard") await loadDashboard(true);
    else if (CURRENT_VIEW === "termux") await loadTermuxFolder(true);
    else if (CURRENT_VIEW === "errors") await loadErrorLogs(true);
  } catch {} finally { POLL_IN_FLIGHT = false; }
}

// ================= 0ms INSTANT NAVIGATION & STICKY BACK BAR =================
function updateStickyBackBar() {
  const bar = document.getElementById("stickyBackBar");
  const titleEl = document.getElementById("stickyBackTitle");
  if (CURRENT_VIEW === "dashboard") {
    bar.classList.remove("show");
    return;
  }
  bar.classList.add("show");
  if (CURRENT_VIEW === "mirror" && MIRROR_DATA) {
    const c = MIRROR_DATA.course;
    if (MIRROR_SUB_IDX !== null && MIRROR_CHAP_IDX !== null) {
      const ch = c.tree.subjects[MIRROR_SUB_IDX]?.chapters[MIRROR_CHAP_IDX];
      titleEl.textContent = `📂 ${ch ? ch.title : "Topic"} (Tap Back → Topics)`;
    } else if (MIRROR_SUB_IDX !== null) {
      const s = c.tree.subjects[MIRROR_SUB_IDX];
      titleEl.textContent = `📚 ${s ? s.title : "Subject"} (Tap Back → Subjects)`;
    } else {
      titleEl.textContent = `🎓 ${c.title} (Tap Back → Saved Courses)`;
    }
  } else {
    titleEl.textContent = VIEW_LABELS[CURRENT_VIEW] || CURRENT_VIEW;
  }
}

function goHome() {
  MIRROR_DATA = null; MIRROR_SUB_IDX = null; MIRROR_CHAP_IDX = null;
  openView("dashboard", true);
}

function goBackInstant(fromPopstate = false) {
  // 0ms INSTANT BACK — NEVER WAITS FOR ANY API!
  if (CURRENT_VIEW === "mirror" && MIRROR_DATA) {
    if (MIRROR_CHAP_IDX !== null) {
      MIRROR_CHAP_IDX = null;
      renderMirrorStage();
      updateStickyBackBar();
      return;
    }
    if (MIRROR_SUB_IDX !== null) {
      MIRROR_SUB_IDX = null;
      renderMirrorStage();
      updateStickyBackBar();
      return;
    }
    // Back from Course Detail -> Saved Courses Catalog in 0ms!
    MIRROR_DATA = null;
    document.getElementById("mirrorCourseShell").style.display = "none";
    document.getElementById("mirrorCatalogCard").style.display = "block";
    renderMirrorCatalog();
    updateStickyBackBar();
    window.scrollTo({ top: 0, behavior: "instant" });
    return;
  }
  // Any folder -> Dashboard in 0ms!
  openView("dashboard", true);
}

function openView(name, skipHistory = false) {
  // Abort any previous folder's slow in-flight API call so UI NEVER blocks!
  if (VIEW_ABORT) { try { VIEW_ABORT.abort(); } catch {} VIEW_ABORT = null; }
  CURRENT_VIEW = name;
  document.querySelectorAll(".view-pane").forEach(v => v.classList.remove("active"));
  document.getElementById("view-" + name).classList.add("active");
  if (!skipHistory) { try { history.pushState({ v: name }, ""); } catch {} }
  updateStickyBackBar();
  window.scrollTo({ top: 0, behavior: "instant" });
  loadViewData(name, false);
}

function forceRefreshNow() {
  toast("🔄 Refreshing...");
  loadViewData(CURRENT_VIEW, true);
}

function getActiveServerSlug() { return document.getElementById("globalServerSelect").value || "rwa_main"; }

async function loadServersDropdown() {
  try {
    SERVERS = (await api("/api/servers")).servers || [];
    const sel = document.getElementById("globalServerSelect");
    const prev = sel.value;
    sel.innerHTML = SERVERS.map(s => `<option value="${s.slug}">🌐 ${s.name} (${s.slug})</option>`).join("");
    if (prev && SERVERS.some(s => s.slug === prev)) sel.value = prev;
  } catch {}
}

function onServerChanged() {
  SELECTED_COURSES.clear();
  COURSES = [];
  COURSES_LOADED_SLUG = "";
  COURSES_LOADED_TS = 0;
  MIRROR_DATA = null;
  loadViewData(CURRENT_VIEW, true);
}

async function loadViewData(name, force = false) {
  if (IS_OFFLINE || !navigator.onLine) return;
  VIEW_ABORT = new AbortController();
  const signal = VIEW_ABORT.signal;
  syncBarStart();
  try {
    if (name === "dashboard") await loadDashboard(false, force, signal);
    else if (name === "servers") await loadServersFolder(signal);
    else if (name === "courses") await loadCoursesFolder(force, signal);
    else if (name === "mirror") await loadMirrorFolder(force, signal);
    else if (name === "daily") await loadDailyFolder(signal);
    else if (name === "termux") await loadTermuxFolder(false, signal);
    else if (name === "channels") await loadChannelsFolder(signal);
    else if (name === "vault") await loadVaultFolder(signal);
    else if (name === "errors") await loadErrorLogs(false, signal);
  } catch (e) {
    if (e.name !== "AbortError") toast("⚠️ " + e.message);
  } finally { syncBarDone(); }
}

// ================= SHARED COURSES LOADER (STALE-WHILE-REVALIDATE = 0ms OPEN!) =================
async function loadCoursesData(force = false, silent = false, signal = null) {
  const slug = getActiveServerSlug();
  const cacheKey = `rwa_v51_courses_${slug}`;
  const now = Date.now();

  // 1. Instant hydrate from sessionStorage if memory is empty
  if (!COURSES.length || COURSES_LOADED_SLUG !== slug) {
    try {
      const saved = JSON.parse(sessionStorage.getItem(cacheKey) || "null");
      if (saved && Array.isArray(saved.courses)) {
        COURSES = saved.courses;
        COURSES_LOADED_SLUG = slug;
        COURSES_LOADED_TS = saved.ts || 0;
      }
    } catch {}
  }

  // 2. If fresh (<25s) and not forced, skip network completely!
  if (!force && COURSES.length && COURSES_LOADED_SLUG === slug && (now - COURSES_LOADED_TS) < 25000) {
    return COURSES;
  }

  // 3. Fetch fresh list from single-query fast endpoint (~80ms)
  const opts = signal ? { signal } : {};
  const res = await api(`/api/courses?server_slug=${encodeURIComponent(slug)}`, opts);
  COURSES = res.courses || [];
  COURSES_LOADED_SLUG = slug;
  COURSES_LOADED_TS = Date.now();
  try { sessionStorage.setItem(cacheKey, JSON.stringify({ ts: COURSES_LOADED_TS, courses: COURSES })); } catch {}
  return COURSES;
}

async function importLegacyDbNow(btn) {
  toast("📥 Unifying Old & New MongoDB...");
  await withBtnBusy(btn, async () => {
    try {
      const r = (await api("/api/vault/import-legacy", { method: "POST", body: { server_slug: getActiveServerSlug() } })).result;
      toast(`✅ Unified! P1: ${r.imported_part1} | P2: ${r.imported_part2}`);
      COURSES_LOADED_TS = 0;
      loadViewData(CURRENT_VIEW, true);
    } catch (e) { toast("❌ " + e.message); }
  });
}

// ================= DASHBOARD =================
async function loadDashboard(isPoll = false, force = false, signal = null) {
  const slug = getActiveServerSlug();
  const opts = signal ? { signal } : {};
  const reqs = [api(`/api/dashboard?server_slug=${encodeURIComponent(slug)}&force=${force}`, opts)];
  // Only fetch uptime strip on initial load or manual refresh (not every 7s poll)
  if (!isPoll || force) reqs.push(api("/api/uptime", opts).catch(() => ({ items: [] })));
  const [d, up] = await Promise.all(reqs);
  const s = d.stats, stor = s.storage, sc = d.scan_state;

  document.getElementById("dashKpiGrid").innerHTML = `
    <div class="kpi-3d"><div class="kpi-lbl">Ping & Render</div><div class="kpi-val" style="color:var(--green)">${d.ping_ms} ms</div><div class="kpi-sub">CPU ${d.render.cpu_pct}% • RAM ${d.render.ram_pct}%</div></div>
    <div class="kpi-3d"><div class="kpi-lbl">Courses (${slug})</div><div class="kpi-val">${s.scanned_courses} / ${s.total_courses}</div><div class="kpi-sub">🔴 ${s.live_courses} Live • 📼 ${s.recorded_courses} Rec • 🔒 ${s.locked_courses}</div></div>
    <div class="kpi-3d"><div class="kpi-lbl">Media & Timing</div><div class="kpi-val">${s.part1_videos}V / ${s.part1_pdfs}P</div><div class="kpi-sub">⏱️ ${s.total_timing || '0h 0m'} • P2: ${s.part2_videos}V</div></div>
    <div class="kpi-3d"><div class="kpi-lbl">Termux & Bin</div><div class="kpi-val" style="color:${s.workers_online?'var(--green)':'var(--amber)'}">${s.workers_online} / ${s.workers_total}</div><div class="kpi-sub">⚠️ Failed: ${s.failed_uploads} • ♻️ Bin: ${s.recycle_count}</div></div>
  `;

  document.getElementById("dashHealthBadge").className = `badge ${s.errors_count < 25 ? 'b-green' : 'b-amber'}`;
  document.getElementById("dashHealthBadge").textContent = s.errors_count < 25 ? "🟢 HEALTHY" : `🟡 ${s.errors_count} LOGS`;
  document.getElementById("dashSpeedMode").value = s.speed_mode || "turbo";

  document.getElementById("speedometerBox").innerHTML = `
    <div style="background:#f0f9ff;padding:8px;border-radius:12px;border:1.5px solid #bae6fd"><div class="kpi-lbl">Scan Speed</div><div style="font-weight:900;font-size:14.5px;color:var(--blue-deep)">${sc.scan_speed_cpm || 0} cls/m</div></div>
    <div style="background:#ecfdf5;padding:8px;border-radius:12px;border:1.5px solid #a7f3d0"><div class="kpi-lbl">Download</div><div style="font-weight:900;font-size:14.5px;color:var(--green)">${s.dl_speed || '0 MB/s'}</div></div>
    <div style="background:#f5f3ff;padding:8px;border-radius:12px;border:1.5px solid #ddd6fe"><div class="kpi-lbl">Upload</div><div style="font-weight:900;font-size:14.5px;color:var(--purple)">${s.up_speed || '0 MB/s'}</div></div>
  `;

  document.getElementById("mongoTubeBox").innerHTML = `
    <div style="display:flex;justify-content:space-between;font-size:12px;font-weight:800">
      <span>🗄️ MongoDB Space-Saver: ${stor.primary_mb} / 512 MB</span>
      <span class="badge ${stor.warning_80pct?'b-red':'b-green'}">${stor.primary_pct}%</span>
    </div>
    <div class="tube-bar"><div class="tube-fill" style="width:${Math.min(100,stor.primary_pct)}%"></div></div>
  `;

  if (up) {
    const uItems = (up.items || []).slice(0, 4);
    document.getElementById("uptimeStripBox").innerHTML = uItems.length
      ? uItems.map(it => `<div style="font-size:11px;margin-top:4px;display:flex;justify-content:space-between;align-items:center"><span><b>${it.target.replace('https://','').slice(0,26)}</b> (${it.avg_ms}ms)</span><span>${it.strip.map(ok=>`<span class="uptime-dot ${ok?'u-ok':'u-bad'}"></span>`).join('')} <b>${it.uptime_pct}%</b></span></div>`).join("")
      : `<small style="color:var(--muted)">24h Uptime Strip: Test servers/proxies to populate.</small>`;
  }

  const doneC = sc.done_classes || 0, totC = Math.max(sc.total_classes || 0, doneC, 1);
  const pct = Math.min(100, Math.round((doneC / totC) * 100));
  const pills = (sc.subjects_live || []).map(sb => `<span class="sub-pill ${sb.status}">${sb.status==='saved'?'✅':sb.status==='scanning'?'⚡':'⏳'} ${sb.title.slice(0,20)} ${sb.status==='saved'?`(${sb.classes})`:''}</span>`).join("");

  document.getElementById("liveScanPanel").innerHTML = sc.running
    ? `<span class="badge ${sc.paused?'b-amber':'b-green'}">${sc.paused?'⏸️ PAUSED':`🚀 ${sc.mode.toUpperCase()} (${(sc.speed_mode||'turbo').toUpperCase()})`}</span>
       <div style="font-weight:800;font-size:13px;margin-top:5px">${sc.current_course} (${sc.done_courses}/${sc.total_courses})</div>
       <div class="tube-bar"><div class="tube-fill" style="width:${pct}%"></div></div>
       <div style="font-size:11.5px;color:var(--muted);font-weight:700;margin-top:4px">${doneC}/${totC} classes (${pct}%) • ⏱️ ETA: ${sc.eta_str || '--:--'} • ${sc.detail}</div>
       <div class="sub-pill-row">${pills}</div>`
    : `<span class="badge b-green">IDLE & READY</span>
       <div style="font-size:12px;color:var(--muted);font-weight:600;margin-top:6px">10x Parallel Turbo Scanner ready (1-2 min/course) • Zero-Lag Panel active.</div>`;

  document.getElementById("pill-servers").textContent = `${s.servers_count} Server(s)`;
  document.getElementById("pill-courses").textContent = `${s.scanned_courses}/${s.total_courses} Saved`;
  document.getElementById("pill-mirror").textContent = `${s.scanned_courses} Saved • ♻️ ${s.recycle_count}`;
  document.getElementById("pill-termux").textContent = `${s.workers_online}/${s.workers_total} Online`;
  document.getElementById("pill-errors").textContent = `${s.errors_count} Errors`;
}

async function sendScanControl(action) {
  toast(`⚡ ${action}...`);
  await api("/api/courses/scan-control", { method: "POST", body: { action } });
  loadDashboard(false, true);
}
async function changeSpeedMode(mode) {
  toast(`⚡ Speed Mode: ${mode.toUpperCase()}`);
  await api("/api/courses/scan-control", { method: "POST", body: { action: "set_speed_mode", speed_mode: mode } });
}

async function runGlobalSearch() {
  const q = document.getElementById("globalSearchInput").value.trim();
  if (q.length < 2) return toast("Type at least 2 characters");
  document.getElementById("globalSearchResults").innerHTML = `<div class="skel-line"></div>`;
  const res = (await api(`/api/search?q=${encodeURIComponent(q)}&server_slug=ALL`)).results || [];
  document.getElementById("globalSearchResults").innerHTML = res.length
    ? res.slice(0, 12).map(h => `
      <div class="app-row">
        <div style="flex:1"><b>${h.title}</b><br><small style="color:var(--muted)">🎓 ${h.course_title} › ${h.subject} › ${h.topic}</small></div>
        <div class="btn-row" style="margin:0">
          ${h.video_url?`<button class="btn-3d btn-sm" onclick="playHlsStream('${h.video_url.replace(/'/g,"\\'")}','${h.title.replace(/'/g,"\\'")}',0)">▶ Play</button>`:''}
          <button class="btn-3d btn-sm btn-white" onclick="openCourseInMirror('${h.server_slug}','${h.course_id}')">Open</button>
        </div>
      </div>`).join("")
    : `<small style="color:var(--muted)">Koi matching class/PDF nahi mila.</small>`;
}

// ================= FOLDER 1: SERVERS =================
async function loadServersFolder(signal = null) {
  await loadServersDropdown();
  document.getElementById("serversTableBody").innerHTML = SERVERS.map(s => `
    <tr>
      <td><b>${s.name}</b><br><small style="color:var(--muted)">${s.slug} • ${(s.backup_tokens||[]).length} backup tokens</small></td>
      <td><small>${s.base_url}</small></td>
      <td><span class="badge ${s.enabled?'b-green':'b-red'}">${s.enabled?'ACTIVE':'OFF'}</span></td>
      <td class="btn-row" style="margin:0">
        <button class="btn-3d btn-sm btn-white" onclick='editServer(${JSON.stringify(s).replace(/'/g,"&#39;")})'>✏️ Edit</button>
        <button class="btn-3d btn-sm btn-amber" onclick="testServerBySlug('${s.slug}')">🧪 Test</button>
        <button class="btn-3d btn-sm btn-green" onclick="syncServerBySlug('${s.slug}')">🔄 Sync</button>
        <button class="btn-3d btn-sm btn-red" onclick="deleteServerBySlug('${s.slug}')">🗑️</button>
      </td>
    </tr>`).join("");
  const st = (await api("/api/settings", signal ? { signal } : {})).settings;
  document.getElementById("cfWorkerUrlsBox").value = (st.cf_worker_urls || []).join(", ");
  document.getElementById("useCfToggle").checked = !!st.use_cf_worker;
  if (!document.getElementById("srvSlug").value && SERVERS.length) editServer(SERVERS[0]);
}

function resetServerForm() {
  ["srvName","srvSlug","srvBaseUrl","srvProxyOverride"].forEach(id => document.getElementById(id).value = "");
  document.getElementById("srvEndpoints").value = JSON.stringify({ batches: "{base_url}/batches.php", subjects: "{base_url}/owned_content_api.php?type=subjects&course_id={course_id}&limit=50", chapters: "{base_url}/owned_content_api.php?type=chapters&course_id={course_id}&subject_id={subject_id}&limit=50", lessons: "{base_url}/owned_content_api.php?type=lessons&course_id={course_id}&subject_id={subject_id}&chapter_id={chapter_id}&limit=50", play: "{base_url}/play.php?course_id={course_id}&lesson_id={lesson_id}" }, null, 2);
  document.getElementById("srvHeaders").value = JSON.stringify({ Origin: "", Referer: "", Accept: "*/*" }, null, 2);
  document.getElementById("srvCookies").value = "{}";
  document.getElementById("srvBackupTokens").value = "[]";
  document.getElementById("srvPaths").value = JSON.stringify({ batches_list: "batches", batch_id: "id", batch_title: "title", batch_thumb: "thumbnail", items_list: "data.items", next_cursor: "data.nextCursor", item_id: "id", item_title: "title", item_thumb: "thumbnailUrl", video_url: "video.url", pdfs_list: "pdfs", pdf_title: "title", pdf_url: "url", play_thumb: "thumbnailUrl" }, null, 2);
  document.getElementById("srvExtra").value = JSON.stringify({ frontend_url: "", notes: "" }, null, 2);
}

function editServer(s) {
  document.getElementById("srvName").value = s.name || ""; document.getElementById("srvSlug").value = s.slug || ""; document.getElementById("srvBaseUrl").value = s.base_url || "";
  document.getElementById("srvQuality").value = s.default_quality || "best"; document.getElementById("srvProxyOverride").value = s.proxy_override || "";
  document.getElementById("srvEndpoints").value = JSON.stringify(s.endpoints || {}, null, 2); document.getElementById("srvHeaders").value = JSON.stringify(s.headers || {}, null, 2);
  document.getElementById("srvCookies").value = JSON.stringify(s.cookies || {}, null, 2); document.getElementById("srvBackupTokens").value = JSON.stringify(s.backup_tokens || [], null, 2);
  document.getElementById("srvPaths").value = JSON.stringify(s.response_paths || {}, null, 2); document.getElementById("srvExtra").value = JSON.stringify(s.additional_links || {}, null, 2);
}

async function saveServerForm(btn) {
  await withBtnBusy(btn, async () => {
    try {
      await api("/api/servers", { method: "POST", body: {
        name: document.getElementById("srvName").value.trim(), slug: document.getElementById("srvSlug").value.trim(), base_url: document.getElementById("srvBaseUrl").value.trim(),
        default_quality: document.getElementById("srvQuality").value, proxy_override: document.getElementById("srvProxyOverride").value.trim(),
        endpoints: JSON.parse(document.getElementById("srvEndpoints").value || "{}"), headers: JSON.parse(document.getElementById("srvHeaders").value || "{}"),
        cookies: JSON.parse(document.getElementById("srvCookies").value || "{}"), backup_tokens: JSON.parse(document.getElementById("srvBackupTokens").value || "[]"),
        response_paths: JSON.parse(document.getElementById("srvPaths").value || "{}"), additional_links: JSON.parse(document.getElementById("srvExtra").value || "{}"),
      }});
      toast("✅ Server saved!"); await loadServersFolder();
    } catch (e) { toast("❌ " + e.message); }
  });
}

async function uploadServerJson(input) {
  if (!input.files || !input.files[0]) return;
  const fd = new FormData(); fd.append("file", input.files[0]);
  try { const r = await api("/api/servers/upload-json", { method: "POST", body: fd }); toast(`✅ Uploaded ${r.count} server(s)!`); await loadServersFolder(); }
  catch (e) { toast("❌ " + e.message); }
  input.value = "";
}
async function testServerBySlug(slug) { const box = document.getElementById("serverTestOutput"); box.style.display = "block"; box.textContent = `Testing ${slug}...`; box.textContent = JSON.stringify((await api(`/api/servers/${slug}/test`, { method: "POST" })).result, null, 2); }
async function testCurrentServerForm() { const slug = document.getElementById("srvSlug").value.trim(); if (slug) await testServerBySlug(slug); }
async function syncServerBySlug(slug) { toast(`🔄 Syncing ${slug}...`); const r = await api(`/api/servers/${slug}/sync`, { method: "POST" }); toast(`✅ ${slug}: ${r.result.total} batches (+${r.result.new} new)`); COURSES_LOADED_TS = 0; }
async function deleteServerBySlug(slug) { if (!confirm(`Delete '${slug}'?`)) return; await api(`/api/servers/${slug}`, { method: "DELETE" }); await loadServersFolder(); }
async function saveProxySettings(btn) {
  await withBtnBusy(btn, async () => {
    const urls = document.getElementById("cfWorkerUrlsBox").value.split(",").map(x => x.trim()).filter(Boolean).map(u => /^https?:\/\//i.test(u) ? u : "https://" + u);
    document.getElementById("cfWorkerUrlsBox").value = urls.join(", ");
    await api("/api/settings", { method: "POST", body: { cf_worker_urls: urls, use_cf_worker: document.getElementById("useCfToggle").checked } });
    toast("✅ Proxy pool saved!");
  });
}
async function testProxies(btn) {
  await withBtnBusy(btn, async () => {
    toast("🧪 Testing proxies...");
    const res = await api("/api/proxies/test", { method: "POST" });
    document.getElementById("proxyHealthResults").innerHTML = (res.proxies || []).map(p => `<div style="font-size:12px;margin-top:6px"><span class="badge ${p.ok?'b-green':'b-red'}">${p.ok?p.latency_ms+'ms OK':'DOWN'}</span> ${p.url}</div>`).join("") || "<small>No proxies</small>";
  });
}

// ================= FOLDER 2: COURSES (INSTANT CACHE + CHUNKED RENDER) =================
async function loadCoursesFolder(force = false, signal = null) {
  COURSE_RENDER_LIMIT = 40;
  // Render cached courses at 0ms if available!
  if (COURSES.length && COURSES_LOADED_SLUG === getActiveServerSlug()) {
    renderCoursesTable();
  } else {
    document.getElementById("coursesTableBody").innerHTML = `<tr><td colspan="7"><div class="skel-line"></div><div class="skel-line"></div></td></tr>`;
  }
  await loadCoursesData(force, false, signal);
  renderCoursesTable();
}

function debouncedCoursesFilter() {
  clearTimeout(FILTER_DEBOUNCE);
  FILTER_DEBOUNCE = setTimeout(() => { COURSE_RENDER_LIMIT = 40; renderCoursesTable(); }, 140);
}

async function syncActiveServer(btn) { await withBtnBusy(btn, async () => { await syncServerBySlug(getActiveServerSlug()); await loadCoursesFolder(true); }); }
async function retestLockedNow(btn) {
  await withBtnBusy(btn, async () => {
    toast("🔓 Re-testing locked courses...");
    const r = (await api("/api/courses/retest-locked", { method: "POST", body: { server_slug: getActiveServerSlug() } })).result;
    toast(`✅ Tested ${r.tested} locked -> ${r.unlocked_count} unlocked!`);
    await loadCoursesFolder(true);
  });
}
async function deduplicateNow(btn) {
  await withBtnBusy(btn, async () => {
    toast("🧹 Deduplicating & recounting...");
    const r = (await api("/api/courses/deduplicate", { method: "POST", body: { server_slug: getActiveServerSlug() } })).result;
    toast(`✅ Recounted ${r.recounted_courses} courses!`);
    await loadCoursesFolder(true);
  });
}

function getFilteredCourses() {
  const mode = document.getElementById("courseFilterMode").value;
  const q = document.getElementById("courseSearchInput").value.trim().toLowerCase();
  return COURSES.filter(c => {
    const sm = c.scan_mode || (c.daily_scan ? "daily" : "off");
    if (mode === "scanned" && !c.is_scanned) return false;
    if (mode === "pending" && c.is_scanned) return false;
    if (mode === "live" && c.batch_status !== "live") return false;
    if (mode === "recorded" && c.batch_status !== "recorded") return false;
    if (mode === "daily" && sm !== "daily") return false;
    if (mode === "one_time" && sm !== "one_time") return false;
    if (mode === "locked" && !c.locked_source) return false;
    if (mode === "free" && (c.access_tier || "free") !== "free") return false;
    if (mode === "vip" && c.access_tier !== "vip") return false;
    if (mode === "pinned" && !c.pinned) return false;
    if (q && !c.title.toLowerCase().includes(q) && !String(c.course_id).includes(q) && !(c.category||"").toLowerCase().includes(q)) return false;
    return true;
  });
}

function renderCoursesTable() {
  const list = getFilteredCourses();
  const slice = list.slice(0, COURSE_RENDER_LIMIT);
  document.getElementById("selectedCountBadge").textContent = `${SELECTED_COURSES.size} Selected (${list.length} Shown)`;
  document.getElementById("coursesTableBody").innerHTML = slice.map(c => {
    const st = c.stats || {}, sm = c.scan_mode || (c.daily_scan ? "daily" : "off");
    const pct = st.classes ? Math.min(100, Math.round((c.uploaded_classes / st.classes) * 100)) : 0;
    const isOld = (c.source_tag || "").startsWith("Old");
    return `<tr>
      <td><input type="checkbox" style="width:auto;margin:0" ${SELECTED_COURSES.has(c.course_id)?'checked':''} onchange="toggleCourseSel('${c.course_id}',this.checked)"></td>
      <td><code>${c.course_id}</code></td>
      <td>
        <b>${c.pinned?'📌 ':''}${c.title}</b><br>
        <span class="badge ${isOld?'b-purple':'b-blue'}">${c.source_tag || 'New DB'}</span>
        <span class="badge b-gray">${c.category || 'General'}</span>
        <span class="badge ${c.access_tier==='vip'?'b-amber':'b-green'}">${(c.access_tier||'free').toUpperCase()}</span>
      </td>
      <td>
        <span class="badge ${c.locked_source?'b-red':c.is_scanned?'b-green':'b-gray'}">${c.locked_source?'🔒 Locked':c.is_scanned?'✅ Scanned':'⬜ Pending'}</span>
        <span class="badge ${c.batch_status==='recorded'?'b-amber':'b-red'}">${(c.batch_status||'live').toUpperCase()}</span><br>
        <span class="badge ${sm==='daily'?'b-green':sm==='one_time'?'b-amber':'b-gray'}" style="margin-top:3px">${sm.toUpperCase()} • P${c.priority||3}</span>
      </td>
      <td><b>${st.subjects||0}S • ${st.chapters||0}T • ${st.videos||0}V • ${st.pdfs||0}P</b><br><small style="color:var(--blue-deep)">⏱️ ${st.total_timing || '0h 0m'}</small></td>
      <td>${c.uploaded_classes||0}/${st.classes||0} (${pct}%)</td>
      <td class="btn-row" style="margin:0">
        <button class="btn-3d btn-sm btn-white" onclick="openCourseInMirror('${c.server_slug}','${c.course_id}')">🎓 Mirror</button>
        ${c.is_scanned ? `<button class="btn-3d btn-sm btn-green" onclick="singleDeltaUpdate('${c.server_slug}','${c.course_id}')">🆕</button>` : ''}
      </td>
    </tr>`;
  }).join("") || `<tr><td colspan="7" style="text-align:center;color:var(--muted)">Koi course nahi mila.</td></tr>`;

  document.getElementById("coursesLoadMoreBox").innerHTML = list.length > COURSE_RENDER_LIMIT
    ? `<button class="btn-3d btn-sm btn-white" onclick="COURSE_RENDER_LIMIT+=50;renderCoursesTable()">⬇️ Load More (${list.length - COURSE_RENDER_LIMIT} remaining)</button>`
    : "";
}

function toggleCourseSel(cid, ch) { ch ? SELECTED_COURSES.add(cid) : SELECTED_COURSES.delete(cid); document.getElementById("selectedCountBadge").textContent = `${SELECTED_COURSES.size} Selected`; }
function toggleSelectAllVisible(cb) { getFilteredCourses().slice(0, COURSE_RENDER_LIMIT).forEach(c => cb.checked ? SELECTED_COURSES.add(c.course_id) : SELECTED_COURSES.delete(c.course_id)); renderCoursesTable(); }
function selectFirstN(n) { getFilteredCourses().slice(0, n).forEach(c => SELECTED_COURSES.add(c.course_id)); renderCoursesTable(); }
function clearCourseSelection() { SELECTED_COURSES.clear(); renderCoursesTable(); }

async function bulkAction(action) {
  if (!SELECTED_COURSES.size) return toast("❌ Kam se kam 1 course tick karo!");
  toast("⚡ Applying...");
  const r = await api("/api/courses/bulk-action", { method: "POST", body: { action, server_slug: getActiveServerSlug(), course_ids: Array.from(SELECTED_COURSES), quality: document.getElementById("bulkQuality").value } });
  toast("✅ " + r.message);
  COURSES_LOADED_TS = 0;
  await loadCoursesFolder(true);
}
async function singleDeltaUpdate(slug, cid) {
  toast("🆕 Starting Delta Update...");
  const r = await api("/api/courses/bulk-action", { method: "POST", body: { action: "delta_update", server_slug: slug, course_ids: [cid] } });
  toast("✅ " + r.message);
}
async function downloadBulkTxtZip(linkMode) {
  if (!SELECTED_COURSES.size) return toast("❌ Courses tick karo!");
  toast("📦 Preparing ZIP...");
  const r = await api("/api/courses/bulk-txt-zip", { method: "POST", body: { server_slug: getActiveServerSlug(), course_ids: Array.from(SELECTED_COURSES), format: "tree", link_mode: linkMode } });
  const a = document.createElement("a"); a.href = URL.createObjectURL(await r.blob()); a.download = `bulk_txt_${linkMode}.zip`; a.click();
}

// ================= FOLDER 3: COACHING-APP COURSE MIRROR (0ms BACK + INSTANT CACHE) =================
async function loadMirrorFolder(force = false, signal = null) {
  MIRROR_DATA = null; MIRROR_SUB_IDX = null; MIRROR_CHAP_IDX = null;
  MIRROR_RENDER_LIMIT = 36;
  document.getElementById("mirrorCourseShell").style.display = "none";
  document.getElementById("mirrorCatalogCard").style.display = "block";
  updateResumeBanner();
  updateStickyBackBar();

  // 0ms Instant render from cached COURSES!
  if (COURSES.length && COURSES_LOADED_SLUG === getActiveServerSlug()) {
    renderMirrorCatalog();
  } else {
    document.getElementById("mirrorGrid").innerHTML = `<div class="skel-line"></div><div class="skel-line"></div><div class="skel-line"></div>`;
  }
  await loadCoursesData(force, false, signal);
  if (!MIRROR_DATA) renderMirrorCatalog();
}

function switchMirrorFilter(onlySaved) {
  MIRROR_SHOW_ONLY_SAVED = onlySaved;
  MIRROR_RENDER_LIMIT = 36;
  renderMirrorCatalog(); // 0ms instant reaction!
}

function debouncedMirrorFilter() {
  clearTimeout(FILTER_DEBOUNCE);
  FILTER_DEBOUNCE = setTimeout(() => { MIRROR_RENDER_LIMIT = 36; renderMirrorCatalog(); }, 140);
}

function updateResumeBanner() {
  const saved = JSON.parse(localStorage.getItem("rwa_v5_resume") || "null");
  const b = document.getElementById("resumeBanner");
  if (saved && saved.url) { b.style.display = "flex"; document.getElementById("resumeTitle").textContent = `${saved.title} (${Math.floor((saved.time||0)/60)}m ${Math.floor((saved.time||0)%60)}s)`; }
  else b.style.display = "none";
}
function resumeLastWatched() { const s = JSON.parse(localStorage.getItem("rwa_v5_resume") || "null"); if (s && s.url) playHlsStream(s.url, s.title, s.time || 0); }

function renderMirrorCatalog() {
  document.getElementById("btnMirrorSaved").className = `btn-3d btn-sm ${MIRROR_SHOW_ONLY_SAVED ? '' : 'btn-white'}`;
  document.getElementById("btnMirrorAll").className = `btn-3d btn-sm ${!MIRROR_SHOW_ONLY_SAVED ? '' : 'btn-white'}`;
  const sf = document.getElementById("mirrorStatusFilter").value;
  const q = (document.getElementById("mirrorSearch").value || "").toLowerCase();
  const list = COURSES.filter(c => {
    if (MIRROR_SHOW_ONLY_SAVED && !c.is_scanned) return false;
    if (sf === "live" && c.batch_status !== "live") return false;
    if (sf === "recorded" && c.batch_status !== "recorded") return false;
    if (sf === "vip" && c.access_tier !== "vip") return false;
    if (sf === "free" && (c.access_tier || "free") !== "free") return false;
    if (q && !c.title.toLowerCase().includes(q) && !String(c.course_id).includes(q)) return false;
    return true;
  });

  if (!list.length) {
    document.getElementById("mirrorGrid").innerHTML = `<div class="card-3d" style="grid-column:1/-1;text-align:center"><b>Koi course match nahi hua.</b></div>`;
    document.getElementById("mirrorLoadMoreBox").innerHTML = "";
    return;
  }
  const slice = list.slice(0, MIRROR_RENDER_LIMIT);
  document.getElementById("mirrorGrid").innerHTML = slice.map(c => {
    const st = c.stats || {}, pct = st.classes ? Math.min(100, Math.round((c.uploaded_classes / st.classes) * 100)) : 0;
    return `<div class="app-batch-card">
      ${c.thumbnail ? `<img src="${c.thumbnail}" loading="lazy" decoding="async">` : `<div style="height:132px;display:flex;align-items:center;justify-content:center;background:#e0f2fe;font-weight:800;color:var(--blue-deep)">🎓 ${c.course_id}</div>`}
      <div class="app-batch-body">
        <div>
          <div style="font-size:13.5px;font-weight:900;line-height:1.3">${c.pinned?'📌 ':''}${c.title}</div>
          <div style="margin-top:6px">
            <span class="badge ${c.batch_status==='recorded'?'b-amber':'b-red'}">${(c.batch_status||'live').toUpperCase()}</span>
            <span class="badge ${c.access_tier==='vip'?'b-purple':'b-green'}">${(c.access_tier||'free').toUpperCase()}</span>
            <span class="badge b-blue">${c.category||'General'}</span>
          </div>
          <div style="font-size:11.5px;color:var(--muted);font-weight:700;margin-top:6px">📚 ${st.subjects||0}S • 📂 ${st.chapters||0}T • 🎬 ${st.videos||0}V • 📑 ${st.pdfs||0}P • ⏱️ ${st.total_timing||'0h 0m'}</div>
          <div class="tube-bar"><div class="tube-fill" style="width:${pct}%"></div></div>
        </div>
        <button class="btn-3d btn-sm" style="width:100%;justify-content:center" onclick="openCourseInMirror('${c.server_slug}','${c.course_id}')">Open, Edit & Manage →</button>
      </div>
    </div>`;
  }).join("");

  document.getElementById("mirrorLoadMoreBox").innerHTML = list.length > MIRROR_RENDER_LIMIT
    ? `<button class="btn-3d btn-sm btn-white" onclick="MIRROR_RENDER_LIMIT+=36;renderMirrorCatalog()">⬇️ Show More (${list.length - MIRROR_RENDER_LIMIT} more)</button>`
    : "";
}

async function openCourseInMirror(slug, cid) {
  // 0ms Instant UI Transition!
  if (CURRENT_VIEW !== "mirror") {
    CURRENT_VIEW = "mirror";
    document.querySelectorAll(".view-pane").forEach(v => v.classList.remove("active"));
    document.getElementById("view-mirror").classList.add("active");
    try { history.pushState({ v: "mirror", c: cid }, ""); } catch {}
  } else {
    try { history.pushState({ v: "mirror", c: cid }, ""); } catch {}
  }

  document.getElementById("mirrorCatalogCard").style.display = "none";
  document.getElementById("mirrorCourseShell").style.display = "block";
  window.scrollTo({ top: 0, behavior: "instant" });

  const mKey = `${slug}::${cid}`;
  const cached = MIRROR_CACHE[mKey];

  if (cached) {
    MIRROR_DATA = cached.data;
    MIRROR_SUB_IDX = null; MIRROR_CHAP_IDX = null; MIRROR_TAB = "videos";
    renderMirrorCourseHeader();
    renderMirrorStage();
    updateStickyBackBar();
    if ((Date.now() - cached.ts) < 25000) return; // Fresh! 0ms!
  } else {
    document.getElementById("mirrorHeaderBox").innerHTML = `<div class="btn-row"><button class="btn-3d btn-sm btn-white" onclick="goBackInstant()">⬅️ Saved Courses</button><span class="badge b-blue">Loading course...</span></div>`;
    document.getElementById("mirrorBreadcrumb").innerHTML = `<span>Fetching subjects & topics...</span>`;
    document.getElementById("mirrorStageBox").innerHTML = `<div class="skel-line"></div><div class="skel-line"></div><div class="skel-line"></div>`;
    updateStickyBackBar();
  }

  syncBarStart();
  try {
    const fresh = await api(`/api/mirror/${slug}/${cid}`);
    MIRROR_CACHE[mKey] = { ts: Date.now(), data: fresh };
    // Only paint if user didn't already hit Back!
    if (CURRENT_VIEW === "mirror" && document.getElementById("mirrorCourseShell").style.display !== "none") {
      MIRROR_DATA = fresh;
      if (!cached) { MIRROR_SUB_IDX = null; MIRROR_CHAP_IDX = null; MIRROR_TAB = "videos"; }
      renderMirrorCourseHeader();
      renderMirrorStage();
      updateStickyBackBar();
    }
  } catch (e) {
    if (!cached) toast("❌ " + e.message);
  } finally { syncBarDone(); }
}

async function reloadActiveMirror() {
  if (!MIRROR_DATA) return;
  const c = MIRROR_DATA.course;
  syncBarStart();
  try {
    const fresh = await api(`/api/mirror/${c.server_slug}/${c.course_id}`);
    MIRROR_DATA = fresh;
    MIRROR_CACHE[`${c.server_slug}::${c.course_id}`] = { ts: Date.now(), data: fresh };
    // Update local COURSES summary item so Back shows updated status/stats instantly!
    const idx = COURSES.findIndex(x => x.server_slug === c.server_slug && String(x.course_id) === String(c.course_id));
    if (idx !== -1) {
      COURSES[idx] = { ...COURSES[idx], title: fresh.course.title, batch_status: fresh.course.batch_status, access_tier: fresh.course.access_tier, category: fresh.course.category, pinned: fresh.course.pinned, stats: fresh.course.stats };
    }
    renderMirrorCourseHeader();
    renderMirrorStage();
    updateStickyBackBar();
  } finally { syncBarDone(); }
}

function renderMirrorCourseHeader() {
  const c = MIRROR_DATA.course, st = c.stats || {}, upCnt = Object.keys(MIRROR_DATA.uploaded_map || {}).length;
  const slug = c.server_slug, cid = c.course_id;
  const isRec = c.batch_status === "recorded";
  document.getElementById("mirrorHeaderBox").innerHTML = `
    <div class="btn-row">
      <button class="btn-3d btn-sm btn-white" onclick="goBackInstant()">⬅️ Saved Courses</button>
      <button class="btn-3d btn-sm btn-green" onclick="singleDeltaUpdate('${slug}','${cid}')">🆕 New Update</button>
      <button class="btn-3d btn-sm" onclick="singleForceScan('${slug}','${cid}')">🚀 Full Turbo</button>
      <button class="btn-3d btn-sm ${isRec?'btn-amber':'btn-red'}" onclick="quickToggleLiveRec('${slug}','${cid}','${isRec?'live':'recorded'}')">${isRec?'📼 Recorded (Tap Live)':'🔴 Live (Tap Rec)'}</button>
      <button class="btn-3d btn-sm btn-purple" onclick="openEditCourseModal()">✏️ Edit</button>
      <button class="btn-3d btn-sm btn-amber" onclick="healCourseLinks('${slug}','${cid}')">🩹 Auto-Heal</button>
      <button class="btn-3d btn-sm btn-red" onclick="deleteCourseFromMirror('${slug}','${cid}')">🗑️ Delete</button>
    </div>
    <div class="btn-row">
      <a class="btn-3d btn-sm btn-green" href="/api/export/${slug}/${cid}/tree?link_mode=original&token=${AUTH_TOKEN}" target="_blank">📄 TXT (Original)</a>
      <a class="btn-3d btn-sm btn-white" href="/api/export/${slug}/${cid}/tree?link_mode=playable&token=${AUTH_TOKEN}" target="_blank">▶️ TXT (Playable)</a>
      <a class="btn-3d btn-sm btn-white" href="/api/export/${slug}/${cid}/flat?link_mode=original&token=${AUTH_TOKEN}" target="_blank">📃 Flat TXT</a>
      <a class="btn-3d btn-sm btn-white" href="/api/export/${slug}/${cid}/m3u?link_mode=playable&token=${AUTH_TOKEN}" target="_blank">🎬 M3U</a>
      <a class="btn-3d btn-sm btn-white" href="/api/export/${slug}/${cid}/html?token=${AUTH_TOKEN}" target="_blank">🌐 HTML</a>
    </div>
    <h2 style="font-size:19px;font-weight:900">${c.pinned?'📌 ':''}${c.title} <small style="color:var(--muted)">(${cid})</small></h2>
    <div class="grid-4" style="margin-top:10px;margin-bottom:8px">
      <div class="kpi-3d" style="padding:10px 12px"><div class="kpi-lbl">Subjects / Topics</div><div style="font-weight:900;font-size:16px">${st.subjects||0} / ${st.chapters||0}</div></div>
      <div class="kpi-3d" style="padding:10px 12px"><div class="kpi-lbl">Videos / PDFs</div><div style="font-weight:900;font-size:16px">${st.videos||0}V / ${st.pdfs||0}P</div></div>
      <div class="kpi-3d" style="padding:10px 12px"><div class="kpi-lbl">Total Timing</div><div style="font-weight:900;font-size:16px;color:var(--blue-deep)">⏱️ ${st.total_timing||'0h 0m'}</div></div>
      <div class="kpi-3d" style="padding:10px 12px"><div class="kpi-lbl">Uploaded (Part 2)</div><div style="font-weight:900;font-size:16px;color:var(--green)">${upCnt} / ${st.classes||0}</div></div>
    </div>
    <div id="auditOutputBox"></div>
  `;
}

function renderMirrorStage() {
  const c = MIRROR_DATA.course, slug = c.server_slug, cid = c.course_id;
  const skips = c.skips || {}, rules = c.custom_rules || {}, subTopics = rules.subject_topics || {}, upMap = MIRROR_DATA.uploaded_map || {};
  const bc = document.getElementById("mirrorBreadcrumb"), body = document.getElementById("mirrorStageBox");
  const subs = (c.tree && c.tree.subjects) ? c.tree.subjects : [];

  if (MIRROR_SUB_IDX === null) {
    bc.innerHTML = `<button class="btn-3d btn-sm" onclick="MIRROR_TAB='subjects';renderMirrorStage()">📚 Subjects (${subs.length})</button>
                    <button class="btn-3d btn-sm btn-green" onclick="openAddSubjectModal()">➕ Add Subject</button>
                    <button class="btn-3d btn-sm btn-white" onclick="MIRROR_TAB='settings';renderMirrorStage()">⚙️ Rules, Category, VIP & Channels</button>`;

    if (MIRROR_TAB === "settings") {
      const sm = c.scan_mode || (c.daily_scan ? "daily" : "off");
      body.innerHTML = `
        <div class="grid-2">
          <div>
            <label class="flbl">Batch Status (Live / Recorded)</label><select id="mStatus"><option value="live" ${c.batch_status!=='recorded'?'selected':''}>🔴 Live</option><option value="recorded" ${c.batch_status==='recorded'?'selected':''}>📼 Recorded (Auto-Off Daily)</option></select>
            <label class="flbl">Scan Mode</label><select id="mScanMode"><option value="daily" ${sm==='daily'?'selected':''}>🔄 Daily</option><option value="one_time" ${sm==='one_time'?'selected':''}>1️⃣ One-Time</option><option value="off" ${sm==='off'?'selected':''}>⏸️ Off</option></select>
            <label class="flbl">Exam Category Tag</label><select id="mCat">${["General","SSC","Railway","UP Police","Defence","Board","Banking","Free"].map(x=>`<option value="${x}" ${(c.category||'General')===x?'selected':''}>${x}</option>`).join("")}</select>
            <label class="flbl">Access Tier (Mini Website)</label><select id="mTier"><option value="free" ${(c.access_tier||'free')==='free'?'selected':''}>🆓 Free</option><option value="vip" ${c.access_tier==='vip'?'selected':''}>🔑 VIP (Requires Access Key)</option></select>
            <label style="display:flex;align-items:center;gap:6px;font-weight:700;font-size:13px;margin:6px 0"><input type="checkbox" id="mPin" style="width:auto;margin:0" ${c.pinned?'checked':''}> 📌 Pin to Top on Mini Website</label>
            <label style="display:flex;align-items:center;gap:6px;font-weight:700;font-size:13px"><input type="checkbox" id="mWatch" style="width:auto;margin:0" ${c.watchlist?'checked':''}> 🔔 VIP Watchlist (Auto-Queue Termux)</label>
          </div>
          <div>
            <label class="flbl">Priority</label><select id="mPrio"><option value="1" ${c.priority==1?'selected':''}>P1 Top</option><option value="2" ${c.priority==2?'selected':''}>P2 High</option><option value="3" ${c.priority==3?'selected':''}>P3 Normal</option><option value="4" ${c.priority==4?'selected':''}>P4 Low</option></select>
            <label class="flbl">Media Channel / Forum Group ID</label><input id="mMediaCh" value="${rules.media_channel_id||''}">
            <label class="flbl">Thumbnail Channel ID</label><input id="mThumbCh" value="${rules.thumb_channel_id||''}">
            <label class="flbl">Quality Override</label><select id="mQual"><option value="">Global</option><option value="best" ${rules.quality==='best'?'selected':''}>Best</option><option value="1080" ${rules.quality==='1080'?'selected':''}>1080p</option><option value="720" ${rules.quality==='720'?'selected':''}>720p</option><option value="480" ${rules.quality==='480'?'selected':''}>480p</option><option value="360" ${rules.quality==='360'?'selected':''}>360p</option></select>
          </div>
        </div>
        <div class="btn-row">
          <button class="btn-3d btn-green" onclick="saveMirrorCourseRules('${slug}','${cid}',this)">💾 Save All Course Settings</button>
          <button class="btn-3d btn-red" onclick="toggleSkipItem('${slug}','${cid}','course','')">${skips.course?'↩️ Unskip Course':'⏭️ Hide / Skip Course'}</button>
        </div>`;
      return;
    }

    if (!subs.length) { body.innerHTML = `<div class="app-row">Abhi koi Subject nahi hai — Full Turbo Scan chalao ya ➕ Add Subject karo.</div>`; return; }
    const sSkips = new Set(skips.subjects || []);
    body.innerHTML = subs.map((s, idx) => {
      let vCnt = 0, pCnt = 0;
      (s.chapters || []).forEach(ch => (ch.lessons || []).forEach(l => { if (l.video_url) vCnt++; pCnt += (l.pdfs || []).length; }));
      const isSkip = sSkips.has(String(s.id));
      return `<div class="app-row" style="${isSkip?'opacity:.5':''}">
        <div style="cursor:pointer;flex:1" onclick="openMirrorSub(${idx})">
          <div style="font-weight:900;font-size:14.5px">📚 ${s.title} ${isSkip?'<span class="badge b-red">SKIPPED</span>':''}</div>
          <div style="font-size:12px;color:var(--muted);font-weight:700;margin-top:3px">📂 ${(s.chapters||[]).length} Topics • 🎬 ${vCnt} Videos • 📑 ${pCnt} PDFs</div>
        </div>
        <div class="btn-row" style="margin:0">
          <input id="topicMap_${s.id}" value="${subTopics[String(s.id)]||''}" placeholder="Topic ID" style="width:86px;margin:0;padding:5px 7px;font-size:11px">
          <button class="btn-3d btn-sm btn-green" onclick="saveSubjectTopic('${slug}','${cid}','${s.id}')">📌</button>
          <button class="btn-3d btn-sm btn-amber" onclick="recheckNode('subject','${s.id}','','')">🔄</button>
          <button class="btn-3d btn-sm btn-purple" onclick="openEditSubjectModal(${idx})">✏️</button>
          <button class="btn-3d btn-sm btn-white" onclick="toggleSkipItem('${slug}','${cid}','subjects','${s.id}')">${isSkip?'Unskip':'Skip'}</button>
          <button class="btn-3d btn-sm" onclick="openMirrorSub(${idx})">Open →</button>
        </div>
      </div>`;
    }).join("");
    return;
  }

  const curSub = subs[MIRROR_SUB_IDX];

  if (MIRROR_CHAP_IDX === null) {
    bc.innerHTML = `<button class="btn-3d btn-sm btn-white" onclick="goBackInstant()">⬅️ Subjects</button>
                    <button class="btn-3d btn-sm btn-green" onclick="openAddChapterModal('${curSub.id}')">➕ Add Topic</button>
                    <span style="font-weight:900">› ${curSub.title}</span>`;
    const cSkips = new Set(skips.chapters || []);
    body.innerHTML = (curSub.chapters || []).map((ch, cidx) => {
      const les = ch.lessons || [], vCnt = les.filter(l => l.video_url).length, pCnt = les.reduce((a, l) => a + (l.pdfs || []).length, 0);
      const isSkip = cSkips.has(String(ch.id));
      return `<div class="app-row" style="${isSkip?'opacity:.5':''}">
        <div style="cursor:pointer;flex:1" onclick="openMirrorChap(${cidx})">
          <div style="font-weight:900;font-size:14px">📂 ${ch.title} ${isSkip?'<span class="badge b-red">SKIPPED</span>':''}</div>
          <div style="font-size:12px;color:var(--muted);font-weight:700;margin-top:2px">🎬 ${vCnt} Videos • 📑 ${pCnt} PDFs (${les.length} Classes)</div>
        </div>
        <div class="btn-row" style="margin:0">
          <button class="btn-3d btn-sm btn-amber" onclick="recheckNode('chapter','${curSub.id}','${ch.id}','')">🔄</button>
          <button class="btn-3d btn-sm btn-purple" onclick="openEditChapterModal(${MIRROR_SUB_IDX},${cidx})">✏️</button>
          <button class="btn-3d btn-sm btn-white" onclick="toggleSkipItem('${slug}','${cid}','chapters','${ch.id}')">${isSkip?'Unskip':'Skip'}</button>
          <button class="btn-3d btn-sm" onclick="openMirrorChap(${cidx})">Open →</button>
        </div>
      </div>`;
    }).join("") || `<div class="app-row">No topics yet — tap ➕ Add Topic.</div>`;
    return;
  }

  const curChap = curSub.chapters[MIRROR_CHAP_IDX];
  const lessons = curChap.lessons || [];
  const lSkips = new Set(skips.lessons || []), vSkips = new Set(skips.videos || []), pSkips = new Set(skips.pdfs || []);

  bc.innerHTML = `
    <button class="btn-3d btn-sm btn-white" onclick="MIRROR_SUB_IDX=null;MIRROR_CHAP_IDX=null;renderMirrorStage();updateStickyBackBar()">📚 Subjects</button>
    <button class="btn-3d btn-sm btn-white" onclick="goBackInstant()">⬅️ ${curSub.title.slice(0,20)}</button>
    <button class="btn-3d btn-sm btn-green" onclick="openAddLessonModal('${curSub.id}','${curChap.id}')">➕ Add Class/PDF</button>
    <span style="font-weight:900">› ${curChap.title}</span>
  `;

  const vidLessons = lessons.map((l, origIdx) => ({ l, origIdx }));
  const pdfItems = [];
  lessons.forEach((l, origIdx) => (l.pdfs || []).forEach((p, pi) => pdfItems.push({ les: l, origIdx, pdf: p, pi: pi + 1 })));

  let tabContent = "";
  if (MIRROR_TAB === "videos") {
    tabContent = vidLessons.length ? vidLessons.map(({ l, origIdx }, i) => {
      const lid = String(l.id), up = upMap[lid], isLS = lSkips.has(lid), isVS = vSkips.has(lid);
      return `<div class="app-row" style="${(isLS||isVS)?'opacity:.5':''}">
        <div style="flex:1">
          <div style="font-weight:900;font-size:13.5px">🎬 ${i+1}. ${l.title}</div>
          <div style="margin-top:4px">
            <span class="badge ${l.video_url?'b-blue':'b-amber'}">${l.video_url?'Video ✅':'No Video'}</span>
            <span class="badge b-gray">${(l.pdfs||[]).length} PDFs</span>
            <span class="badge ${up&&up.has_video?'b-green':'b-gray'}">${up&&up.has_video?'Uploaded':'Pending'}</span>
          </div>
        </div>
        <div class="btn-row" style="margin:0">
          ${l.video_url ? `<button class="btn-3d btn-sm" onclick="playHlsStream('${l.video_url.replace(/'/g,"\\'")}','${l.title.replace(/'/g,"\\'")}',0)">▶ Play</button>` : ''}
          <button class="btn-3d btn-sm btn-amber" onclick="recheckNode('lesson','${curSub.id}','${curChap.id}','${lid}')">🔄</button>
          <button class="btn-3d btn-sm btn-purple" onclick="openEditLessonModal(${MIRROR_SUB_IDX},${MIRROR_CHAP_IDX},${origIdx})">✏️</button>
          <button class="btn-3d btn-sm btn-white" onclick="toggleSkipItem('${slug}','${cid}','lessons','${lid}')">${isLS?'Unskip':'Skip'}</button>
        </div>
      </div>`;
    }).join("") : `<div class="app-row">Is topic mein koi class nahi hai.</div>`;
  } else {
    tabContent = pdfItems.length ? pdfItems.map(item => {
      const lid = String(item.les.id), up = upMap[lid], isPS = pSkips.has(lid);
      return `<div class="app-row" style="${isPS?'opacity:.5':''}">
        <div style="flex:1"><div style="font-weight:900;font-size:13.5px">📄 ${item.pdf.title || item.les.title}</div><div style="margin-top:4px"><span class="badge b-blue">PDF #${item.pi}</span> <span class="badge ${up&&up.pdf_count>0?'b-green':'b-gray'}">${up&&up.pdf_count>0?'Uploaded':'Pending'}</span></div></div>
        <div class="btn-row" style="margin:0">
          <a class="btn-3d btn-sm btn-green" href="${item.pdf.url}" target="_blank">👁️ Open</a>
          <button class="btn-3d btn-sm btn-purple" onclick="openEditLessonModal(${MIRROR_SUB_IDX},${MIRROR_CHAP_IDX},${item.origIdx})">✏️</button>
          <button class="btn-3d btn-sm btn-white" onclick="toggleSkipItem('${slug}','${cid}','pdfs','${lid}')">${isPS?'Unskip':'Skip'}</button>
        </div>
      </div>`;
    }).join("") : `<div class="app-row">Is topic mein koi PDF nahi hai.</div>`;
  }

  body.innerHTML = `<div class="app-tabs"><button class="app-tab ${MIRROR_TAB==='videos'?'active':''}" onclick="MIRROR_TAB='videos';renderMirrorStage()">🎬 Classes (${vidLessons.length})</button><button class="app-tab ${MIRROR_TAB==='pdfs'?'active':''}" onclick="MIRROR_TAB='pdfs';renderMirrorStage()">📑 PDFs (${pdfItems.length})</button></div>${tabContent}`;
}

function openMirrorSub(idx) {
  MIRROR_SUB_IDX = idx; MIRROR_CHAP_IDX = null;
  try { history.pushState({ v: "mirror", s: idx }, ""); } catch {}
  renderMirrorStage(); updateStickyBackBar(); window.scrollTo({ top: 0, behavior: "instant" });
}
function openMirrorChap(cidx) {
  MIRROR_CHAP_IDX = cidx; MIRROR_TAB = "videos";
  try { history.pushState({ v: "mirror", ch: cidx }, ""); } catch {}
  renderMirrorStage(); updateStickyBackBar(); window.scrollTo({ top: 0, behavior: "instant" });
}

// ================= MIRROR ACTIONS (OPTIMISTIC 0ms REACTIONS) =================
async function quickToggleLiveRec(slug, cid, nextStatus) {
  // 0ms Optimistic UI update!
  if (MIRROR_DATA && MIRROR_DATA.course) {
    MIRROR_DATA.course.batch_status = nextStatus;
    renderMirrorCourseHeader();
  }
  const idx = COURSES.findIndex(x => x.server_slug === slug && String(x.course_id) === String(cid));
  if (idx !== -1) COURSES[idx].batch_status = nextStatus;
  toast(`✅ Batch marked ${nextStatus.toUpperCase()}!`);
  await api(`/api/mirror/${slug}/${cid}/rules`, { method: "POST", body: { batch_status: nextStatus } });
}

async function deleteCourseFromMirror(slug, cid) {
  if (!confirm(`Course '${cid}' ko 7-Day Recycle Bin mein move karein?`)) return;
  const alsoP2 = confirm("Kya Part 2 (Uploaded Channel Metadata) bhi saath delete karein?");
  // 0ms instant removal from local cache & back to catalog
  COURSES = COURSES.filter(x => !(x.server_slug === slug && String(x.course_id) === String(cid)));
  delete MIRROR_CACHE[`${slug}::${cid}`];
  goBackInstant();
  toast("♻️ Moving to 7-Day Recycle Bin...");
  await api(`/api/mirror/${slug}/${cid}/delete`, { method: "POST", body: { also_delete_part2: alsoP2 } });
  toast("♻️ Moved to Recycle Bin!");
}

async function openRecycleBinModal() {
  openEditModal("♻️ 7-Day Recycle Bin", `<div class="skel-line"></div>`);
  const items = (await api("/api/recycle-bin")).items || [];
  document.getElementById("editModalBody").innerHTML = items.length
    ? items.map(it => `
      <div class="app-row">
        <div><b>${it.title}</b><br><small style="color:var(--muted)">${it.key} • Deleted ${(it.deleted_at||'').slice(0,16)}</small></div>
        <div class="btn-row" style="margin:0">
          <button class="btn-3d btn-sm btn-green" onclick="restoreBinItem('${it.key}')">↩️ Restore</button>
          <button class="btn-3d btn-sm btn-red" onclick="purgeBinItem('${it.key}')">🗑️ Permanent</button>
        </div>
      </div>`).join("") + `<button class="btn-3d btn-sm btn-red" style="margin-top:8px" onclick="if(confirm('Empty entire Recycle Bin?')) purgeBinItem('')">🔥 Empty All Bin</button>`
    : `<div class="app-row">✅ Recycle Bin empty hai!</div>`;
}
async function restoreBinItem(key) { await api("/api/recycle-bin/restore", { method: "POST", body: { key } }); toast("✅ Course restored!"); closeEditModal(); COURSES_LOADED_TS = 0; loadMirrorFolder(true); }
async function purgeBinItem(key) { await api("/api/recycle-bin/purge", { method: "POST", body: key ? { key } : {} }); toast("🗑️ Permanently deleted!"); openRecycleBinModal(); }

async function healCourseLinks(slug, cid) {
  document.getElementById("auditOutputBox").innerHTML = `<span class="badge b-amber">🩹 Auditing & Auto-Healing broken links...</span>`;
  const r = (await api(`/api/mirror/${slug}/${cid}/heal`, { method: "POST" })).result;
  document.getElementById("auditOutputBox").innerHTML = `<div class="console-3d" style="margin-top:8px">Checked: ${r.checked} | Broken Found: ${r.broken} | 🩹 Auto-Healed: ${r.healed}</div>`;
  if (r.healed > 0) await reloadActiveMirror();
}

function openAddSubjectModal() {
  openEditModal("➕ Add Manual Subject", `
    <label class="flbl">Subject Name</label><input id="addTitle" placeholder="e.g., Marathon Specials">
    <label class="flbl">Thumbnail URL (Optional)</label><input id="addThumb">
    <button class="btn-3d btn-green" onclick="submitNodeAdd('subject',{title:document.getElementById('addTitle').value,thumbnail:document.getElementById('addThumb').value},this)">➕ Add Subject</button>
  `);
}
function openAddChapterModal(sid) {
  openEditModal("➕ Add Manual Topic", `
    <label class="flbl">Topic Name</label><input id="addTitle" placeholder="e.g., Complete Revision">
    <button class="btn-3d btn-green" onclick="submitNodeAdd('chapter',{subject_id:'${sid}',title:document.getElementById('addTitle').value},this)">➕ Add Topic</button>
  `);
}
function openAddLessonModal(sid, chid) {
  openEditModal("➕ Add Manual Class / Video / PDF", `
    <label class="flbl">Class Title</label><input id="addTitle" placeholder="e.g., Full Maths Marathon">
    <label class="flbl">Video URL (M3U8 / MP4 / YouTube)</label><input id="addVideo" placeholder="https://...">
    <label class="flbl">PDF URL (Optional)</label><input id="addPdf" placeholder="https://.../notes.pdf">
    <label class="flbl">Duration (Seconds, Optional)</label><input id="addDur" type="number" value="0">
    <button class="btn-3d btn-green" onclick="submitNodeAdd('lesson',{subject_id:'${sid}',chapter_id:'${chid}',title:document.getElementById('addTitle').value,video_url:document.getElementById('addVideo').value,pdf_url:document.getElementById('addPdf').value,duration:parseInt(document.getElementById('addDur').value||'0')},this)">➕ Add Class</button>
  `);
}
async function submitNodeAdd(level, payload, btn) {
  await withBtnBusy(btn, async () => {
    const c = MIRROR_DATA.course;
    await api(`/api/mirror/${c.server_slug}/${c.course_id}/add/${level}`, { method: "POST", body: payload });
    closeEditModal(); toast("✅ Added!"); await reloadActiveMirror();
  });
}

async function recheckNode(level, sid, chid, lid) {
  const c = MIRROR_DATA.course; toast(`🔄 Rechecking ${level}...`);
  try {
    const res = await api(`/api/mirror/${c.server_slug}/${c.course_id}/recheck`, { method: "POST", body: { level, subject_id: sid, chapter_id: chid, lesson_id: lid, force_refresh: true } });
    toast(`✅ Done! ${JSON.stringify(res.result).slice(0, 65)}`); await reloadActiveMirror();
  } catch (e) { toast("❌ " + e.message); }
}

function openEditModal(title, html) { document.getElementById("editModalTitle").textContent = title; document.getElementById("editModalBody").innerHTML = html; document.getElementById("editModal").style.display = "flex"; }
function closeEditModal() { document.getElementById("editModal").style.display = "none"; }

function openEditCourseModal() {
  const c = MIRROR_DATA.course;
  openEditModal("✏️ Edit Course Details", `
    <label class="flbl">Batch Title</label><input id="edTitle" value="${(c.title||'').replace(/"/g,'&quot;')}">
    <label class="flbl">Batch Thumbnail URL</label><input id="edThumb" value="${(c.thumbnail||'').replace(/"/g,'&quot;')}">
    <button class="btn-3d btn-green" onclick="submitNodeEdit('course',{title:document.getElementById('edTitle').value,thumbnail:document.getElementById('edThumb').value},this)">💾 Save Changes</button>
  `);
}
function openEditSubjectModal(sIdx) {
  const s = MIRROR_DATA.course.tree.subjects[sIdx];
  openEditModal("✏️ Edit Subject", `
    <label class="flbl">Subject Title</label><input id="edTitle" value="${(s.title||'').replace(/"/g,'&quot;')}">
    <label class="flbl">Thumbnail URL</label><input id="edThumb" value="${(s.thumbnail||'').replace(/"/g,'&quot;')}">
    <div class="btn-row"><button class="btn-3d btn-green" onclick="submitNodeEdit('subject',{subject_id:'${s.id}',title:document.getElementById('edTitle').value,thumbnail:document.getElementById('edThumb').value},this)">💾 Save</button><button class="btn-3d btn-red" onclick="if(confirm('Delete Subject?')) submitNodeEdit('subject',{subject_id:'${s.id}',action:'delete'},this)">🗑️ Delete</button></div>
  `);
}
function openEditChapterModal(sIdx, cIdx) {
  const s = MIRROR_DATA.course.tree.subjects[sIdx], ch = s.chapters[cIdx];
  openEditModal("✏️ Edit Topic", `
    <label class="flbl">Topic Title</label><input id="edTitle" value="${(ch.title||'').replace(/"/g,'&quot;')}">
    <div class="btn-row"><button class="btn-3d btn-green" onclick="submitNodeEdit('chapter',{subject_id:'${s.id}',chapter_id:'${ch.id}',title:document.getElementById('edTitle').value},this)">💾 Save</button><button class="btn-3d btn-red" onclick="if(confirm('Delete Topic?')) submitNodeEdit('chapter',{subject_id:'${s.id}',chapter_id:'${ch.id}',action:'delete'},this)">🗑️ Delete</button></div>
  `);
}
function openEditLessonModal(sIdx, cIdx, lIdx) {
  const s = MIRROR_DATA.course.tree.subjects[sIdx], ch = s.chapters[cIdx], l = ch.lessons[lIdx];
  openEditModal("✏️ Edit Class / Video / PDFs", `
    <label class="flbl">Class Title</label><input id="edTitle" value="${(l.title||'').replace(/"/g,'&quot;')}">
    <label class="flbl">Video M3U8 URL</label><input id="edVideo" value="${(l.video_url||'').replace(/"/g,'&quot;')}">
    <label class="flbl">Duration (Seconds)</label><input id="edDur" type="number" value="${l.duration||0}">
    <label class="flbl">PDFs JSON Array</label><textarea id="edPdfs">${JSON.stringify(l.pdfs || [], null, 2)}</textarea>
    <div class="btn-row"><button class="btn-3d btn-green" onclick="saveLessonEdit('${s.id}','${ch.id}','${l.id}',this)">💾 Save</button><button class="btn-3d btn-red" onclick="if(confirm('Delete Class?')) submitNodeEdit('lesson',{subject_id:'${s.id}',chapter_id:'${ch.id}',lesson_id:'${l.id}',action:'delete'},this)">🗑️ Delete</button></div>
  `);
}
async function saveLessonEdit(sid, chid, lid, btn) {
  try {
    await submitNodeEdit("lesson", { subject_id: sid, chapter_id: chid, lesson_id: lid, title: document.getElementById("edTitle").value, video_url: document.getElementById("edVideo").value, duration: parseInt(document.getElementById("edDur").value||"0"), pdfs: JSON.parse(document.getElementById("edPdfs").value||"[]") }, btn);
  } catch (e) { toast("❌ Invalid JSON: " + e.message); }
}
async function submitNodeEdit(level, payload, btn) {
  await withBtnBusy(btn, async () => {
    const c = MIRROR_DATA.course;
    await api(`/api/mirror/${c.server_slug}/${c.course_id}/edit/${level}`, { method: "POST", body: payload });
    closeEditModal(); toast("✅ Saved!");
    if (payload.action === "delete" && level === "subject") MIRROR_SUB_IDX = null;
    if (payload.action === "delete" && level === "chapter") MIRROR_CHAP_IDX = null;
    await reloadActiveMirror();
  });
}
async function saveSubjectTopic(slug, cid, sid) { toast("📌 Mapping..."); await api(`/api/mirror/${slug}/${cid}/subject-topic`, { method: "POST", body: { subject_id: sid, topic_thread_id: document.getElementById("topicMap_" + sid).value.trim() } }); toast("📌 Topic mapped!"); await reloadActiveMirror(); }
async function toggleSkipItem(slug, cid, scope, itemId) { toast("⚡ Updating..."); await api(`/api/mirror/${slug}/${cid}/skip`, { method: "POST", body: { scope, item_id: itemId } }); toast("✅ Updated!"); await reloadActiveMirror(); }
async function saveMirrorCourseRules(slug, cid, btn) {
  await withBtnBusy(btn, async () => {
    const prevTopics = ((MIRROR_DATA.course.custom_rules || {}).subject_topics) || {};
    await api(`/api/mirror/${slug}/${cid}/rules`, { method: "POST", body: {
      batch_status: document.getElementById("mStatus").value, scan_mode: document.getElementById("mScanMode").value,
      category: document.getElementById("mCat").value, access_tier: document.getElementById("mTier").value,
      pinned: document.getElementById("mPin").checked, priority: parseInt(document.getElementById("mPrio").value), watchlist: document.getElementById("mWatch").checked,
      custom_rules: { media_channel_id: document.getElementById("mMediaCh").value ? parseInt(document.getElementById("mMediaCh").value) : null, thumb_channel_id: document.getElementById("mThumbCh").value ? parseInt(document.getElementById("mThumbCh").value) : null, quality: document.getElementById("mQual").value, subject_topics: prevTopics }
    }});
    toast("✅ Course rules saved!"); await reloadActiveMirror();
  });
}
async function singleForceScan(slug, cid) { toast("🚀 Starting Full Turbo..."); await api("/api/courses/bulk-action", { method: "POST", body: { action: "force_scan", server_slug: slug, course_ids: [cid], force_refresh: true } }); toast("🚀 Full Turbo Scan started!"); }

function playHlsStream(url, title, seekSec = 0) {
  currentStreamUrl = url;
  const hlsProxy = (MIRROR_DATA && MIRROR_DATA.hls_proxy) ? MIRROR_DATA.hls_proxy : "";
  const cfProxy = (MIRROR_DATA && MIRROR_DATA.cf_proxy) ? MIRROR_DATA.cf_proxy : "";
  let playUrl = url;
  if (url.includes("rojgarwithankit.co.in") && hlsProxy) playUrl = `${hlsProxy}?url=${encodeURIComponent(url)}`;
  else if (cfProxy && url.includes(".m3u8")) playUrl = `${cfProxy}?url=${encodeURIComponent(url)}`;

  document.getElementById("playerTitle").textContent = title;
  document.getElementById("playerModal").style.display = "flex";
  const video = document.getElementById("hlsPlayer");
  if (hlsInstance) { hlsInstance.destroy(); hlsInstance = null; }
  if (window.Hls && Hls.isSupported()) {
    hlsInstance = new Hls(); hlsInstance.loadSource(playUrl); hlsInstance.attachMedia(video);
    hlsInstance.on(Hls.Events.MANIFEST_PARSED, (_, data) => {
      document.getElementById("hlsQualitySel").innerHTML = `<option value="-1">Auto</option>` + (data.levels || []).map((lv, i) => `<option value="${i}">${lv.height}p</option>`).join("");
      if (seekSec > 2) video.currentTime = seekSec;
      video.play().catch(()=>{});
    });
  } else { video.src = playUrl; if (seekSec > 2) video.currentTime = seekSec; video.play().catch(()=>{}); }
  video.ontimeupdate = () => { if (video.currentTime > 5) localStorage.setItem("rwa_v5_resume", JSON.stringify({ url, title, time: Math.floor(video.currentTime) })); };
}
function closePlayer() { if (hlsInstance) { hlsInstance.destroy(); hlsInstance = null; } document.getElementById("hlsPlayer").pause(); document.getElementById("playerModal").style.display = "none"; updateResumeBanner(); }

// ================= DAILY, TERMUX, CHANNELS, VAULT, ERRORS =================
async function loadDailyFolder(signal = null) {
  const opts = signal ? { signal } : {};
  const [stRes, dash] = await Promise.all([api("/api/settings", opts), api(`/api/dashboard?server_slug=${encodeURIComponent(getActiveServerSlug())}`, opts), loadCoursesData(false, false, signal)]);
  const st = stRes.settings;
  document.getElementById("dailyEnabledSel").value = String(st.daily_scan_enabled !== false);
  document.getElementById("dailyHour").value = st.daily_scan_hour ?? 2; document.getElementById("dailyMin").value = st.daily_scan_minute ?? 0;
  document.getElementById("dailyTimeLimit").value = st.daily_time_limit_min ?? 60; document.getElementById("lockedErrStreak").value = st.locked_error_streak ?? 10;
  document.getElementById("recordedDays").value = st.recorded_inactive_days ?? 25; document.getElementById("dailySpeedMode").value = st.speed_mode || "turbo";
  const active = COURSES.filter(c => (c.scan_mode === "daily" || c.scan_mode === "one_time" || c.daily_scan)).sort((a,b) => (a.priority||3) - (b.priority||3));
  document.getElementById("dailyQueueList").innerHTML = active.length ? active.map(c => `<div class="app-row"><span><span class="badge b-purple">P${c.priority||3}</span> <b>${c.title}</b></span><span class="badge ${c.scan_mode==='one_time'?'b-amber':'b-green'}">${(c.scan_mode||'daily').toUpperCase()}</span></div>`).join("") : `<small>No daily courses yet.</small>`;
  document.getElementById("dailyDiffsBox").innerHTML = (dash.recent_diffs || []).length ? dash.recent_diffs.map(df => `<div class="app-row"><div><b>${df.title}</b> <span class="badge b-green">+${df.new_count} New</span> <span class="badge b-amber">~${df.updated_count} Upd</span></div></div>`).join("") : `<small>No diffs yet.</small>`;
}
async function saveDailySettings(btn) {
  await withBtnBusy(btn, async () => {
    await api("/api/settings", { method: "POST", body: { daily_scan_enabled: document.getElementById("dailyEnabledSel").value === "true", daily_scan_hour: parseInt(document.getElementById("dailyHour").value), daily_scan_minute: parseInt(document.getElementById("dailyMin").value), daily_time_limit_min: parseInt(document.getElementById("dailyTimeLimit").value||"0"), locked_error_streak: parseInt(document.getElementById("lockedErrStreak").value||"10"), recorded_inactive_days: parseInt(document.getElementById("recordedDays").value), speed_mode: document.getElementById("dailySpeedMode").value } });
    toast("✅ Daily & Turbo rules saved!");
  });
}
async function runDailyNow(btn) { await withBtnBusy(btn, async () => { await api("/api/daily/run", { method: "POST" }); toast("⏰ Smart Delta Daily Scan started!"); }); }

async function loadTermuxFolder(isPoll = false, signal = null) {
  const res = await api("/api/termux/overview", signal ? { signal } : {});
  document.getElementById("workersGrid").innerHTML = (res.workers || []).length ? res.workers.map(w => `
    <div class="kpi-3d">
      <div style="display:flex;justify-content:space-between;align-items:center"><b>📱 ${w.id}</b><span class="badge ${w.online?'b-green':'b-red'}">${w.online?'🟢 ONLINE':'🔴 OFFLINE'}</span></div>
      <div class="kpi-sub" style="margin:6px 0">🔋 ${w.battery_pct ?? 'N/A'}% • 💾 ${w.free_gb ?? 'N/A'} GB</div>
      <div style="font-size:12px;color:var(--muted);font-weight:700;margin-bottom:8px">${w.current_status || 'Idle'}</div>
      <div class="btn-row" style="margin:0"><button class="btn-3d btn-sm btn-white" onclick="sendWorkerCmd('${w.id}','clear_cache')">🧹 Cache</button><button class="btn-3d btn-sm btn-amber" onclick="sendWorkerCmd('${w.id}','pull_config')">🔄 Sync</button><button class="btn-3d btn-sm btn-red" onclick="sendWorkerCmd('${w.id}','restart')">🔁 Restart</button></div>
    </div>`).join("") : `<small>No Termux worker online.</small>`;
  document.getElementById("jobsTableBody").innerHTML = (res.jobs || []).map(j => { const p = j.progress || {}; return `<tr><td><code>${j.id}</code></td><td><b>${j.title}</b></td><td><span class="badge b-purple">${j.quality}</span></td><td><span class="badge ${j.status==='completed'?'b-green':j.status==='running'?'b-amber':'b-gray'}">${j.status}</span></td><td style="min-width:190px"><small><b>${p.stage||''}</b></small><div class="tube-bar"><div class="tube-fill" style="width:${p.pct||0}%"></div></div><small>DL: ${p.dl_speed||'0'} • UL: ${p.up_speed||'0'}</small></td><td class="btn-row" style="margin:0"><button class="btn-3d btn-sm btn-amber" onclick="ctrlJob('${j.id}',{pause:true})">⏸️</button><button class="btn-3d btn-sm btn-green" onclick="ctrlJob('${j.id}',{pause:false})">▶️</button><button class="btn-3d btn-sm btn-white" onclick="ctrlJob('${j.id}',{skip:true})">⏭️</button><button class="btn-3d btn-sm btn-red" onclick="ctrlJob('${j.id}',{cancel:true})">🛑</button></td></tr>`; }).join("");
  const failed = res.failed || [];
  document.getElementById("failedCountSpan").textContent = failed.length;
  document.getElementById("failedQueueBox").innerHTML = failed.length ? failed.map(f => `<div class="app-row"><div><b>${f.course_title}</b> › ${(f.les||{}).title||''}<br><small style="color:var(--red)">${f.reason||''}</small></div></div>`).join("") : `<small style="color:var(--green)">✅ Zero failed uploads!</small>`;
}
async function retryAllFailedNow(btn) { await withBtnBusy(btn, async () => { const r = await api("/api/termux/failed/retry", { method: "POST" }); toast(`🔁 Queued ${r.retried_count} failed items!`); loadTermuxFolder(); }); }
async function ctrlJob(jid, body) { await api(`/api/termux/job/${jid}/control`, { method: "POST", body }); toast("✅ Sent!"); loadTermuxFolder(); }
async function sendWorkerCmd(wid, cmd) { await api(`/api/termux/worker/${wid}/command`, { method: "POST", body: { cmd } }); toast(`📡 '${cmd}' sent`); }

async function loadChannelsFolder(signal = null) {
  const st = (await api("/api/settings", signal ? { signal } : {})).settings;
  document.getElementById("defMediaCh").value = st.default_media_channel || ""; document.getElementById("defThumbCh").value = st.default_thumb_channel || "";
  document.getElementById("txtArchiveCh").value = st.txt_archive_channel || ""; document.getElementById("backupCh").value = st.backup_channel || "";
  document.getElementById("announceCh").value = st.student_announce_channel || ""; document.getElementById("autoForumTopics").checked = st.auto_create_forum_topics !== false;
  document.getElementById("catChannelsBox").value = JSON.stringify(st.category_channels || {}, null, 2);
  document.getElementById("botPoolBox").value = (st.bot_pool || []).join("\n"); document.getElementById("globalQuality").value = st.quality || "best";
  document.getElementById("globalNumbering").value = st.numbering_mode || "course"; document.getElementById("speedLimitMbps").value = st.speed_limit_mbps || 0;
  document.getElementById("captionTplBox").value = st.caption_template || "";
}
async function saveChannelBotSettings(btn) {
  const pId = v => v.trim() ? parseInt(v.trim()) : null;
  await withBtnBusy(btn, async () => {
    try {
      await api("/api/settings", { method: "POST", body: {
        default_media_channel: pId(document.getElementById("defMediaCh").value), default_thumb_channel: pId(document.getElementById("defThumbCh").value),
        txt_archive_channel: pId(document.getElementById("txtArchiveCh").value), backup_channel: pId(document.getElementById("backupCh").value),
        student_announce_channel: pId(document.getElementById("announceCh").value), auto_create_forum_topics: document.getElementById("autoForumTopics").checked,
        category_channels: JSON.parse(document.getElementById("catChannelsBox").value || "{}"),
        bot_pool: document.getElementById("botPoolBox").value.split("\n").map(x => x.trim()).filter(Boolean),
        quality: document.getElementById("globalQuality").value, numbering_mode: document.getElementById("globalNumbering").value,
        speed_limit_mbps: parseFloat(document.getElementById("speedLimitMbps").value || "0"), caption_template: document.getElementById("captionTplBox").value,
      }});
      toast("✅ Channels & Auto-Routing live synced!");
    } catch (e) { toast("❌ " + e.message); }
  });
}

async function loadVaultFolder(signal = null) {
  const opts = signal ? { signal } : {};
  document.getElementById("portalApiEndpoints").textContent =
    `GET ${location.origin}/api/mini/version\nGET ${location.origin}/api/mini/courses\nGET ${location.origin}/api/mini/course/{slug}/{id}\nGET ${location.origin}/api/mini/latest\nGET ${location.origin}/health`;
  const [stRes, keysRes] = await Promise.all([api("/api/settings", opts), api("/api/vip-keys", opts)]);
  const st = stRes.settings;
  document.getElementById("miniNoticeOn").checked = !!st.mini_notice_enabled; document.getElementById("miniNoticeTxt").value = st.mini_notice_text || "";
  document.getElementById("miniMaintOn").checked = !!st.mini_maintenance_mode; document.getElementById("miniMaintMsg").value = st.mini_maintenance_msg || "";
  document.getElementById("miniOrigins").value = (st.mini_allowed_origins || []).join(", "); document.getElementById("miniSecret").value = st.mini_api_secret || "";

  document.getElementById("vipKeysBox").innerHTML = (keysRes.keys || []).map(k => `
    <div class="app-row">
      <div><code><b>${k.code}</b></code> <span class="badge ${k.expired?'b-red':'b-green'}">${k.expired?'EXPIRED':k.days+'d'}</span><br><small>${k.note||''}</small></div>
      <div class="btn-row" style="margin:0"><button class="btn-3d btn-sm btn-white" onclick="copyText('${k.code}')">📋</button><button class="btn-3d btn-sm btn-red" onclick="revokeVipKey('${k.code}')">🗑️</button></div>
    </div>`).join("") || `<small>No VIP keys yet.</small>`;

  try {
    const res = await api("/api/staff", opts);
    document.getElementById("staffListBox").innerHTML = (res.staff || []).map(u => `<div class="app-row"><span><b>${u.username}</b> <span class="badge b-blue">${u.role}</span></span>${u.username!=='admin'?`<button class="btn-3d btn-sm btn-red" onclick="delStaff('${u.username}')">Delete</button>`:''}</div>`).join("");
    document.getElementById("staffAuditBox").textContent = (res.activity || []).map(a => `[${(a.created_at||'').slice(5,16)}] ${a.username}: ${a.action} ${a.target}`).join("\n") || "No activity logged yet.";
  } catch { document.getElementById("staffListBox").innerHTML = `<small>Superadmin required.</small>`; }
}

async function uploadTxtToVault(input) {
  if (!input.files || !input.files[0]) return;
  const fd = new FormData(); fd.append("file", input.files[0]); fd.append("title", document.getElementById("txtImportTitle").value.trim()); fd.append("server_slug", document.getElementById("txtImportServer").value.trim() || "custom_txt");
  try { const r = (await api("/api/txt/import", { method: "POST", body: fd })).result; toast(`✅ Imported '${r.title}': ${r.stats.videos}V / ${r.stats.pdfs}P!`); COURSES_LOADED_TS = 0; }
  catch (e) { toast("❌ " + e.message); }
  input.value = "";
}
async function restoreVaultZip(input) {
  if (!input.files || !input.files[0] || !confirm("Restore full backup ZIP into MongoDB?")) return;
  const fd = new FormData(); fd.append("file", input.files[0]);
  try { const r = (await api("/api/vault/restore-zip", { method: "POST", body: fd })).result; toast(`♻️ Restored P1:${r.restored_part1}, P2:${r.restored_part2}`); COURSES_LOADED_TS = 0; }
  catch (e) { toast("❌ " + e.message); }
  input.value = "";
}
async function saveMiniWebsiteControls(btn) {
  await withBtnBusy(btn, async () => {
    await api("/api/settings", { method: "POST", body: {
      mini_notice_enabled: document.getElementById("miniNoticeOn").checked, mini_notice_text: document.getElementById("miniNoticeTxt").value.trim(),
      mini_maintenance_mode: document.getElementById("miniMaintOn").checked, mini_maintenance_msg: document.getElementById("miniMaintMsg").value.trim(),
      mini_allowed_origins: document.getElementById("miniOrigins").value.split(",").map(x => x.trim()).filter(Boolean),
      mini_api_secret: document.getElementById("miniSecret").value.trim(),
    }});
    toast("✅ Mini Website updated live!");
  });
}
async function generateVipKey(btn) {
  await withBtnBusy(btn, async () => {
    const k = (await api("/api/vip-keys", { method: "POST", body: { days: parseInt(document.getElementById("vipDays").value||"30"), note: document.getElementById("vipNote").value.trim() } })).key;
    copyText(k.code); toast(`🔑 Generated & Copied: ${k.code}`); loadVaultFolder();
  });
}
async function revokeVipKey(code) { await api(`/api/vip-keys/${code}`, { method: "DELETE" }); loadVaultFolder(); }
async function addStaffUser(btn) { await withBtnBusy(btn, async () => { await api("/api/staff", { method: "POST", body: { username: document.getElementById("staffUser").value.trim(), password: document.getElementById("staffPass").value.trim(), role: document.getElementById("staffRole").value } }); toast("✅ Staff added!"); loadVaultFolder(); }); }
async function delStaff(u) { await api(`/api/staff/${u}`, { method: "DELETE" }); loadVaultFolder(); }
function downloadVaultZip() { window.open(`/api/vault/export-zip?server_slug=${getActiveServerSlug()}&token=${AUTH_TOKEN}`, "_blank"); }
async function downloadComboTxt() { const name = document.getElementById("comboName").value.trim() || "Combo"; const r = await api("/api/combos/download", { method: "POST", body: { name, items: JSON.parse(document.getElementById("comboItemsJson").value) } }); const a = document.createElement("a"); a.href = URL.createObjectURL(await r.blob()); a.download = `${name}.txt`; a.click(); }

async function loadErrorLogs(isPoll = false, signal = null) {
  const opts = signal ? { signal } : {};
  const src = document.getElementById("errSourceFilter").value;
  const [eRes, dRes] = await Promise.all([api(`/api/errors?source=${src}&limit=80`, opts), api(`/api/dashboard?server_slug=${encodeURIComponent(getActiveServerSlug())}`, opts)]);
  document.getElementById("liveConsoleBox").textContent = (dRes.console || []).join("\n") || "Console ready...";
  LAST_ERRORS = eRes.errors || [];
  document.getElementById("errorLogsBox").innerHTML = LAST_ERRORS.length ? LAST_ERRORS.map((e, i) => `
    <div class="err-card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
        <div><span class="badge b-red">${e.source}</span> ${e.server_slug?`<span class="badge b-blue">${e.server_slug}</span>`:''} <b>${e.message}</b></div>
        <button class="btn-3d btn-sm btn-white" onclick="copyOneError(${i})">📋 Copy</button>
      </div>
      <div style="font-family:monospace;font-size:11px;color:#7f1d1d;margin-top:4px;word-break:break-all">[${e.created_at}] ${e.details||''}</div>
    </div>`).join("") : `<div style="color:var(--green);font-weight:800">✅ Zero errors logged!</div>`;
}
function copyOneError(i) { const e = LAST_ERRORS[i]; if (e) copyText(`[${e.created_at}] [${e.source}] [${e.server_slug}] ${e.message}\n${e.details||''}`); }
function copyAllErrors() { copyText(LAST_ERRORS.map(e => `[${e.created_at}] [${e.source}] [${e.server_slug}] ${e.message} | ${e.details||''}`).join("\n")); }
async function clearAllErrors(btn) { await withBtnBusy(btn, async () => { await api("/api/errors", { method: "DELETE" }); toast("🗑️ Cleared!"); loadErrorLogs(); }); }
