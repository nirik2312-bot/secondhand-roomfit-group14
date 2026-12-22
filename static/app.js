const state = {
  searches: [],
  catalog: [],
  cardViewMode: {}, // item_id -> 'staged' | 'original'
  systemHealth: null,
  activeModalItemId: null,
  activeTab: "search",
  isSwitching: false,
  pendingMakeSearchId: null,
  makePollTimer: null,
  pendingLocalSearchId: null,
  localPollTimer: null,
  stagingInFlight: new Set(),
  dailyInFlight: new Set(),
  cachePinged: new Set(),
  deferredCatalogRefresh: false,
  quickFilter: "all",
  favorites: new Set(),
};

const FAVORITES_STORAGE_KEY = "roomfit_favorites_v1";

function loadFavoritesFromStorage() {
  try {
    const raw = JSON.parse(localStorage.getItem(FAVORITES_STORAGE_KEY) || "[]");
    if (Array.isArray(raw)) state.favorites = new Set(raw.map((x) => Number(x)).filter(Boolean));
  } catch {
    state.favorites = new Set();
  }
}

function saveFavoritesToStorage() {
  try {
    localStorage.setItem(FAVORITES_STORAGE_KEY, JSON.stringify(Array.from(state.favorites)));
  } catch {
    // ignore storage restrictions
  }
}

function updateFavoritesCounter() {
  const el = $("favCountNum");
  if (!el) return;
  const visibleFavs = state.catalog.filter((it) => state.favorites.has(Number(it.id))).length;
  el.textContent = visibleFavs;
}

window.toggleFavorite = function (event, itemId) {
  if (event) {
    event.preventDefault();
    event.stopPropagation();
  }
  const idNum = Number(itemId);
  if (state.favorites.has(idNum)) {
    state.favorites.delete(idNum);
  } else {
    state.favorites.add(idNum);
    showToast("נשמר למועדפים!", "ok");
  }
  saveFavoritesToStorage();
  updateFavoritesCounter();
  if (state.quickFilter === "favorites") {
    renderCatalogGrid();
    return;
  }
  const btn = $(`favBtn-${idNum}`);
  if (btn) {
    const isFav = state.favorites.has(idNum);
    btn.classList.toggle("is-fav", isFav);
    btn.setAttribute("aria-pressed", isFav ? "true" : "false");
    const svg = btn.querySelector("svg");
    if (svg) svg.setAttribute("fill", isFav ? "currentColor" : "none");
  }
};

window.setQuickFilter = function (filterKey) {
  state.quickFilter = filterKey || "all";
  document.querySelectorAll(".qfilter-pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.qfilter === state.quickFilter);
  });
  renderCatalogGrid();
};

const $ = (id) => document.getElementById(id);

let _ephemeralClientId = "";

function getClientId() {
  const key = "roomfit_client_id";
  const makeId = () =>
    typeof crypto !== "undefined" && crypto.randomUUID
      ? `rf_${crypto.randomUUID()}`
      : `rf_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
  try {
    let cid = localStorage.getItem(key) || "";
    if (!cid) {
      cid = makeId();
      localStorage.setItem(key, cid);
    }
    return cid;
  } catch {
    if (!_ephemeralClientId) _ephemeralClientId = makeId();
    return _ephemeralClientId;
  }
}

function apiFetch(url, options = {}) {
  const headers = new Headers(options.headers || {});
  headers.set("X-Client-Id", getClientId());
  return fetch(url, { ...options, headers });
}

function friendlyErrorMessage(err, fallback = "אירעה שגיאה זמנית – נסו שוב בעוד כמה שניות.") {
  const raw = String(err?.message || err || "").trim();
  if (!raw) return fallback;
  if (/load failed|failed to fetch|networkerror|network request failed|abort|offline|timeout/i.test(raw)) {
    return "החיבור לשרת נקטע זמנית – בדקו את האינטרנט ונסו שוב בעוד כמה שניות.";
  }
  return raw;
}

async function compressImageForUpload(file, maxSide = 1600, quality = 0.85) {
  if (!file || !file.type || !file.type.startsWith("image/") || file.size <= 900 * 1024) {
    return file;
  }
  if (file.type.toLowerCase().includes("svg") || file.type.toLowerCase().includes("gif")) {
    return file;
  }
  try {
    let source = null;
    let width = 0;
    let height = 0;
    let cleanup = null;

    if (typeof createImageBitmap === "function") {
      try {
        const bmp = await createImageBitmap(file);
        source = bmp;
        width = bmp.width;
        height = bmp.height;
        cleanup = () => bmp.close();
      } catch {
        source = null;
      }
    }

    if (!source) {
      const objUrl = URL.createObjectURL(file);
      cleanup = () => URL.revokeObjectURL(objUrl);
      source = await new Promise((resolve, reject) => {
        const img = new Image();
        img.onload = () => resolve(img);
        img.onerror = reject;
        img.src = objUrl;
      });
      width = source.naturalWidth || source.width;
      height = source.naturalHeight || source.height;
    }

    if (!width || !height) {
      if (cleanup) cleanup();
      return file;
    }

    const scale = Math.min(1, maxSide / Math.max(width, height));
    const targetW = Math.max(1, Math.round(width * scale));
    const targetH = Math.max(1, Math.round(height * scale));
    const canvas = document.createElement("canvas");
    canvas.width = targetW;
    canvas.height = targetH;
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      if (cleanup) cleanup();
      return file;
    }
    ctx.drawImage(source, 0, 0, targetW, targetH);
    if (cleanup) cleanup();

    const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", quality));
    if (!blob || blob.size >= file.size) return file;
    const baseName = (file.name || "photo").replace(/\.[^.]+$/, "");
    return new File([blob], `${baseName}.jpg`, { type: "image/jpeg" });
  } catch {
    return file;
  }
}

async function safeJson(res) {
  const txt = await res.text();
  try {
    return JSON.parse(txt);
  } catch {
    throw new Error(
      res.status >= 500
        ? "השרת מתעורר או עמוס כרגע – נסו שוב בעוד כמה שניות."
        : "התקבלה תשובה לא צפויה מהשרת – נסו שוב."
    );
  }
}

let revealObserver = null;

function initRevealObserver() {
  if (revealObserver) revealObserver.disconnect();
  revealObserver = new IntersectionObserver(
    (entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add("in-view");
          revealObserver.unobserve(entry.target);
        }
      });
    },
    { threshold: 0.08, rootMargin: "0px 0px -30px 0px" }
  );
  observeReveals();
}

function observeReveals(scope = document) {
  scope.querySelectorAll(".reveal").forEach((el) => {
    const rect = el.getBoundingClientRect();
    if (rect.top < window.innerHeight * 0.95 && rect.bottom > 0) {
      el.classList.add("in-view");
    } else if (revealObserver) {
      revealObserver.observe(el);
    }
  });
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function safeHref(url) {
  const s = String(url || "").trim();
  return /^https?:\/\//i.test(s) ? escapeHtml(s) : "#";
}

function handleImgError(imgEl) {
  imgEl.onerror = null;
  imgEl.src =
    "data:image/svg+xml;charset=UTF-8," +
    encodeURIComponent(
      '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300" viewBox="0 0 400 300"><rect width="400" height="300" fill="#e8e8ed"/><text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#6e6e73" font-family="-apple-system, Heebo, Arial" font-size="15">תמונה אינה זמינה</text></svg>'
    );
}
window.handleImgError = handleImgError;

function showToast(message, type = "ok") {
  const stack = $("toastStack");
  if (!stack) return;
  // Prevent stacking duplicate identical toasts on repeated clicks
  Array.from(stack.children).forEach((existing) => {
    if (existing.textContent === message) existing.remove();
  });
  const el = document.createElement("div");
  el.className = `toast ${type === "error" ? "toast-error" : "toast-ok"}`;
  el.textContent = message;
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transform = "translateY(8px)";
    el.style.transition = "all 0.28s ease";
    setTimeout(() => el.remove(), 300);
  }, 4200);
}

function formatHeDate(isoStr) {
  if (!isoStr) return "";
  const m = String(isoStr).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
  if (!m) return isoStr;
  return `${m[3]}.${m[2]}.${m[1]} · ${m[4]}:${m[5]}`;
}

function scrollToEl(e, targetId) {
  if (e) e.preventDefault();
  const target = $(targetId);
  if (!target) return;
  const y = target.getBoundingClientRect().top + window.scrollY - 62;
  window.scrollTo({ top: y, behavior: "smooth" });
}
window.scrollToEl = scrollToEl;

function scrollToStudio(e) {
  scrollToEl(e, "studioFormSection");
}
window.scrollToStudio = scrollToStudio;

function goStartSearch(e) {
  if (e) e.preventDefault();
  if (state.activeTab !== "search") {
    switchTab("search");
    setTimeout(() => scrollToEl(null, "studioFormSection"), 260);
  } else {
    scrollToEl(null, "studioFormSection");
  }
}
window.goStartSearch = goStartSearch;

function moveTabIndicator() {
  const container = $("mainTabs");
  const indicator = $("tabIndicator");
  const activeBtn = container?.querySelector(".tab-btn.active");
  if (!container || !indicator) return;
  if (!activeBtn) {
    indicator.style.opacity = "0";
    return;
  }

  const containerRect = container.getBoundingClientRect();
  const btnRect = activeBtn.getBoundingClientRect();
  const offsetLeft = btnRect.left - containerRect.left;
  indicator.style.width = `${btnRect.width}px`;
  indicator.style.transform = `translateX(${offsetLeft}px)`;
  indicator.style.opacity = "1";
}

function switchTab(tabName) {
  if (state.activeTab === tabName && $(`tab-${tabName}`)?.classList.contains("active")) {
    if (tabName === "catalog") loadCatalog();
    if (tabName === "audit") {
      nextPanel.querySelectorAll(".reveal").forEach((el) => el.classList.add("in-view"));
      loadAuditAndQuarantine();
    }
    return;
  }

  const prevPanel = $(`tab-${state.activeTab}`);
  const nextPanel = $(`tab-${tabName}`);
  if (!nextPanel) return;

  state.activeTab = tabName;
  if (window.history && window.history.replaceState) {
    const curPath = window.location.pathname.replace(/\/+$/, "") || "/";
    if (tabName === "audit" && curPath !== "/admin") {
      window.history.replaceState(null, "", "/admin");
    } else if (tabName !== "audit" && curPath === "/admin") {
      window.history.replaceState(null, "", "/");
    }
  }

  document.querySelectorAll(".tab-btn").forEach((b) => {
    const isAct = b.dataset.tab === tabName;
    b.classList.toggle("active", isAct);
    b.setAttribute("aria-selected", isAct ? "true" : "false");
  });
  moveTabIndicator();

  const activateNext = () => {
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.remove("active", "leaving");
    });
    void nextPanel.offsetWidth;
    nextPanel.classList.add("active");
    window.scrollTo({ top: 0, behavior: "smooth" });
    requestAnimationFrame(() => observeReveals(nextPanel));
    if (tabName === "catalog") loadCatalog();
    if (tabName === "audit") {
      nextPanel.querySelectorAll(".reveal").forEach((el) => el.classList.add("in-view"));
      loadAuditAndQuarantine();
    }
  };

  if (prevPanel && prevPanel !== nextPanel) {
    prevPanel.classList.remove("active");
    prevPanel.classList.add("leaving");
    setTimeout(activateNext, 170);
  } else {
    activateNext();
  }
}
window.switchTab = switchTab;

function renderQuota(q) {
  if (!q) return;
  const pill = $("quotaPill");
  const limit = q.daily_limit ?? 112;
  const used = q.images_used ?? 0;
  if (pill) {
    $("quotaPillValue").textContent = `${q.remaining} / ${limit}`;
    pill.title = `נותרו ~${q.neurons_remaining ?? 0} מתוך ${q.daily_neurons_limit ?? 10000} Neurons להיום (מתאפס ב-00:00 UTC / 02:00 שעון ישראל)`;
    pill.classList.toggle("warning", Boolean(q.alert_active));
  }

  const banner = $("quotaAlertBanner");
  if (q.alert_active) {
    $("quotaAlertText").textContent = q.alert_message;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }

  $("kpiGeminiUsed").textContent = used;
  $("kpiRemaining").textContent = q.remaining;
  $("kpiCacheHits").textContent = q.cache_hits_saved;
}

function renderSystemHealth(h) {
  if (!h) return;
  const el = $("systemHealthStrip");
  if (!el) return;
  const rows = [
    { label: "מסד נתונים ואחסון", val: h.database, ok: true },
    { label: "חיבור Make (תהליך 1)", val: h.make_webhook ? "מחובר (Webhook)" : "מצב סריקה מקומית", ok: h.make_webhook },
    { label: "Gemini טקסט (תהליך 2)", val: h.gemini_key_set ? h.gemini_text_model : "חסר מפתח", ok: h.gemini_key_set },
    { label: "הדמיות Cloudflare AI (ראשי)", val: h.cloudflare_configured ? h.cloudflare_image_model : "חסר Account/Token", ok: h.cloudflare_configured },
    { label: "גיבוי אוטומטי (תהליך 3)", val: h.cloudflare_configured ? h.cloudflare_fallback_model : "ממתין ל-Cloudflare", ok: h.cloudflare_configured },
    { label: "התראות מייל (SMTP)", val: h.smtp_configured ? "פעיל" : "אופציונלי (לא הוגדר)", ok: h.smtp_configured },
  ];
  el.innerHTML = rows
    .map(
      (r) => `
      <div class="health-pill">
        <span class="health-label">${escapeHtml(r.label)}</span>
        <span class="${r.ok ? "health-ok" : "health-pending"}">
          <span class="status-dot"></span>
          <span>${escapeHtml(r.val)}</span>
        </span>
      </div>`
    )
    .join("");
}

async function loadMeta() {
  const res = await fetch("/api/meta");
  const data = await safeJson(res);

  const fSel = $("furnitureType");
  fSel.innerHTML = data.furniture_types
    .map((f) => `<option value="${escapeHtml(f)}">${escapeHtml(f)}</option>`)
    .join("");

  const cSel = $("userCity");
  cSel.innerHTML = data.cities
    .map(
      (c) =>
        `<option value="${escapeHtml(c)}" ${c === "באר שבע" ? "selected" : ""}>${escapeHtml(c)}</option>`
    )
    .join("");

  state.systemHealth = data.system_health;
  renderSystemHealth(data.system_health);
  renderQuota(data.quota);
}

const dropzoneControllers = {};
let activeDropzoneInputId = null;

function unwrapImageUrl(rawUrl) {
  const s = String(rawUrl || "").trim();
  try {
    const u = new URL(s);
    if (u.hostname.includes("google.") && u.pathname.replace(/\/+$/, "") === "/imgres") {
      const inner = u.searchParams.get("imgurl");
      if (inner) return inner.trim();
    }
  } catch {
    // non-URL or data URI
  }
  return s;
}

function extractImageUrlFromTransfer(dt) {
  if (!dt) return "";
  const html = dt.getData("text/html") || "";
  if (html) {
    const m = html.match(/<img[^>]+src=["']([^"']+)["']/i);
    if (m && m[1]) return unwrapImageUrl(m[1].replace(/&amp;/g, "&"));
  }
  const uriList = dt.getData("text/uri-list") || "";
  if (uriList) {
    const first = uriList
      .split(/\r?\n/)
      .map((s) => s.trim())
      .find((s) => s && !s.startsWith("#"));
    if (first) return unwrapImageUrl(first);
  }
  const plain = (dt.getData("text/plain") || "").trim();
  if (/^(https?:\/\/|data:image\/)/i.test(plain)) return unwrapImageUrl(plain);
  return "";
}

async function imageUrlToFile(rawUrl, fallbackName = "pasted_image.jpg") {
  const url = unwrapImageUrl(rawUrl);
  if (!url) throw new Error("לא נמצאה תמונה להדבקה.");

  if (/^data:image\/svg/i.test(url)) {
    throw new Error("פורמט SVG אינו נתמך – נסו לבחור או להעתיק תמונת JPG / PNG / WebP.");
  }

  if (/^data:image\//i.test(url)) {
    const resp = await fetch(url);
    const blob = await resp.blob();
    const ext = (blob.type.split("/")[1] || "png").replace(/[^a-z0-9]/gi, "") || "png";
    return new File([blob], `pasted.${ext}`, { type: blob.type || "image/png" });
  }

  if (/^https?:\/\//i.test(url)) {
    // Same-origin image dragged from our own page -> fetch directly without server proxy
    try {
      const parsed = new URL(url);
      if (parsed.origin === window.location.origin) {
        const direct = await fetch(url);
        if (direct.ok) {
          const blob = await direct.blob();
          if (blob.type && blob.type.startsWith("image/") && !blob.type.includes("svg")) {
            return new File([blob], fallbackName, { type: blob.type });
          }
        }
      }
    } catch {
      // fall through to server proxy
    }

    const resp = await apiFetch("/api/fetch-image-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    if (!resp.ok) {
      let detail = "לא הצלחנו לטעון את התמונה – נסו 'העתק תמונה' והדבקה (Ctrl+V).";
      try {
        const errJson = await resp.json();
        if (errJson.detail) detail = errJson.detail;
      } catch {
        // keep default Hebrew message
      }
      throw new Error(detail);
    }
    const blob = await resp.blob();
    return new File([blob], fallbackName, { type: blob.type || "image/jpeg" });
  }

  throw new Error("הקישור אינו תמונה תקינה – נסו להעתיק את התמונה עצמה ולהדביק.");
}

function setupImagePreview(inputId, wrapId, zoneId) {
  const input = $(inputId);
  const wrap = $(wrapId);
  const zone = $(zoneId);
  const initialEmptyHtml = wrap.innerHTML;
  let currentBlobUrl = null;
  let fetchSeq = 0;

  function revokePrev() {
    if (currentBlobUrl) {
      URL.revokeObjectURL(currentBlobUrl);
      currentBlobUrl = null;
    }
  }

  function clearFile() {
    fetchSeq += 1;
    revokePrev();
    input.value = "";
    try {
      input.files = new DataTransfer().files;
    } catch {
      // ignore
    }
    wrap.innerHTML = initialEmptyHtml;
    zone.classList.remove("has-file", "missing-error", "drag-over");
  }

  function setInputFile(file) {
    if (!file) return;
    const hasImgMime = Boolean(file.type && file.type.startsWith("image/"));
    const hasImgExt = /\.(jpe?g|png|webp|heic|heif)$/i.test(file.name || "");
    if (!hasImgMime && !hasImgExt) {
      showToast("ניתן להעלות קובץ תמונה בלבד (JPG, PNG או WebP).", "error");
      return;
    }
    if (file.type.toLowerCase().includes("svg")) {
      showToast("פורמט SVG אינו נתמך – נסו לבחור או להעתיק תמונת JPG / PNG / WebP.", "error");
      return;
    }
    if (file.size > 15 * 1024 * 1024) {
      showToast("גודל התמונה חורג מ-15MB. אנא בחר תמונה קטנה יותר.", "error");
      return;
    }
    fetchSeq += 1;
    try {
      const dt = new DataTransfer();
      dt.items.add(file);
      input.files = dt.files;
    } catch {
      // Fallback if already assigned by file picker
    }
    revokePrev();
    currentBlobUrl = URL.createObjectURL(file);
    wrap.innerHTML = `<img src="${currentBlobUrl}" alt="תצוגה מקדימה">`;
    zone.classList.add("has-file");
    zone.classList.remove("missing-error");
  }

  async function applyFromUrl(rawUrl) {
    const seq = ++fetchSeq;
    zone.classList.add("drag-over");
    try {
      showToast("טוען תמונה...");
      const file = await imageUrlToFile(rawUrl, `${inputId}.jpg`);
      if (seq !== fetchSeq) return; // Ignore stale response if user dropped/cleared newer image
      setInputFile(file);
      showToast("התמונה נטענה בהצלחה!", "ok");
    } catch (err) {
      if (seq === fetchSeq) {
        showToast(err.message || "לא הצלחנו לטעון את התמונה.", "error");
      }
    } finally {
      if (seq === fetchSeq) zone.classList.remove("drag-over");
    }
  }

  dropzoneControllers[inputId] = { setInputFile, applyFromUrl, clearFile, input, zone };

  input.addEventListener("change", (e) => setInputFile(e.target.files?.[0]));

  zone.addEventListener("mouseenter", () => {
    activeDropzoneInputId = inputId;
  });
  zone.addEventListener("focus", () => {
    activeDropzoneInputId = inputId;
  });

  zone.addEventListener("dragover", (e) => {
    e.preventDefault();
    zone.classList.add("drag-over");
  });
  zone.addEventListener("dragleave", () => zone.classList.remove("drag-over"));
  zone.addEventListener("drop", async (e) => {
    e.preventDefault();
    zone.classList.remove("drag-over");
    const file = e.dataTransfer?.files?.[0];
    if (file) {
      setInputFile(file);
      return;
    }
    const droppedUrl = extractImageUrlFromTransfer(e.dataTransfer);
    if (droppedUrl) {
      await applyFromUrl(droppedUrl);
      return;
    }
    showToast("לא זוהתה תמונה בגרירה – נסו 'העתק תמונה' והדבקה (Ctrl+V).", "error");
  });
}

window.clearDropzone = function (event, inputId) {
  if (event) {
    event.preventDefault();
    event.stopPropagation();
  }
  const ctrl = dropzoneControllers[inputId];
  if (ctrl) ctrl.clearFile();
};

window.pasteIntoDropzone = async function (event, inputId) {
  if (event) {
    event.preventDefault();
    event.stopPropagation();
  }
  activeDropzoneInputId = inputId;
  const ctrl = dropzoneControllers[inputId];
  if (!ctrl) return;

  if (!navigator.clipboard) {
    showToast("לחצו Ctrl+V כדי להדביק תמונה ישירות לתיבה.", "ok");
    ctrl.zone.focus();
    return;
  }

  try {
    if (navigator.clipboard.read) {
      const items = await navigator.clipboard.read();
      for (const item of items) {
        const imgType = item.types.find((t) => t.startsWith("image/"));
        if (imgType) {
          const blob = await item.getType(imgType);
          const ext = (imgType.split("/")[1] || "png").replace(/[^a-z0-9]/gi, "") || "png";
          const file = new File([blob], `${inputId}_paste.${ext}`, { type: imgType });
          ctrl.setInputFile(file);
          showToast("התמונה הודבקה בהצלחה!", "ok");
          return;
        }
      }
    }
    if (navigator.clipboard.readText) {
      const txt = (await navigator.clipboard.readText()).trim();
      if (/^(https?:\/\/|data:image\/)/i.test(txt)) {
        await ctrl.applyFromUrl(txt);
        return;
      }
    }
    showToast("אין כרגע תמונה בלוח – העתיקו תמונה (העתק תמונה / צילום מסך) ולחצו שוב או Ctrl+V.", "error");
  } catch {
    ctrl.zone.focus();
    showToast("לחצו Ctrl+V כדי להדביק את התמונה שהעתקתם.", "ok");
  }
};

document.addEventListener("paste", async (e) => {
  if (state.activeTab !== "search") return;
  const tag = (document.activeElement?.tagName || "").toUpperCase();
  if (tag === "INPUT" && document.activeElement?.type !== "file") return;
  if (tag === "TEXTAREA") return;

  const cd = e.clipboardData;
  if (!cd) return;

  // Pick hovered/focused dropzone, or otherwise the first empty dropzone (inspiration -> room)
  let targetId = activeDropzoneInputId;
  if (!targetId || !dropzoneControllers[targetId]) {
    targetId = !$("inspirationImage")?.files?.length
      ? "inspirationImage"
      : !$("roomImage")?.files?.length
        ? "roomImage"
        : "inspirationImage";
  }
  const ctrl = dropzoneControllers[targetId];
  if (!ctrl) return;

  const items = Array.from(cd.items || []);
  const imgItem = items.find((it) => it.kind === "file" && it.type.startsWith("image/"));
  if (imgItem) {
    e.preventDefault();
    const rawFile = imgItem.getAsFile();
    if (rawFile) {
      const ext = (rawFile.type.split("/")[1] || "png").replace(/[^a-z0-9]/gi, "") || "png";
      const named = new File([rawFile], `${targetId}_paste.${ext}`, { type: rawFile.type });
      ctrl.setInputFile(named);
      showToast("התמונה הודבקה בהצלחה!", "ok");
    }
    return;
  }

  const pastedUrl = extractImageUrlFromTransfer(cd);
  if (pastedUrl) {
    e.preventDefault();
    await ctrl.applyFromUrl(pastedUrl);
  }
});

async function loadSearches() {
  const res = await apiFetch("/api/searches");
  const rows = await safeJson(res);
  state.searches = rows;

  const filterSel = $("filterSearchId");
  const prevVal = filterSel.value;
  const filterRows = rows.filter((s) => s.items_count > 0 || s.status === "Active");
  filterSel.innerHTML =
    `<option value="">כל הבקשות</option>` +
    filterRows
      .map(
        (s) =>
          `<option value="${s.id}">#${s.id} – ${escapeHtml(s.furniture_type)} (${escapeHtml(s.city)}) [${s.items_count}]</option>`
      )
      .join("");
  if (prevVal && filterRows.some((s) => String(s.id) === String(prevVal))) {
    filterSel.value = prevVal;
  } else {
    filterSel.value = "";
  }

  const list = $("searchesList");
  const activeRows = rows.filter((s) => s.status === "Active");
  if (!activeRows.length) {
    list.innerHTML = `<div class="empty-state" style="margin-top:16px;">אין כרגע מעקבים יומיים פעילים. מלאו את הטופס למעלה כדי להתחיל מעקב יומי ב-20:00.</div>`;
    return;
  }

  list.innerHTML = activeRows
    .map((s) => {
      return `
        <div class="search-row">
          <div>
            <span class="search-row-title">#${s.id} – ${escapeHtml(s.furniture_type)} ב-${escapeHtml(s.city)}</span>
            <span class="status-chip chip-active">מעקב יומי פעיל</span>
            <div class="section-sub-sm" style="margin-top:4px;">
              נמצאו <strong class="num">${s.items_count}</strong> פריטים מתאימים · נפתח: <span class="num" dir="ltr">${escapeHtml(formatHeDate(s.created_at))}</span>
              ${s.last_run_at ? ` · בדיקה אחרונה: <span class="num" dir="ltr">${escapeHtml(formatHeDate(s.last_run_at))}</span>` : ""}
            </div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn btn-soft btn-sm" onclick="openSearchCatalog(${s.id})">צפה בגלריה</button>
            <button class="btn btn-soft btn-sm" id="dailyBtn-${s.id}" onclick="runDailyNow(${s.id})">בדוק שוב עכשיו</button>
            <button class="btn btn-danger-soft btn-sm" onclick="closeSearchWatch(${s.id})">מצאתי – עצור מעקב</button>
          </div>
        </div>
      `;
    })
    .join("");
}

window.openSearchCatalog = function (searchId) {
  $("filterSearchId").value = String(searchId);
  switchTab("catalog");
};

window.closeSearchWatch = async function (searchId) {
  try {
    await apiFetch(`/api/searches/${searchId}/close`, { method: "POST" });
    showToast(`המעקב היומי עבור בקשה #${searchId} נעצר.`);
    await loadSearches();
    if (state.activeTab === "audit") await loadAuditAndQuarantine();
  } catch (err) {
    showToast(friendlyErrorMessage(err, "לא הצלחנו לעצור את המעקב כרגע – נסו שוב."), "error");
  }
};

window.runDailyNow = async function (searchId) {
  if (state.dailyInFlight.has(searchId)) return;
  state.dailyInFlight.add(searchId);
  const btn = $(`dailyBtn-${searchId}`);
  if (btn) {
    btn.disabled = true;
    btn.textContent = "בודק...";
  }
  showToast("בודק אם עלו מודעות חדשות...");
  try {
    const res = await apiFetch(`/api/searches/${searchId}/run-daily`, { method: "POST" });
    const data = await safeJson(res);
    if (data.ok) {
      const approved = Number(data.daily_run?.items_approved || 0);
      if (data.make_dispatched) {
        showToast(
          approved > 0
            ? `נמצאו ${approved} פריטים חדשים בלמסירה! סריקת אגורה ממשיכה ברקע ותתעדכן אוטומטית.`
            : "למסירה נבדקה – סריקת אגורה (Make) רצה כרגע ברקע ותעדכן את הגלריה אוטומטית."
        );
        // Refresh automatically after Make's Agora callback lands (~16s and ~32s)
        setTimeout(() => {
          loadSearches().then(() => loadCatalog()).catch(() => {});
        }, 16000);
        setTimeout(() => {
          loadSearches().then(() => loadCatalog()).catch(() => {});
        }, 32000);
      } else {
        showToast(
          approved > 0
            ? `נמצאו ${approved} פריטים חדשים!`
            : "נבדק – לא עלו כרגע מודעות חדשות."
        );
      }
    } else {
      showToast(data.message || "החיפוש סגור.", "error");
    }
    await loadSearches();
    await loadCatalog();
  } catch (err) {
    showToast(friendlyErrorMessage(err, "לא הצלחנו לבדוק כרגע – נסו שוב."), "error");
  } finally {
    state.dailyInFlight.delete(searchId);
    if (btn) {
      btn.disabled = false;
      btn.textContent = "בדוק שוב עכשיו";
    }
  }
};

let catalogReqSeq = 0;

async function loadCatalog() {
  const reqSeq = ++catalogReqSeq;
  const params = new URLSearchParams();
  const sid = $("filterSearchId").value;
  const site = $("filterSite").value;
  const maxDist = $("filterMaxDistance").value;
  const sortBy = $("sortBy").value;

  if (sid) params.set("search_id", sid);
  if (site && site !== "הכול") params.set("site", site);
  if (Number(maxDist) < 400) params.set("max_distance_km", maxDist);
  params.set("sort_by", sortBy);

  const res = await apiFetch(`/api/catalog?${params.toString()}`);
  const items = await safeJson(res);
  if (reqSeq !== catalogReqSeq) return; // Discard stale out-of-order response
  state.catalog = items;
  updateFavoritesCounter();
  renderCatalogGrid();
}

function renderCatalogGrid() {
  const sid = $("filterSearchId").value;
  const maxDist = $("filterMaxDistance").value;
  let items = state.catalog || [];

  if (state.quickFilter === "favorites") {
    items = items.filter((it) => state.favorites.has(Number(it.id)));
  } else if (state.quickFilter === "like_new") {
    items = items.filter((it) => (it.item_condition || "").trim() === "כמו חדש");
  } else if (state.quickFilter === "verified_dims") {
    items = items.filter((it) => {
      const d = String(it.dimensions_text || "").trim();
      return Boolean(d) && !d.includes("הערכה") && !d.startsWith("~");
    });
  }

  $("catalogCountBadge").textContent = items.length;
  moveTabIndicator();

  const grid = $("catalogGrid");
  if (!items.length) {
    if (state.catalog.length > 0 && state.quickFilter !== "all") {
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">
        <strong>אין כרגע פריטים התואמים לסינון המהיר שנבחר.</strong>
        <div style="margin-top:16px;"><button class="btn btn-soft btn-sm" onclick="setQuickFilter('all')">הצג את כל ${state.catalog.length} הפריטים</button></div>
      </div>`;
      return;
    }
    const isWaitingForMake =
      state.pendingMakeSearchId && (!sid || String(sid) === String(state.pendingMakeSearchId));
    const isWaitingForLocal =
      state.pendingLocalSearchId && (!sid || String(sid) === String(state.pendingLocalSearchId));
    if (isWaitingForMake || isWaitingForLocal) {
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">
        <strong>מחפש כרגע מודעות מתאימות באגורה ולמסירה...</strong>
        <p class="section-sub-sm" style="margin-top:8px;">
          התוצאות יופיעו כאן אוטומטית מיד עם סיום הסריקה – אפשר גם לעבור לאפליקציה אחרת ולחזור.
        </p>
      </div>`;
      return;
    }
    if (!state.searches.length) {
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">
        <strong>הגלריה שלך עדיין ריקה.</strong>
        <p class="section-sub-sm" style="margin-top:8px;">
          צרו חיפוש ראשון עם תמונת השראה וצילום של החדר כדי לגלות רהיטים מתאימים ולהדמות אותם בבית.
        </p>
        <div style="margin-top:16px;">
          <button class="btn btn-terracotta btn-sm" onclick="goStartSearch(event)">התחל חיפוש חדש</button>
        </div>
      </div>`;
      return;
    }
    const selectedSearch = sid ? state.searches.find((s) => String(s.id) === String(sid)) : null;
    const isZeroInSearch = selectedSearch && Number(selectedSearch.items_count) === 0;
    const distNote = Number(maxDist) >= 400 ? "כל הארץ" : `עד ${escapeHtml(maxDist)} ק"מ`;
    grid.innerHTML = isZeroInSearch
      ? `<div class="empty-state" style="grid-column:1/-1;">
           <strong>לא נמצאו כרגע מודעות מתאימות ל-${escapeHtml(selectedSearch.furniture_type)}.</strong>
           <p class="section-sub-sm" style="margin-top:8px;">
             מודעות לא רלוונטיות סוננו אוטומטית. הבקשה נשארת במעקב יומי ב-20:00 ותתעדכן מיד כשתעלה מודעה מתאימה.
           </p>
           <div style="margin-top:16px;display:flex;gap:10px;justify-content:center;flex-wrap:wrap;">
             <button class="btn btn-soft btn-sm" onclick="resetCatalogFilters()">הצג את כל הבקשות</button>
           </div>
         </div>`
      : `<div class="empty-state" style="grid-column:1/-1;">
           <strong>הסינון הנוכחי (${distNote}) מסתיר תוצאות קיימות.</strong>
           <div style="margin-top:16px;"><button class="btn btn-terracotta btn-sm" onclick="resetCatalogFilters()">איפוס סינון והצגת כל התוצאות</button></div>
         </div>`;
    return;
  }

  grid.innerHTML = items.map((item, idx) => renderItemCard(item, idx)).join("");
}

function scoreColorClass(score) {
  if (score >= 75) return "score-high";
  if (score >= 55) return "score-mid";
  return "score-low";
}

window.toggleCardMode = function (event, itemId, mode) {
  event.stopPropagation();
  const item = state.catalog.find((x) => x.id === itemId);
  if (!item) return;
  state.cardViewMode[itemId] = mode;
  const img = $(`img-${itemId}`);
  if (img) {
    img.src = mode === "staged" && item.staged_image_path ? item.staged_image_path : item.image_url;
  }
  const card = $(`card-${itemId}`);
  if (card) {
    card.querySelectorAll(".card-mode-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mode === mode);
    });
  }
};

function formatDimsChip(dimsText) {
  const s = String(dimsText || "").trim();
  if (!s) return "";
  const isEst = s.includes("הערכה") || s.startsWith("~");
  const clean = s.replace(/\(?\s*הערכה(?:\s+חזותית)?\s*\)?/g, "").trim();
  if (isEst) {
    return `<span class="chip chip-spec chip-spec-est" title="מידות משוערות חזותית מתוך צילום המודעה – לא צוינו במפורש על ידי המוכר">מידות משוערות: ${escapeHtml(clean)}</span>`;
  }
  return `<span class="chip chip-spec">מידות: ${escapeHtml(s)}</span>`;
}

function renderItemCard(item, idx = 0) {
  const hasStaged = Boolean(item.staged_image_path);
  const mode = state.cardViewMode[item.id] || (hasStaged ? "staged" : "original");
  const shownImg = mode === "staged" && hasStaged ? item.staged_image_path : item.image_url;

  return `
    <article class="item-card" id="card-${item.id}" style="--card-idx:${Math.min(idx, 10)}">
      <div class="item-img-wrap" id="imgWrap-${item.id}" onclick="openItemModal(${item.id})" title="לחץ להשוואה ופירוט ציון">
        <img src="${escapeHtml(shownImg)}" alt="${escapeHtml(item.title)}" id="img-${item.id}" onerror="handleImgError(this)">
        <span class="source-badge">${escapeHtml(item.source_site)}</span>
        <span class="score-badge num ${scoreColorClass(item.fit_score)}" dir="ltr" title="${item.has_inspiration === false ? "ציון איכות מודעה" : "ציון התאמה לתמונת ההשראה"}">${item.fit_score}/100</span>
        ${
          hasStaged
            ? `<div class="card-mode-toggle" onclick="event.stopPropagation()">
                 <button type="button" class="card-mode-btn ${mode === "staged" ? "active" : ""}" data-mode="staged" onclick="toggleCardMode(event, ${item.id}, 'staged')">הדמיה בחדר</button>
                 <button type="button" class="card-mode-btn ${mode === "original" ? "active" : ""}" data-mode="original" onclick="toggleCardMode(event, ${item.id}, 'original')">מודעה</button>
               </div>`
            : ""
        }
      </div>

      <div class="item-body">
        <div class="item-title-row">
          <h3 class="item-title">${escapeHtml(item.title)}</h3>
          <button type="button" class="fav-btn ${state.favorites.has(Number(item.id)) ? "is-fav" : ""}" id="favBtn-${item.id}" onclick="toggleFavorite(event, ${item.id})" aria-label="שמור למועדפים" aria-pressed="${state.favorites.has(Number(item.id)) ? "true" : "false"}" title="שמור למועדפים">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="${state.favorites.has(Number(item.id)) ? "currentColor" : "none"}" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/>
            </svg>
          </button>
        </div>
        <div class="meta-list">
          <span class="chip">${escapeHtml(item.city)} · ${item.distance_km} ק"מ</span>
          <span class="chip">מצב: ${escapeHtml(item.item_condition)}</span>
          <span class="chip">גודל: ${escapeHtml(item.size_class)}</span>
          ${formatDimsChip(item.dimensions_text)}
          ${item.pickup_details ? `<span class="chip chip-spec">${escapeHtml(item.pickup_details)}</span>` : ""}
        </div>
        <p class="item-desc">${escapeHtml(item.short_summary_he || item.description || "")}</p>

        <div class="item-actions">
          <button class="btn btn-terracotta" id="stageBtn-${item.id}" onclick="${hasStaged ? `viewStagedItem(${item.id})` : `stageItem(${item.id})`}">
            ${hasStaged ? "צפה בהדמיה בחדר שלך" : "הצג לי הדמיה של המוצר בחדר שלי"}
          </button>

          <div class="item-actions-row">
            <button class="btn btn-soft btn-sm" onclick="openItemModal(${item.id})">
              השוואה וציון
            </button>
            <a class="btn btn-soft btn-sm" href="${safeHref(item.listing_url)}" target="_blank" rel="noopener">
              למודעה המקורית
            </a>
          </div>

          <div class="stage-feedback" id="stageMsg-${item.id}"></div>
        </div>
      </div>
    </article>
  `;
}

function updateCompareSlider(percent) {
  const clamped = Math.max(0, Math.min(100, Number(percent)));
  const clip = $("compareBeforeClip");
  const handle = $("compareHandle");
  if (clip) clip.style.clipPath = `inset(0 0 0 ${clamped}%)`;
  if (handle) handle.style.left = `${clamped}%`;
}

function setModalCompareView(mode) {
  const isSlider = mode === "slider";
  $("compareSliderWrap").classList.toggle("hidden", !isSlider);
  $("modalSideImages").classList.toggle("hidden", isSlider);
  $("btnViewSlider").classList.toggle("active", isSlider);
  $("btnViewSide").classList.toggle("active", !isSlider);
}

window.openItemModal = function (itemId) {
  const item = state.catalog.find((x) => x.id === itemId);
  if (!item) return;
  state.activeModalItemId = itemId;

  $("modalTitle").textContent = item.title;
  $("modalSubtitle").textContent = `${item.source_site} · ${item.city} (${item.distance_km} ק"מ)`;
  $("modalOrigImg").src = item.image_url;

  const hasStaged = Boolean(item.staged_image_path);
  $("modalRightLabel").textContent = hasStaged ? "הדמיה בחדר שלך" : "תמונת החדר שלך";
  $("modalStagedImg").src = hasStaged ? item.staged_image_path : item.room_image_path;
  $("modalOrigLink").href = /^https?:\/\//i.test(String(item.listing_url || "").trim())
    ? item.listing_url.trim()
    : "#";
  const hintInput = $("modalPlacementHint");
  if (hintInput) hintInput.value = "";
  const hintBtn = $("modalRestageHintBtn");
  if (hintBtn) {
    hintBtn.disabled = state.stagingInFlight.has(itemId);
    hintBtn.textContent = state.stagingInFlight.has(itemId) ? "מעבד..." : "הנח במיקום הזה";
  }
  const mStageBtn = $("modalStageBtn");
  const isThisStaging = state.stagingInFlight.has(itemId);
  mStageBtn.dataset.mode = hasStaged ? "download" : "stage";
  mStageBtn.disabled = isThisStaging && !hasStaged;
  mStageBtn.textContent = hasStaged
    ? "הורד תמונת הדמיה"
    : isThisStaging
      ? "מכין הדמיה בחדר שלך..."
      : "הצג לי הדמיה של המוצר בחדר שלי";

  if (hasStaged) {
    $("modalViewSwitch").classList.remove("hidden");
    const beforeImg = $("compareBeforeImg");
    const afterImg = $("compareAfterImg");
    const stageEl = $("compareStage");
    if (stageEl) stageEl.style.aspectRatio = "16 / 10";
    const applyStageRatio = () => {
      if (stageEl && beforeImg.naturalWidth && beforeImg.naturalHeight) {
        const ratio = Math.max(0.75, Math.min(1.75, beforeImg.naturalWidth / beforeImg.naturalHeight));
        stageEl.style.aspectRatio = `${ratio.toFixed(3)}`;
      }
    };
    beforeImg.onload = applyStageRatio;
    beforeImg.src = item.room_image_path;
    if (beforeImg.complete && beforeImg.naturalWidth) applyStageRatio();
    afterImg.src = item.staged_image_path;
    $("compareRange").value = "50";
    updateCompareSlider(50);
    setModalCompareView("slider");
  } else {
    $("modalViewSwitch").classList.add("hidden");
    $("compareSliderWrap").classList.add("hidden");
    $("modalSideImages").classList.remove("hidden");
  }

  const specChips = [];
  if (item.dimensions_text) specChips.push(formatDimsChip(item.dimensions_text));
  if (item.pickup_details) specChips.push(`<span class="chip chip-spec">${escapeHtml(item.pickup_details)}</span>`);
  if (item.item_condition && item.item_condition !== "לא צוין") specChips.push(`<span class="chip">מצב: ${escapeHtml(item.item_condition)}</span>`);
  if (item.size_class) specChips.push(`<span class="chip">גודל: ${escapeHtml(item.size_class)}</span>`);
  const specDesc = (item.short_summary_he || item.description || "").trim();
  const specsBox = $("modalSpecsBox");
  if (specsBox) {
    if (specChips.length || specDesc) {
      $("modalSpecsChips").innerHTML = specChips.join("");
      $("modalSpecsDesc").textContent = specDesc;
      specsBox.classList.remove("hidden");
    } else {
      specsBox.classList.add("hidden");
    }
  }

  const sb = item.score_breakdown || { mode: "visual", color_pts: 0, shape_pts: 0, material_pts: 0, image_pts: 0, total: item.fit_score };
  $("modalTotalScore").textContent = `${item.fit_score} / 100`;

  const isGeneralMode = sb.mode === "general" || item.has_inspiration === false;
  const scoreHeading = $("modalScoreHeading");
  if (scoreHeading) {
    scoreHeading.textContent = isGeneralMode
      ? "פירוט איכות המודעה (חיפוש כללי ללא השראה)"
      : "פירוט ההתאמה לתמונת ההשראה";
  }

  const metrics = isGeneralMode
    ? [
        { name: "מצב הפריט כפי שצוין במודעה", pts: sb.condition_pts ?? 25, max: 45 },
        { name: "תמונה אמיתית וברורה של הפריט", pts: sb.image_pts ?? 30, max: 30 },
        { name: "פירוט מידות (רוחב / עומק / גובה)", pts: sb.specs_pts ?? 0, max: 15 },
        { name: "פירוט ותיאור המודעה", pts: sb.detail_pts ?? 0, max: 10 },
      ]
    : [
        { name: "התאמת צבע וגוון לתמונת ההשראה", pts: sb.color_pts ?? 0, max: 35 },
        { name: "התאמת צורה ופרופורציות", pts: sb.shape_pts ?? 0, max: 35 },
        { name: "התאמת חומר וסגנון עיצובי", pts: sb.material_pts ?? 0, max: 25 },
        { name: "איכות ותקינות התמונה", pts: sb.image_pts ?? 0, max: 5 },
      ];

  $("modalDssBars").innerHTML = metrics
    .map(
      (m) => `
      <div class="dss-metric">
        <div class="dss-metric-row"><span>${m.name}</span><strong class="num" dir="ltr">${m.pts}/${m.max}</strong></div>
        <div class="dss-track"><div class="dss-fill" data-target="${Math.round((m.pts / m.max) * 100)}" style="width:0%"></div></div>
      </div>`
    )
    .join("");

  $("itemModal").classList.remove("hidden");
  document.body.style.overflow = "hidden";
  requestAnimationFrame(() => {
    document.querySelectorAll("#modalDssBars .dss-fill").forEach((bar) => {
      bar.style.width = `${bar.dataset.target}%`;
    });
  });
};

function closeModal() {
  $("itemModal").classList.add("hidden");
  document.body.style.overflow = "";
}

window.viewStagedItem = function (itemId) {
  const item = state.catalog.find((x) => x.id === itemId);
  if (!item || !item.staged_image_path) {
    stageItem(itemId);
    return;
  }
  state.cardViewMode[itemId] = "staged";
  const img = $(`img-${itemId}`);
  if (img) img.src = item.staged_image_path;
  const card = $(`card-${itemId}`);
  if (card) {
    card.querySelectorAll(".card-mode-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === "staged");
    });
  }
  openItemModal(itemId);

  // Quietly verify/log deterministic Cache Hit once per session without flickering UI
  if (!state.cachePinged.has(itemId)) {
    state.cachePinged.add(itemId);
    apiFetch("/api/stage-item", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ item_id: itemId }),
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d && d.quota) renderQuota(d.quota);
      })
      .catch(() => {
        // Non-blocking background telemetry check
      });
  }
};

window.stageItem = async function (itemId, placementHint = "") {
  if (state.stagingInFlight.has(itemId)) return;
  state.stagingInFlight.add(itemId);
  const cleanHint = String(placementHint || "").trim().slice(0, 140);

  const btn = $(`stageBtn-${itemId}`);
  const msg = $(`stageMsg-${itemId}`);
  const imgWrap = $(`imgWrap-${itemId}`);
  const getActiveModalBtn = () =>
    state.activeModalItemId === itemId && !$("itemModal").classList.contains("hidden")
      ? $("modalStageBtn")
      : null;

  if (btn) {
    btn.disabled = true;
    btn.textContent = "מכין הדמיה בחדר שלך...";
  }
  const initMBtn = getActiveModalBtn();
  if (initMBtn && initMBtn.dataset.mode !== "download") {
    initMBtn.disabled = true;
    initMBtn.textContent = "מכין הדמיה בחדר שלך...";
  }
  const initHintBtn = state.activeModalItemId === itemId ? $("modalRestageHintBtn") : null;
  if (initHintBtn) {
    initHintBtn.disabled = true;
    initHintBtn.textContent = "מעבד...";
  }
  if (imgWrap) imgWrap.classList.add("is-staging");
  if (msg) {
    msg.style.color = "#6a5f54";
    msg.textContent = "מעצב את הרהיט בתוך החדר שלך, רק כמה שניות...";
  }

  try {
    const reqBody = { item_id: itemId };
    if (cleanHint) reqBody.placement_hint = cleanHint;
    const res = await apiFetch("/api/stage-item", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(reqBody),
    });
    const data = await safeJson(res);
    if (data.quota) renderQuota(data.quota);

    if (!res.ok || !data.ok) {
      if (imgWrap) imgWrap.classList.remove("is-staging");
      if (msg) {
        msg.style.color = "#d70015";
        msg.textContent = data.error || "אירעה שגיאה בהפקת ההדמיה.";
      }
      showToast(data.error || "שגיאה בהפקת ההדמיה.", "error");
      if (btn) {
        const curItem = state.catalog.find((x) => x.id === itemId);
        btn.disabled = false;
        btn.textContent = curItem?.staged_image_path ? "צפה בהדמיה בחדר שלך" : "נסה שוב";
      }
      const errMBtn = getActiveModalBtn();
      if (errMBtn && errMBtn.dataset.mode !== "download") {
        errMBtn.disabled = false;
        errMBtn.textContent = "נסה שוב";
      }
      return;
    }

    const item = state.catalog.find((x) => x.id === itemId);
    if (item) {
      item.staged_image_path = data.staged_image_url;
      state.cardViewMode[itemId] = "staged";
      const cardEl = $(`card-${itemId}`);
      if (cardEl) cardEl.outerHTML = renderItemCard(item, 0);
      const newMsg = $(`stageMsg-${itemId}`);
      const feedbackText = data.cache_hit
        ? "ההדמיה השמורה שלך נטענה מיד."
        : "ההדמיה שלך מוכנה – לחצו על התמונה להשוואת לפני ואחרי.";
      if (newMsg) {
        newMsg.style.color = "#1d7f3c";
        newMsg.textContent = feedbackText;
      }
      showToast(feedbackText, "ok");
      if (state.activeModalItemId === itemId && !$("itemModal").classList.contains("hidden")) {
        openItemModal(itemId);
      }
    }
  } catch (err) {
    // On iOS/mobile app-switching, the server often finishes staging in the background (~10-18s)
    let recovered = false;
    const isNetErr = /load failed|failed to fetch|networkerror|network request failed|abort/i.test(
      String(err?.message || "")
    );
    if (isNetErr) {
      if (msg) {
        msg.style.color = "#6a5f54";
        msg.textContent = "בודק אם ההדמיה הושלמה ברקע...";
      }
      for (let check = 0; check < 6; check++) {
        await new Promise((r) => setTimeout(r, 3000));
        if (document.visibilityState === "hidden") {
          await new Promise((resolve) => {
            const onVis = () => {
              if (document.visibilityState === "visible") {
                document.removeEventListener("visibilitychange", onVis);
                resolve();
              }
            };
            document.addEventListener("visibilitychange", onVis);
            setTimeout(() => {
              document.removeEventListener("visibilitychange", onVis);
              resolve();
            }, 20000);
          });
        }
        try {
          await loadCatalog();
          const refreshed = state.catalog.find((x) => x.id === itemId);
          if (refreshed && refreshed.staged_image_path) {
            recovered = true;
            state.cardViewMode[itemId] = "staged";
            showToast("ההדמיה שלך מוכנה!", "ok");
            if (state.activeModalItemId === itemId && !$("itemModal").classList.contains("hidden")) {
              openItemModal(itemId);
            }
            break;
          }
        } catch {
          // keep trying quietly
        }
      }
    }
    if (!recovered) {
      const niceErr = friendlyErrorMessage(err, "החיבור לשרת נקטע זמנית – נסו שוב.");
      if (imgWrap) imgWrap.classList.remove("is-staging");
      if (msg) {
        msg.style.color = "#d70015";
        msg.textContent = niceErr;
      }
      showToast(niceErr, "error");
      if (btn) {
        const curItem = state.catalog.find((x) => x.id === itemId);
        btn.disabled = false;
        btn.textContent = curItem?.staged_image_path ? "צפה בהדמיה בחדר שלך" : "הצג לי הדמיה של המוצר בחדר שלי";
      }
      const catchMBtn = getActiveModalBtn();
      if (catchMBtn && catchMBtn.dataset.mode !== "download") {
        catchMBtn.disabled = false;
        catchMBtn.textContent = "הצג לי הדמיה של המוצר בחדר שלי";
      }
    }
  } finally {
    state.stagingInFlight.delete(itemId);
    const finMBtn = getActiveModalBtn();
    if (finMBtn) finMBtn.disabled = false;
    const finHintBtn = state.activeModalItemId === itemId ? $("modalRestageHintBtn") : null;
    if (finHintBtn) {
      finHintBtn.disabled = false;
      finHintBtn.textContent = "הנח במיקום הזה";
    }
    if (state.deferredCatalogRefresh && state.stagingInFlight.size === 0) {
      state.deferredCatalogRefresh = false;
      loadSearches().then(() => loadCatalog()).catch(() => {});
    }
  }
};

function statusPillClass(status) {
  const s = String(status || "").toUpperCase();
  if (s === "SUCCESS" || s === "DISPATCHED") return "log-success";
  if (s === "FAILED" || s === "ERROR") return "log-failed";
  if (s.includes("WARN") || s.includes("QUOTA")) return "log-warn";
  return "log-neutral";
}

async function loadAuditAndQuarantine() {
  const auditPanel = $("tab-audit");
  if (auditPanel) {
    auditPanel.querySelectorAll(".reveal").forEach((el) => el.classList.add("in-view"));
  }
  const logBody = $("auditLogBody");
  if (logBody && !logBody.children.length) {
    logBody.innerHTML = `<tr><td colspan="10" style="text-align:center;color:#6e6e73;">טוען את לוג ריצות הצינור...</td></tr>`;
  }
  let logs, quar, quota, meta;
  try {
    const noStore = { cache: "no-store" };
    const [logsRes, quarRes, quotaRes, metaRes] = await Promise.all([
      fetch("/api/logs", noStore),
      fetch("/api/quarantine", noStore),
      fetch("/api/quota-status", noStore),
      fetch("/api/meta", noStore),
    ]);
    [logs, quar, quota, meta] = await Promise.all([
      safeJson(logsRes),
      safeJson(quarRes),
      safeJson(quotaRes),
      safeJson(metaRes),
    ]);
  } catch (err) {
    showToast(err.message || "לא הצלחנו לטעון את נתוני הבקרה – לחצו 'רענן נתונים'.", "error");
    return;
  }

  renderSystemHealth(meta.system_health);
  renderQuota(quota);
  const qBadge = $("quarantineCountBadge");
  if (qBadge) qBadge.textContent = quar.length;
  $("kpiQuarantined").textContent = quar.length;
  moveTabIndicator();

  $("auditLogBody").innerHTML = logs.length
    ? logs
        .map(
          (l) => `
          <tr>
            <td class="num" dir="ltr">${escapeHtml(formatHeDate(l.created_at))}</td>
            <td class="num" dir="ltr">${escapeHtml(l.run_id)}</td>
            <td><strong>${escapeHtml(l.process_name)}</strong></td>
            <td>${escapeHtml(l.trigger_source)}</td>
            <td><span class="log-pill ${statusPillClass(l.status)}">${escapeHtml(l.status)}</span></td>
            <td>${escapeHtml(l.provider_used)} ${l.cache_hit ? "(Cache)" : ""}</td>
            <td class="num">${l.retries_used}</td>
            <td class="num">${l.items_in} / ${l.items_approved} / ${l.items_quarantined}</td>
            <td class="num">${l.duration_ms}</td>
            <td>${escapeHtml(l.details)}</td>
          </tr>`
        )
        .join("")
    : `<tr><td colspan="10" style="text-align:center;color:#6e6e73;">אין רשומות לוג עדיין.</td></tr>`;

  $("quarantineBody").innerHTML = quar.length
    ? quar
        .map(
          (q) => `
          <tr>
            <td class="num" dir="ltr">${escapeHtml(formatHeDate(q.created_at))}</td>
            <td><strong>${escapeHtml(q.process_name)}</strong></td>
            <td>${escapeHtml(q.source_site)}</td>
            <td>${escapeHtml(q.title)}</td>
            <td style="color:#d70015;font-weight:600;">${escapeHtml(q.rejection_reason)}</td>
            <td dir="ltr">${
              safeHref(q.listing_url) !== "#"
                ? `<a href="${safeHref(q.listing_url)}" target="_blank" rel="noopener" style="color:#a15236;font-weight:600;text-decoration:none;">קישור</a>`
                : "–"
            }</td>
          </tr>`
        )
        .join("")
    : `<tr><td colspan="6" style="text-align:center;color:#6e6e73;">אין חריגים שנחסמו עדיין.</td></tr>`;
}

const PENDING_SEARCH_STORAGE_KEY = "roomfit_pending_search_id";

function savePendingLocalSearch(searchId) {
  try {
    if (searchId) localStorage.setItem(PENDING_SEARCH_STORAGE_KEY, String(searchId));
    else localStorage.removeItem(PENDING_SEARCH_STORAGE_KEY);
  } catch {
    // ignore storage restrictions
  }
}

function getSavedPendingLocalSearch() {
  try {
    const raw = localStorage.getItem(PENDING_SEARCH_STORAGE_KEY);
    return raw ? Number(raw) : null;
  } catch {
    return null;
  }
}

function updateLiveScanBanner(visible, text = "") {
  const banner = $("liveScanBanner");
  const label = $("liveScanText");
  if (!banner) return;
  if (visible) {
    if (label && text) label.textContent = text;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }
}

function startLocalAsyncPolling(searchId) {
  if (state.localPollTimer) clearInterval(state.localPollTimer);
  state.pendingLocalSearchId = searchId;
  savePendingLocalSearch(searchId);

  const btn = $("submitSearchBtn");
  const msg = $("searchStatusMsg");
  if (btn) btn.disabled = true;
  if (msg) {
    msg.style.color = "#6a5f54";
    msg.textContent = "סורק את כל המודעות הרלוונטיות באגורה ולמסירה (אפשר גם לצאת מהאתר ולחזור – התוצאות יחכו כאן)...";
  }
  updateLiveScanBanner(true, "אוסף את כל המודעות הרלוונטיות מכל העמודים באגורה ולמסירה...");
  animateProgress(2);

  let attempts = 0;
  let polling = false;
  let lastSeenCount = 0;
  let switchedToGallery = false;

  const finishPolling = async (itemsCount) => {
    if (state.localPollTimer) {
      clearInterval(state.localPollTimer);
      state.localPollTimer = null;
    }
    state.pendingLocalSearchId = null;
    savePendingLocalSearch(null);
    updateLiveScanBanner(false);
    animateProgress(5);
    if (btn) btn.disabled = false;
    const doneMsg =
      itemsCount > 0
        ? `הסריקה המלאה הושלמה – נמצאו ${itemsCount} פריטים מתאימים!`
        : "לא נמצאו כרגע רהיטים מתאימים – נמשיך לחפש עבורך אוטומטית בכל ערב ב-20:00.";
    if (msg) {
      msg.style.color = "#1d7f3c";
      msg.textContent = doneMsg;
    }
    showToast(doneMsg, "ok");
    try {
      await loadSearches();
      $("filterSearchId").value = String(searchId);
      if (state.stagingInFlight.size === 0) {
        await loadCatalog();
      } else {
        state.deferredCatalogRefresh = true;
      }
      if (state.activeTab === "audit") await loadAuditAndQuarantine();
      if (state.activeTab === "search") {
        setTimeout(() => switchTab("catalog"), 450);
      }
    } catch {
      // ignore transient refresh error
    }
  };

  const pollOnce = async () => {
    if (polling || state.pendingLocalSearchId !== searchId) return;
    polling = true;
    attempts += 1;
    if (attempts === 2) animateProgress(3);
    if (attempts === 4) animateProgress(4);
    try {
      const res = await apiFetch(`/api/searches/${searchId}/status`);
      if (res.status === 404) {
        if (state.localPollTimer) clearInterval(state.localPollTimer);
        state.localPollTimer = null;
        state.pendingLocalSearchId = null;
        savePendingLocalSearch(null);
        updateLiveScanBanner(false);
        if (btn) btn.disabled = false;
        return;
      }
      const st = await safeJson(res);
      const countNow = Number(st.items_count || 0);
      const totalNow = Number(st.items_total || 0);
      const procNow = Number(st.items_processed || 0);

      if (st.scan_state === "done") {
        await finishPolling(countNow);
        return;
      }

      const liveText =
        totalNow > 0 && procNow >= totalNow
          ? `הושלמה סריקת למסירה (נמצאו ${countNow} פריטים) · משלים כרגע סריקת אגורה (Make)...`
          : totalNow > 0
            ? `סורק את כל המודעות הרלוונטיות · נבדקו ${procNow} מתוך ${totalNow} מודעות · נמצאו בינתיים ${countNow} פריטים מתאימים (מתעדכן בזמן אמת)`
            : "אוסף את כל המודעות הרלוונטיות מכל העמודים באגורה ולמסירה...";
      updateLiveScanBanner(true, liveText);
      if (msg) msg.textContent = liveText;

      if (countNow > lastSeenCount) {
        lastSeenCount = countNow;
        await loadSearches();
        $("filterSearchId").value = String(searchId);
        if (state.stagingInFlight.size === 0) {
          await loadCatalog();
        } else {
          state.deferredCatalogRefresh = true;
          $("catalogCountBadge").textContent = countNow;
        }
        if (!switchedToGallery && state.activeTab === "search") {
          switchedToGallery = true;
          showToast("נמצאו פריטים ראשונים – ממשיך לסרוק את שאר האתר ולהוסיף בזמן אמת!", "ok");
          switchTab("catalog");
        }
      }
    } catch {
      // Quietly retry on transient network/background hiccup
    } finally {
      polling = false;
    }
    if (attempts >= 140) {
      let realCount = lastSeenCount;
      try {
        const res = await apiFetch(`/api/searches/${searchId}/status`);
        if (res.ok) {
          const st = await safeJson(res);
          realCount = Number(st.items_count || lastSeenCount);
        }
      } catch {
        // keep lastSeenCount
      }
      await finishPolling(realCount);
    }
  };

  state.localPollTimer = setInterval(pollOnce, 1400);
  state._triggerLocalPollNow = pollOnce;
  pollOnce();
}

function startMakeResultPolling(searchId) {
  if (state.makePollTimer) clearInterval(state.makePollTimer);
  state.pendingMakeSearchId = searchId;
  let attempts = 0;
  state.makePollTimer = setInterval(async () => {
    attempts += 1;
    try {
      const res = await apiFetch(`/api/catalog?search_id=${searchId}`);
      const items = await res.json();
      if (Array.isArray(items) && items.length > 0) {
        clearInterval(state.makePollTimer);
        state.makePollTimer = null;
        state.pendingMakeSearchId = null;
        await loadSearches();
        await loadCatalog();
        await loadAuditAndQuarantine();
        showToast(`החיפוש הושלם – נמצאו ${items.length} פריטים מתאימים!`, "ok");
        return;
      }
    } catch {
      // keep polling quietly
    }
    if (attempts >= 15) {
      clearInterval(state.makePollTimer);
      state.makePollTimer = null;
      state.pendingMakeSearchId = null;
      await loadSearches();
      await loadCatalog();
    }
  }, 4000);
}

function animateProgress(activeIdx) {
  $("pipelineProgress").classList.remove("hidden");
  for (let i = 1; i <= 4; i++) {
    const el = $(`progStep${i}`);
    el.classList.remove("active", "done");
    if (i < activeIdx) el.classList.add("done");
    if (i === activeIdx) el.classList.add("active");
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  loadFavoritesFromStorage();
  initRevealObserver();

  const topbar = $("topbar");
  const heroMedia = $("heroParallax");
  window.addEventListener(
    "scroll",
    () => {
      const y = window.scrollY;
      topbar?.classList.toggle("scrolled", y > 12);
      if (heroMedia && y < 900) {
        heroMedia.style.transform = `translate3d(0, ${Math.round(y * 0.22)}px, 0)`;
      }
    },
    { passive: true }
  );

  window.addEventListener("resize", moveTabIndicator);
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(moveTabIndicator);
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  setupImagePreview("inspirationImage", "inspPreviewWrap", "inspDropzone");
  setupImagePreview("roomImage", "roomPreviewWrap", "roomDropzone");

  $("modalCloseBtn").addEventListener("click", closeModal);
  $("itemModal").addEventListener("click", (e) => {
    if (e.target.id === "itemModal") closeModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("itemModal").classList.contains("hidden")) closeModal();
  });

  $("modalStageBtn").addEventListener("click", async () => {
    if (!state.activeModalItemId) return;
    if ($("modalStageBtn").dataset.mode === "download") {
      const item = state.catalog.find((x) => x.id === state.activeModalItemId);
      if (item && item.staged_image_path) {
        const filename = `roomfit_item_${item.id}.png`;
        try {
          const resp = await fetch(item.staged_image_path);
          const blob = await resp.blob();
          const blobUrl = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = blobUrl;
          a.download = filename;
          document.body.appendChild(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(blobUrl), 2500);
        } catch {
          window.open(item.staged_image_path, "_blank", "noopener");
        }
      }
      return;
    }
    stageItem(state.activeModalItemId);
  });

  $("modalRestageHintBtn")?.addEventListener("click", () => {
    if (!state.activeModalItemId) return;
    const hint = ($("modalPlacementHint")?.value || "").trim();
    if (!hint) {
      showToast("כתבו קודם איפה תרצו להניח את הרהיט בחדר (למשל: ליד החלון השמאלי).", "error");
      $("modalPlacementHint")?.focus();
      return;
    }
    stageItem(state.activeModalItemId, hint);
  });

  $("modalPlacementHint")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      $("modalRestageHintBtn")?.click();
    }
  });

  $("compareRange").addEventListener("input", (e) => updateCompareSlider(e.target.value));
  $("btnViewSlider").addEventListener("click", () => setModalCompareView("slider"));
  $("btnViewSide").addEventListener("click", () => setModalCompareView("side"));

  let distDebounceTimer = null;
  $("filterMaxDistance").addEventListener("input", (e) => {
    const val = Number(e.target.value);
    $("distValLabel").textContent = val >= 400 ? "כל הארץ" : `${val} ק"מ`;
    if (distDebounceTimer) clearTimeout(distDebounceTimer);
    distDebounceTimer = setTimeout(() => loadCatalog(), 180);
  });
  ["filterSearchId", "filterSite", "sortBy"].forEach((id) => {
    $(id).addEventListener("change", loadCatalog);
  });

  window.resetCatalogFilters = function () {
    $("filterSearchId").value = "";
    $("filterSite").value = "הכול";
    $("filterMaxDistance").value = "400";
    $("distValLabel").textContent = "כל הארץ";
    $("sortBy").value = "fit_score";
    state.quickFilter = "all";
    document.querySelectorAll(".qfilter-pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.qfilter === "all");
    });
    loadCatalog();
  };

  $("resetFiltersBtn").addEventListener("click", window.resetCatalogFilters);
  $("refreshSearchesBtn").addEventListener("click", loadSearches);
  $("refreshCatalogBtn").addEventListener("click", loadCatalog);
  $("refreshAuditBtn").addEventListener("click", loadAuditAndQuarantine);

  $("exportCsvBtn").addEventListener("click", () => {
    const sid = $("filterSearchId").value;
    const qp = new URLSearchParams({ client_id: getClientId() });
    if (sid) qp.set("search_id", sid);
    window.location.href = `/api/export/catalog.csv?${qp.toString()}`;
  });

  $("clearGalleryBtn")?.addEventListener("click", async () => {
    const sid = $("filterSearchId").value;
    const promptMsg = sid
      ? `לנקות מהגלריה את כל הפריטים וההדמיות של בקשה #${sid}?`
      : "לנקות את כל הפריטים וההדמיות מהגלריה שלך? פעולה זו תרוקן את הגלריה.";
    if (!window.confirm(promptMsg)) return;
    const btn = $("clearGalleryBtn");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "מנקה...";
    }
    try {
      const qs = sid ? `?search_id=${encodeURIComponent(sid)}` : "";
      const res = await apiFetch(`/api/catalog/clear${qs}`, { method: "POST" });
      const data = await safeJson(res);
      if (sid) {
        $("filterSearchId").value = "";
      } else {
        state.favorites = new Set();
        try {
          localStorage.removeItem(FAVORITES_STORAGE_KEY);
        } catch {
          // ignore storage errors
        }
      }
      await loadSearches();
      await loadCatalog();
      if (state.activeTab === "audit") await loadAuditAndQuarantine();
      showToast(
        data.deleted_count > 0
          ? `הגלריה נוקתה (${data.deleted_count} פריטים הוסרו).`
          : "הגלריה כבר הייתה ריקה."
      );
    } catch (err) {
      showToast(friendlyErrorMessage(err, "לא הצלחנו לנקות את הגלריה כרגע – נסו שוב."), "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "ניקוי גלריה";
      }
    }
  });

  $("searchForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const inspFile = $("inspirationImage").files?.[0];
    const roomFile = $("roomImage").files?.[0];
    $("inspDropzone").classList.remove("missing-error");
    $("roomDropzone").classList.toggle("missing-error", !roomFile);
    if (!roomFile) {
      showToast("יש להעלות צילום של החדר האמיתי בבית כדי שנוכל להציג בו את הרהיט.", "error");
      $("roomDropzone").scrollIntoView({ behavior: "smooth", block: "center" });
      return;
    }
    const btn = $("submitSearchBtn");
    const msg = $("searchStatusMsg");
    btn.disabled = true;
    msg.style.color = "#6a5f54";
    msg.textContent = "מחפש עבורך את הרהיטים הכי מתאימים...";

    animateProgress(1);
    const t1 = setTimeout(() => animateProgress(2), 1800);
    const t2 = setTimeout(() => animateProgress(3), 4500);

    try {
      const fd = new FormData(e.target);
      fd.set("async_mode", "true");
      const readyRoom = await compressImageForUpload(roomFile);
      fd.set("room_image", readyRoom, readyRoom.name || "room.jpg");
      if (inspFile) {
        const readyInsp = await compressImageForUpload(inspFile);
        fd.set("inspiration_image", readyInsp, readyInsp.name || "insp.jpg");
      } else {
        fd.delete("inspiration_image");
      }
      const res = await apiFetch("/api/searches", { method: "POST", body: fd });
      const data = await safeJson(res);
      clearTimeout(t1);
      clearTimeout(t2);

      if (!res.ok) {
        $("pipelineProgress").classList.add("hidden");
        msg.style.color = "#d70015";
        msg.textContent = data.detail || "שגיאה ביצירת החיפוש.";
        showToast(data.detail || "שגיאה ביצירת החיפוש.", "error");
        btn.disabled = false;
        return;
      }

      if (data.pipeline_mode === "local_async") {
        await loadSearches();
        $("filterSearchId").value = String(data.search_id);
        startLocalAsyncPolling(data.search_id);
        return;
      }

      animateProgress(5);
      msg.style.color = "#1d7f3c";
      const approved = data.enrich_summary ? data.enrich_summary.items_approved : null;
      const doneMsg =
        data.pipeline_mode === "make_webhook"
          ? "החיפוש יצא לדרך – התוצאות יופיעו אוטומטית בגלריה בעוד רגע."
          : `החיפוש הושלם (${approved ?? 0} פריטים מתאימים). עובר לגלריה...`;
      msg.textContent = doneMsg;
      showToast(doneMsg, "ok");

      await loadSearches();
      $("filterSearchId").value = String(data.search_id);
      if (data.pipeline_mode === "make_webhook") {
        startMakeResultPolling(data.search_id);
      }
      await loadCatalog();
      if (state.activeTab === "audit") await loadAuditAndQuarantine();
      setTimeout(() => switchTab("catalog"), 700);
    } catch (err) {
      clearTimeout(t1);
      clearTimeout(t2);
      $("pipelineProgress").classList.add("hidden");
      const niceErr = friendlyErrorMessage(err);
      msg.style.color = "#d70015";
      msg.textContent = niceErr;
      showToast(niceErr, "error");
      // In case the request succeeded on the server right as mobile connection blipped
      try {
        await loadSearches();
        await loadCatalog();
      } catch {
        // ignore secondary refresh error
      }
    } finally {
      if (!state.pendingLocalSearchId) btn.disabled = false;
    }
  });

  try {
    await loadMeta();
  } catch {
    showToast("השרת מתעורר כרגע – טוען את האתר...", "ok");
    await new Promise((r) => setTimeout(r, 2500));
    try {
      await loadMeta();
    } catch {
      showToast("לא הצלחנו להתחבר לשרת – רעננו את העמוד בעוד רגע.", "error");
    }
  }
  const isAdminPath = window.location.pathname.replace(/\/+$/, "") === "/admin";
  try {
    await loadSearches();
    await loadCatalog();
    const savedPendingId = getSavedPendingLocalSearch();
    if (!isAdminPath && savedPendingId && !state.pendingLocalSearchId) {
      startLocalAsyncPolling(savedPendingId);
    }
  } catch {
    // Non-fatal on transient cold start
  }

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && state.activeTab !== "audit") {
      if (state.pendingLocalSearchId && typeof state._triggerLocalPollNow === "function") {
        state._triggerLocalPollNow();
      } else {
        const savedId = getSavedPendingLocalSearch();
        if (savedId) startLocalAsyncPolling(savedId);
      }
    }
  });
  requestAnimationFrame(() => {
    moveTabIndicator();
    observeReveals();
  });

  const params = new URLSearchParams(window.location.search);
  const urlSid = params.get("search_id");
  const urlTab = params.get("tab");
  if (window.location.pathname.replace(/\/+$/, "") === "/admin") {
    switchTab("audit");
  } else if (urlSid) {
    $("filterSearchId").value = urlSid;
    switchTab("catalog");
  } else if (urlTab) {
    switchTab(urlTab);
  }
});
