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
  stagingInFlight: new Set(),
  dailyInFlight: new Set(),
};

const $ = (id) => document.getElementById(id);

function getClientId() {
  const key = "roomfit_client_id";
  let cid = "";
  try {
    cid = localStorage.getItem(key) || "";
    if (!cid) {
      cid =
        typeof crypto !== "undefined" && crypto.randomUUID
          ? `rf_${crypto.randomUUID()}`
          : `rf_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
      localStorage.setItem(key, cid);
    }
  } catch {
    cid = "rf_ephemeral";
  }
  return cid;
}

function apiFetch(url, options = {}) {
  const headers = new Headers(options.headers || {});
  headers.set("X-Client-Id", getClientId());
  return fetch(url, { ...options, headers });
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
    if (tabName === "audit") loadAuditAndQuarantine();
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
    if (tabName === "audit") loadAuditAndQuarantine();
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
  const data = await res.json();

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

function setupImagePreview(inputId, wrapId, zoneId) {
  const input = $(inputId);
  const wrap = $(wrapId);
  const zone = $(zoneId);

  function applyFile(file) {
    if (!file) return;
    if (!file.type.startsWith("image/")) {
      showToast("ניתן להעלות קובץ תמונה בלבד (JPG, PNG או WebP).", "error");
      input.value = "";
      return;
    }
    if (file.size > 15 * 1024 * 1024) {
      showToast("גודל התמונה חורג מ-15MB. אנא בחר תמונה קטנה יותר.", "error");
      input.value = "";
      return;
    }
    const url = URL.createObjectURL(file);
    wrap.innerHTML = `<img src="${url}" alt="תצוגה מקדימה">`;
    zone.classList.add("has-file");
    zone.classList.remove("missing-error");
  }

  input.addEventListener("change", (e) => applyFile(e.target.files?.[0]));

  zone.addEventListener("dragover", (e) => {
    e.preventDefault();
    zone.classList.add("drag-over");
  });
  zone.addEventListener("dragleave", () => zone.classList.remove("drag-over"));
  zone.addEventListener("drop", (e) => {
    e.preventDefault();
    zone.classList.remove("drag-over");
    const file = e.dataTransfer?.files?.[0];
    if (file) {
      const dt = new DataTransfer();
      dt.items.add(file);
      input.files = dt.files;
      applyFile(file);
    }
  });
}

async function loadSearches() {
  const res = await apiFetch("/api/searches");
  const rows = await res.json();
  state.searches = rows;

  const filterSel = $("filterSearchId");
  const prevVal = filterSel.value;
  filterSel.innerHTML =
    `<option value="">כל הבקשות</option>` +
    rows
      .map(
        (s) =>
          `<option value="${s.id}">#${s.id} – ${escapeHtml(s.furniture_type)} (${escapeHtml(s.city)}) [${s.items_count}]</option>`
      )
      .join("");
  if (prevVal) filterSel.value = prevVal;

  const list = $("searchesList");
  if (!rows.length) {
    list.innerHTML = `<div class="empty-state" style="margin-top:16px;">עדיין אין בקשות חיפוש. מלאו את הטופס למעלה כדי להתחיל.</div>`;
    return;
  }

  list.innerHTML = rows
    .map((s) => {
      const isActive = s.status === "Active";
      return `
        <div class="search-row">
          <div>
            <span class="search-row-title">#${s.id} – ${escapeHtml(s.furniture_type)} ב-${escapeHtml(s.city)}</span>
            <span class="status-chip ${isActive ? "chip-active" : "chip-closed"}">${isActive ? "מעקב יומי פעיל" : "סגור"}</span>
            <div class="section-sub-sm" style="margin-top:4px;">
              נמצאו <strong class="num">${s.items_count}</strong> פריטים מתאימים · נפתח: <span class="num" dir="ltr">${escapeHtml(formatHeDate(s.created_at))}</span>
              ${s.last_run_at ? ` · בדיקה אחרונה: <span class="num" dir="ltr">${escapeHtml(formatHeDate(s.last_run_at))}</span>` : ""}
            </div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn btn-soft btn-sm" onclick="openSearchCatalog(${s.id})">צפה בגלריה</button>
            ${
              isActive
                ? `<button class="btn btn-soft btn-sm" id="dailyBtn-${s.id}" onclick="runDailyNow(${s.id})">בדוק שוב עכשיו</button>
                   <button class="btn btn-danger-soft btn-sm" onclick="closeSearchWatch(${s.id})">מצאתי – עצור מעקב</button>`
                : ""
            }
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
  await apiFetch(`/api/searches/${searchId}/close`, { method: "POST" });
  showToast(`המעקב היומי עבור בקשה #${searchId} נעצר.`);
  await loadSearches();
  await loadAuditAndQuarantine();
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
    const data = await res.json();
    if (data.ok) {
      showToast(
        data.daily_run.items_approved > 0
          ? `נמצאו ${data.daily_run.items_approved} פריטים חדשים!`
          : "נבדק – לא עלו כרגע מודעות חדשות."
      );
    } else {
      showToast(data.message || "החיפוש סגור.", "error");
    }
    await loadSearches();
    await loadCatalog();
  } finally {
    state.dailyInFlight.delete(searchId);
    if (btn) {
      btn.disabled = false;
      btn.textContent = "בדוק שוב עכשיו";
    }
  }
};

async function loadCatalog() {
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
  const items = await res.json();
  state.catalog = items;
  $("catalogCountBadge").textContent = items.length;
  moveTabIndicator();

  const grid = $("catalogGrid");
  if (!items.length) {
    const isWaitingForMake =
      state.pendingMakeSearchId && (!sid || String(sid) === String(state.pendingMakeSearchId));
    if (isWaitingForMake) {
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">
        <strong>מחפש כרגע מודעות מתאימות באגורה ולמסירה...</strong>
        <p class="section-sub-sm" style="margin-top:8px;">
          התוצאות יופיעו כאן אוטומטית מיד עם סיום הסריקה (אין צורך לרענן).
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

function renderItemCard(item, idx = 0) {
  const hasStaged = Boolean(item.staged_image_path);
  const mode = state.cardViewMode[item.id] || (hasStaged ? "staged" : "original");
  const shownImg = mode === "staged" && hasStaged ? item.staged_image_path : item.image_url;

  return `
    <article class="item-card" id="card-${item.id}" style="--card-idx:${Math.min(idx, 10)}">
      <div class="item-img-wrap" id="imgWrap-${item.id}" onclick="openItemModal(${item.id})" title="לחץ להשוואה ופירוט ציון">
        <img src="${escapeHtml(shownImg)}" alt="${escapeHtml(item.title)}" id="img-${item.id}" onerror="handleImgError(this)">
        <span class="source-badge">${escapeHtml(item.source_site)}</span>
        <span class="score-badge num ${scoreColorClass(item.fit_score)}" dir="ltr">${item.fit_score}/100</span>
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
        <h3 class="item-title">${escapeHtml(item.title)}</h3>
        <div class="meta-list">
          <span class="chip">${escapeHtml(item.city)} · ${item.distance_km} ק"מ</span>
          <span class="chip">מצב: ${escapeHtml(item.item_condition)}</span>
          <span class="chip">גודל: ${escapeHtml(item.size_class)}</span>
          ${item.dimensions_text ? `<span class="chip chip-spec">מידות: ${escapeHtml(item.dimensions_text)}</span>` : ""}
          ${item.pickup_details ? `<span class="chip chip-spec">${escapeHtml(item.pickup_details)}</span>` : ""}
        </div>
        <p class="item-desc">${escapeHtml(item.short_summary_he || item.description || "")}</p>

        <div class="item-actions">
          <button class="btn btn-terracotta" id="stageBtn-${item.id}" onclick="stageItem(${item.id})">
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
  $("modalOrigLink").href = item.listing_url;
  const mStageBtn = $("modalStageBtn");
  mStageBtn.dataset.mode = hasStaged ? "download" : "stage";
  mStageBtn.textContent = hasStaged ? "הורד תמונת הדמיה" : "הצג לי הדמיה של המוצר בחדר שלי";

  if (hasStaged) {
    $("modalViewSwitch").classList.remove("hidden");
    const beforeImg = $("compareBeforeImg");
    const afterImg = $("compareAfterImg");
    const stageEl = $("compareStage");
    if (stageEl) stageEl.style.aspectRatio = "16 / 10";
    beforeImg.onload = () => {
      if (stageEl && beforeImg.naturalWidth && beforeImg.naturalHeight) {
        const ratio = Math.max(0.75, Math.min(1.75, beforeImg.naturalWidth / beforeImg.naturalHeight));
        stageEl.style.aspectRatio = `${ratio.toFixed(3)}`;
      }
    };
    beforeImg.src = item.room_image_path;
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
  if (item.dimensions_text) specChips.push(`<span class="chip chip-spec">מידות: ${escapeHtml(item.dimensions_text)}</span>`);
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

  const sb = item.score_breakdown || { color_pts: 0, shape_pts: 0, material_pts: 0, image_pts: 0, total: item.fit_score };
  $("modalTotalScore").textContent = `${item.fit_score} / 100`;

  const metrics = [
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

window.stageItem = async function (itemId) {
  if (state.stagingInFlight.has(itemId)) return;
  state.stagingInFlight.add(itemId);

  const btn = $(`stageBtn-${itemId}`);
  const msg = $(`stageMsg-${itemId}`);
  const imgWrap = $(`imgWrap-${itemId}`);
  const mBtn = state.activeModalItemId === itemId ? $("modalStageBtn") : null;

  if (btn) {
    btn.disabled = true;
    btn.textContent = "מכין הדמיה בחדר שלך...";
  }
  if (mBtn && mBtn.dataset.mode !== "download") {
    mBtn.disabled = true;
    mBtn.textContent = "מכין הדמיה בחדר שלך...";
  }
  if (imgWrap) imgWrap.classList.add("is-staging");
  if (msg) {
    msg.style.color = "#6a5f54";
    msg.textContent = "מעצב את הרהיט בתוך החדר שלך, רק כמה שניות...";
  }

  try {
    const res = await apiFetch("/api/stage-item", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ item_id: itemId }),
    });
    const data = await res.json();
    if (data.quota) renderQuota(data.quota);

    if (!res.ok || !data.ok) {
      if (imgWrap) imgWrap.classList.remove("is-staging");
      if (msg) {
        msg.style.color = "#d70015";
        msg.textContent = data.error || "אירעה שגיאה בהפקת ההדמיה.";
      }
      showToast(data.error || "שגיאה בהפקת ההדמיה.", "error");
      if (btn) {
        btn.disabled = false;
        btn.textContent = "נסה שוב";
      }
      if (mBtn && mBtn.dataset.mode !== "download") {
        mBtn.disabled = false;
        mBtn.textContent = "נסה שוב";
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
    if (imgWrap) imgWrap.classList.remove("is-staging");
    if (msg) {
      msg.style.color = "#d70015";
      msg.textContent = `שגיאת תקשורת: ${err.message}`;
    }
    showToast(`שגיאת תקשורת: ${err.message}`, "error");
    if (btn) {
      btn.disabled = false;
      btn.textContent = "הצג לי הדמיה של המוצר בחדר שלי";
    }
    if (mBtn && mBtn.dataset.mode !== "download") {
      mBtn.disabled = false;
      mBtn.textContent = "הצג לי הדמיה של המוצר בחדר שלי";
    }
  } finally {
    state.stagingInFlight.delete(itemId);
    if (mBtn) mBtn.disabled = false;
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
  const [logsRes, quarRes, quotaRes, metaRes] = await Promise.all([
    fetch("/api/logs"),
    fetch("/api/quarantine"),
    fetch("/api/quota-status"),
    fetch("/api/meta"),
  ]);
  const logs = await logsRes.json();
  const quar = await quarRes.json();
  const quota = await quotaRes.json();
  const meta = await metaRes.json();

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

  $("compareRange").addEventListener("input", (e) => updateCompareSlider(e.target.value));
  $("btnViewSlider").addEventListener("click", () => setModalCompareView("slider"));
  $("btnViewSide").addEventListener("click", () => setModalCompareView("side"));

  $("filterMaxDistance").addEventListener("input", (e) => {
    const val = Number(e.target.value);
    $("distValLabel").textContent = val >= 400 ? "כל הארץ" : `${val} ק"מ`;
    loadCatalog();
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

  $("searchForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const inspFile = $("inspirationImage").files?.[0];
    const roomFile = $("roomImage").files?.[0];
    $("inspDropzone").classList.toggle("missing-error", !inspFile);
    $("roomDropzone").classList.toggle("missing-error", !roomFile);
    if (!inspFile || !roomFile) {
      const missingText = !inspFile && !roomFile
        ? "יש להעלות גם תמונת השראה וגם צילום של החדר כדי להתחיל."
        : !inspFile
          ? "חסרה תמונת השראה לסגנון – העלו תמונה והמשיכו."
          : "חסר צילום של החדר האמיתי בבית – העלו תמונה והמשיכו.";
      showToast(missingText, "error");
      const firstMissing = !inspFile ? $("inspDropzone") : $("roomDropzone");
      firstMissing.scrollIntoView({ behavior: "smooth", block: "center" });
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
      const res = await apiFetch("/api/searches", { method: "POST", body: fd });
      const data = await res.json();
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
      await loadAuditAndQuarantine();
      setTimeout(() => switchTab("catalog"), 700);
    } catch (err) {
      clearTimeout(t1);
      clearTimeout(t2);
      $("pipelineProgress").classList.add("hidden");
      msg.style.color = "#d70015";
      msg.textContent = `שגיאה: ${err.message}`;
      showToast(`שגיאה: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
    }
  });

  await loadMeta();
  await loadSearches();
  await loadCatalog();
  await loadAuditAndQuarantine();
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
