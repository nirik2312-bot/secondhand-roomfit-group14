const state = {
  searches: [],
  catalog: [],
  cardViewMode: {}, // item_id -> 'staged' | 'original'
  systemHealth: null,
  activeModalItemId: null,
  modalCompareMode: "slider", // 'slider' | 'side'
};

const $ = (id) => document.getElementById(id);

const ICONS = {
  pin: '<svg class="icon-xs" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg>',
  truck: '<svg class="icon-xs" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="1" y="3" width="15" height="13"/><polygon points="16 8 20 8 23 11 23 16 16 16 16 8"/><circle cx="5.5" cy="18.5" r="2.5"/><circle cx="18.5" cy="18.5" r="2.5"/></svg>',
  spark: '<svg class="icon-xs" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/></svg>',
  box: '<svg class="icon-xs" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/></svg>',
  ext: '<svg class="icon-xs" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>',
};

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
      '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300" viewBox="0 0 400 300"><rect width="400" height="300" fill="#ebe3d6"/><text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#6c6359" font-family="Heebo, Arial" font-size="15">תמונה אינה זמינה</text></svg>'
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
  return `${m[3]}.${m[2]}.${m[1]} | ${m[4]}:${m[5]}`;
}

function moveTabIndicator() {
  const container = $("mainTabs");
  const indicator = $("tabIndicator");
  const activeBtn = container?.querySelector(".tab-btn.active");
  if (!container || !indicator || !activeBtn) return;

  const containerRect = container.getBoundingClientRect();
  const btnRect = activeBtn.getBoundingClientRect();
  const offsetLeft = btnRect.left - containerRect.left - 4;
  indicator.style.width = `${btnRect.width}px`;
  indicator.style.transform = `translateX(${offsetLeft}px)`;
  indicator.style.opacity = "1";
}

function switchTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    const isAct = b.dataset.tab === tabName;
    b.classList.toggle("active", isAct);
    b.setAttribute("aria-selected", isAct ? "true" : "false");
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    const isAct = p.id === `tab-${tabName}`;
    p.classList.remove("active");
    if (isAct) {
      // Force reflow so viewEnter animation plays smoothly every transition
      void p.offsetWidth;
      p.classList.add("active");
    }
  });
  moveTabIndicator();
  if (window.scrollY > 140) {
    window.scrollTo({ top: 0, behavior: "smooth" });
  }
  if (tabName === "catalog") loadCatalog();
  if (tabName === "audit") loadAuditAndQuarantine();
}
window.switchTab = switchTab;

function renderQuota(q) {
  if (!q) return;
  const pill = $("quotaPill");
  $("quotaPillValue").textContent = `${q.remaining} / ${q.monthly_limit}`;
  pill.classList.toggle("warning", Boolean(q.alert_active));

  const banner = $("quotaAlertBanner");
  if (q.alert_active) {
    $("quotaAlertText").textContent = q.alert_message;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }

  $("kpiGeminiUsed").textContent = q.gemini_used;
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
    if (file.size > 10 * 1024 * 1024) {
      showToast("גודל התמונה חורג מ-10MB. אנא בחר תמונה קטנה יותר.", "error");
      input.value = "";
      return;
    }
    const url = URL.createObjectURL(file);
    wrap.innerHTML = `<img src="${url}" alt="תצוגה מקדימה">`;
    zone.classList.add("has-file");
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
  const res = await fetch("/api/searches");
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
    list.innerHTML = `<div class="empty-state">עדיין אין בקשות חיפוש. מלאו את הטופס למעלה כדי להפעיל את הצינור האוטומטי.</div>`;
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
            <div class="muted" style="margin-top:4px;">
              נמצאו <strong class="mono">${s.items_count}</strong> פריטים מאומתים &nbsp;|&nbsp; נוצר: <span class="mono" dir="ltr">${escapeHtml(formatHeDate(s.created_at))}</span>
              ${s.last_run_at ? ` &nbsp;|&nbsp; ריצה אחרונה: <span class="mono" dir="ltr">${escapeHtml(formatHeDate(s.last_run_at))}</span>` : ""}
            </div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn btn-outline btn-sm" onclick="openSearchCatalog(${s.id})">צפה בגלריה</button>
            ${
              isActive
                ? `<button class="btn btn-outline btn-sm" onclick="runDailyNow(${s.id})">הפעל סריקה יומית</button>
                   <button class="btn btn-danger-outline btn-sm" onclick="closeSearchWatch(${s.id})">מצאתי – עצור מעקב</button>`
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
  await fetch(`/api/searches/${searchId}/close`, { method: "POST" });
  showToast(`המעקב היומי עבור בקשה #${searchId} נעצר בהצלחה.`);
  await loadSearches();
  await loadAuditAndQuarantine();
};

window.runDailyNow = async function (searchId) {
  showToast(`מפעיל סריקה יומית עבור בקשה #${searchId}...`);
  const res = await fetch(`/api/searches/${searchId}/run-daily`, { method: "POST" });
  const data = await res.json();
  if (data.ok) {
    showToast(
      `הסריקה הושלמה: ${data.daily_run.items_approved} פריטים חדשים אושרו, ${data.daily_run.items_quarantined} נחסמו בשער.`
    );
  } else {
    showToast(data.message || "החיפוש סגור.", "error");
  }
  await loadSearches();
  await loadCatalog();
};

async function loadCatalog() {
  const params = new URLSearchParams();
  const sid = $("filterSearchId").value;
  const site = $("filterSite").value;
  const maxDist = $("filterMaxDistance").value;
  const maxCost = $("filterMaxCost").value;
  const sortBy = $("sortBy").value;

  if (sid) params.set("search_id", sid);
  if (site && site !== "הכול") params.set("site", site);
  params.set("max_distance_km", maxDist);
  params.set("max_cost_ils", maxCost);
  params.set("sort_by", sortBy);

  const res = await fetch(`/api/catalog?${params.toString()}`);
  const items = await res.json();
  state.catalog = items;
  $("catalogCountBadge").textContent = items.length;
  moveTabIndicator();

  const grid = $("catalogGrid");
  if (!items.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">
      אין פריטים התואמים לסינון הנוכחי. נסו להרחיב את טווח המרחק או העלות, או לחצו לאיפוס.
      <div style="margin-top:14px;"><button class="btn btn-outline btn-sm" onclick="resetCatalogFilters()">איפוס סינון</button></div>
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
      <div class="item-img-wrap" id="imgWrap-${item.id}" onclick="openItemModal(${item.id})" title="לחץ להשוואה מלאה ופירוט ציון">
        <img src="${escapeHtml(shownImg)}" alt="${escapeHtml(item.title)}" id="img-${item.id}" onerror="handleImgError(this)">
        <span class="source-badge">${escapeHtml(item.source_site)}</span>
        <span class="score-badge mono ${scoreColorClass(item.fit_score)}">${item.fit_score}/100</span>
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
        <div class="meta-chips">
          <span class="chip">${ICONS.pin}<span>${escapeHtml(item.city)} (${item.distance_km} ק"מ)</span></span>
          <span class="chip">${ICONS.truck}<span>הובלה: ${item.estimated_delivery_ils} ש"ח</span></span>
          <span class="chip">${ICONS.spark}<span>מצב: ${escapeHtml(item.item_condition)}</span></span>
          <span class="chip">${ICONS.box}<span>גודל: ${escapeHtml(item.size_class)}</span></span>
        </div>
        <p class="item-desc">${escapeHtml(item.short_summary_he || item.description || "")}</p>

        <div class="item-actions">
          <button class="btn btn-accent" id="stageBtn-${item.id}" onclick="stageItem(${item.id})">
            ${ICONS.spark}
            <span>${hasStaged ? "טען הדמיה בחדר (שמורה ב-Cache)" : "הצג לי הדמיה של המוצר בחדר שלי"}</span>
          </button>

          <div class="item-actions-row">
            <button class="btn btn-outline btn-sm" onclick="openItemModal(${item.id})">
              סטודיו השוואה וציון
            </button>
            <a class="btn btn-outline btn-sm" href="${safeHref(item.listing_url)}" target="_blank" rel="noopener">
              <span>למודעה</span>
              ${ICONS.ext}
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
  state.modalCompareMode = mode;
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
  $("modalSubtitle").textContent = `${item.source_site}  |  ${item.city} (${item.distance_km} ק"מ)  |  הובלה משוערת: ${item.estimated_delivery_ils} ש"ח`;
  $("modalOrigImg").src = item.image_url;

  const hasStaged = Boolean(item.staged_image_path);
  $("modalRightLabel").textContent = hasStaged ? "הדמיה בחלל האמיתי שלך (שמורה ב-Cache)" : "תמונת החדר שלך (לחץ להפקת הדמיה)";
  $("modalStagedImg").src = hasStaged ? item.staged_image_path : item.room_image_path;
  $("modalOrigLink").href = item.listing_url;
  $("modalStageBtn").innerHTML = `${ICONS.spark}<span>${hasStaged ? "טען הדמיה מה-Cache" : "הפק הדמיה של המוצר בחדר שלי"}</span>`;

  if (hasStaged) {
    $("modalViewSwitch").classList.remove("hidden");
    $("compareBeforeImg").src = item.room_image_path;
    $("compareAfterImg").src = item.staged_image_path;
    $("compareRange").value = "50";
    updateCompareSlider(50);
    setModalCompareView("slider");
  } else {
    $("modalViewSwitch").classList.add("hidden");
    $("compareSliderWrap").classList.add("hidden");
    $("modalSideImages").classList.remove("hidden");
  }

  const sb = item.score_breakdown || { style_pts: 0, distance_pts: 0, condition_pts: 0, image_pts: 0, total: item.fit_score };
  $("modalTotalScore").textContent = `${item.fit_score} / 100`;

  const metrics = [
    { name: "התאמת סגנון (תהליך 1)", pts: sb.style_pts, max: 45 },
    { name: "קרבה גאוגרפית (Haversine)", pts: sb.distance_pts, max: 35 },
    { name: "מצב הפריט (חילוץ AI)", pts: sb.condition_pts, max: 15 },
    { name: "תמונה אמיתית מאומתת", pts: sb.image_pts, max: 5 },
  ];

  // Render at 0% then animate smoothly to final percentage
  $("modalDssBars").innerHTML = metrics
    .map(
      (m) => `
      <div class="dss-metric">
        <div class="row-between"><span>${m.name}</span><strong class="mono">${m.pts}/${m.max}</strong></div>
        <div class="dss-track"><div class="dss-fill" data-target="${Math.round((m.pts / m.max) * 100)}" style="width:0%"></div></div>
      </div>`
    )
    .join("");

  $("itemModal").classList.remove("hidden");
  requestAnimationFrame(() => {
    document.querySelectorAll("#modalDssBars .dss-fill").forEach((bar) => {
      bar.style.width = `${bar.dataset.target}%`;
    });
  });
};

function closeModal() {
  $("itemModal").classList.add("hidden");
}

window.stageItem = async function (itemId) {
  const btn = $(`stageBtn-${itemId}`);
  const msg = $(`stageMsg-${itemId}`);
  const imgWrap = $(`imgWrap-${itemId}`);

  if (btn) {
    btn.disabled = true;
    btn.textContent = "מפיק הדמיה בחלל שלך...";
  }
  if (imgWrap) imgWrap.classList.add("is-staging");
  if (msg) {
    msg.style.color = "#6c6359";
    msg.textContent = "בודק Cache / מפעיל Cloudflare FLUX.2 (כולל שער אימות Pillow)...";
  }

  try {
    const res = await fetch("/api/stage-item", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ item_id: itemId }),
    });
    const data = await res.json();
    if (data.quota) renderQuota(data.quota);

    if (!res.ok || !data.ok) {
      if (imgWrap) imgWrap.classList.remove("is-staging");
      if (msg) {
        msg.style.color = "#a6342c";
        msg.textContent = data.error || "אירעה שגיאה בהפקת ההדמיה.";
      }
      showToast(data.error || "שגיאה בהפקת ההדמיה.", "error");
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = `${ICONS.spark}<span>נסה שוב הדמיה בחדר</span>`;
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
        ? `נטען מיד מה-Cache (אותה תמונה בדיוק, 0 שניות, 0 עלות).`
        : `הדמיה נוצרה ואומתה (${data.provider_used}, ${(data.duration_ms / 1000).toFixed(1)} שנ', ניסיונות חוזרים: ${data.retries_used}).`;
      if (newMsg) {
        newMsg.style.color = "#3e604b";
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
      msg.style.color = "#a6342c";
      msg.textContent = `שגיאת תקשורת: ${err.message}`;
    }
    showToast(`שגיאת תקשורת: ${err.message}`, "error");
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = `${ICONS.spark}<span>הצג לי הדמיה של המוצר בחדר שלי</span>`;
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
  $("quarantineCountBadge").textContent = quar.length;
  $("kpiQuarantined").textContent = quar.length;
  moveTabIndicator();

  $("auditLogBody").innerHTML = logs.length
    ? logs
        .map(
          (l) => `
          <tr>
            <td class="mono" dir="ltr">${escapeHtml(formatHeDate(l.created_at))}</td>
            <td class="mono" dir="ltr">${escapeHtml(l.run_id)}</td>
            <td><strong>${escapeHtml(l.process_name)}</strong></td>
            <td class="mono">${escapeHtml(l.trigger_source)}</td>
            <td><span class="log-pill ${statusPillClass(l.status)}">${escapeHtml(l.status)}</span></td>
            <td class="mono">${escapeHtml(l.provider_used)} ${l.cache_hit ? "(Cache)" : ""}</td>
            <td class="mono">${l.retries_used}</td>
            <td class="mono">${l.items_in} / ${l.items_approved} / ${l.items_quarantined}</td>
            <td class="mono">${l.duration_ms}</td>
            <td>${escapeHtml(l.details)}</td>
          </tr>`
        )
        .join("")
    : `<tr><td colspan="10" style="text-align:center;color:#6c6359;">אין רשומות לוג עדיין.</td></tr>`;

  $("quarantineBody").innerHTML = quar.length
    ? quar
        .map(
          (q) => `
          <tr>
            <td class="mono" dir="ltr">${escapeHtml(formatHeDate(q.created_at))}</td>
            <td><strong>${escapeHtml(q.process_name)}</strong></td>
            <td>${escapeHtml(q.source_site)}</td>
            <td>${escapeHtml(q.title)}</td>
            <td style="color:#a6342c;font-weight:600;">${escapeHtml(q.rejection_reason)}</td>
            <td dir="ltr">${
              safeHref(q.listing_url) !== "#"
                ? `<a href="${safeHref(q.listing_url)}" target="_blank" rel="noopener" style="color:#b85233;font-weight:600;">קישור</a>`
                : "–"
            }</td>
          </tr>`
        )
        .join("")
    : `<tr><td colspan="6" style="text-align:center;color:#6c6359;">אין חריגים שנחסמו עדיין.</td></tr>`;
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
  // Subtle topbar scroll shadow
  const topbar = document.querySelector(".topbar");
  window.addEventListener(
    "scroll",
    () => {
      topbar?.classList.toggle("scrolled", window.scrollY > 10);
    },
    { passive: true }
  );

  // Recalculate sliding tab pill on resize & font load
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

  $("modalStageBtn").addEventListener("click", () => {
    if (state.activeModalItemId) stageItem(state.activeModalItemId);
  });

  $("compareRange").addEventListener("input", (e) => updateCompareSlider(e.target.value));
  $("btnViewSlider").addEventListener("click", () => setModalCompareView("slider"));
  $("btnViewSide").addEventListener("click", () => setModalCompareView("side"));

  $("filterMaxDistance").addEventListener("input", (e) => {
    $("distValLabel").textContent = `${e.target.value} ק"מ`;
    loadCatalog();
  });
  $("filterMaxCost").addEventListener("input", (e) => {
    $("costValLabel").textContent = `${Number(e.target.value).toLocaleString("he-IL")} ש"ח`;
    loadCatalog();
  });
  ["filterSearchId", "filterSite", "sortBy"].forEach((id) => {
    $(id).addEventListener("change", loadCatalog);
  });

  window.resetCatalogFilters = function () {
    $("filterSearchId").value = "";
    $("filterSite").value = "הכול";
    $("filterMaxDistance").value = "250";
    $("distValLabel").textContent = '250 ק"מ';
    $("filterMaxCost").value = "1000";
    $("costValLabel").textContent = '1,000 ש"ח';
    $("sortBy").value = "fit_score";
    loadCatalog();
  };

  $("resetFiltersBtn").addEventListener("click", window.resetCatalogFilters);
  $("refreshSearchesBtn").addEventListener("click", loadSearches);
  $("refreshCatalogBtn").addEventListener("click", loadCatalog);
  $("refreshAuditBtn").addEventListener("click", loadAuditAndQuarantine);

  $("exportCsvBtn").addEventListener("click", () => {
    const sid = $("filterSearchId").value;
    window.location.href = sid
      ? `/api/export/catalog.csv?search_id=${sid}`
      : "/api/export/catalog.csv";
  });

  $("searchForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("submitSearchBtn");
    const msg = $("searchStatusMsg");
    btn.disabled = true;
    msg.style.color = "#6c6359";
    msg.textContent = "מריץ את הצינור האוטומטי...";

    animateProgress(1);
    const t1 = setTimeout(() => animateProgress(2), 1800);
    const t2 = setTimeout(() => animateProgress(3), 4500);

    try {
      const fd = new FormData(e.target);
      const res = await fetch("/api/searches", { method: "POST", body: fd });
      const data = await res.json();
      clearTimeout(t1);
      clearTimeout(t2);

      if (!res.ok) {
        $("pipelineProgress").classList.add("hidden");
        msg.style.color = "#a6342c";
        msg.textContent = data.detail || "שגיאה ביצירת החיפוש.";
        showToast(data.detail || "שגיאה ביצירת החיפוש.", "error");
        btn.disabled = false;
        return;
      }

      animateProgress(5);
      msg.style.color = "#3e604b";
      const approved = data.enrich_summary ? data.enrich_summary.items_approved : null;
      const doneMsg =
        data.pipeline_mode === "make_webhook"
          ? `בקשה #${data.search_id} נשלחה ל-Make בהצלחה! התוצאות יופיעו אוטומטית בגלריה.`
          : `בקשה #${data.search_id} הושלמה (${approved ?? 0} פריטים מאומתים). עובר לגלריה...`;
      msg.textContent = doneMsg;
      showToast(doneMsg, "ok");

      await loadSearches();
      $("filterSearchId").value = String(data.search_id);
      await loadCatalog();
      await loadAuditAndQuarantine();
      setTimeout(() => switchTab("catalog"), 700);
    } catch (err) {
      clearTimeout(t1);
      clearTimeout(t2);
      $("pipelineProgress").classList.add("hidden");
      msg.style.color = "#a6342c";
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
  requestAnimationFrame(moveTabIndicator);

  const params = new URLSearchParams(window.location.search);
  const urlSid = params.get("search_id");
  const urlTab = params.get("tab");
  if (urlSid) {
    $("filterSearchId").value = urlSid;
    switchTab("catalog");
  } else if (urlTab) {
    switchTab(urlTab);
  }
});
