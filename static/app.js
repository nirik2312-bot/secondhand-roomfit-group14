const state = {
  searches: [],
  catalog: [],
  cardViewMode: {}, // item_id -> 'staged' | 'original'
  systemHealth: null,
  activeModalItemId: null,
};

const $ = (id) => document.getElementById(id);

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
      '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="240" viewBox="0 0 400 240"><rect width="400" height="240" fill="#efede7"/><text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#64748b" font-family="Arial" font-size="16">תמונה לא זמינה</text></svg>'
    );
}
window.handleImgError = handleImgError;

function formatHeDate(isoStr) {
  if (!isoStr) return "";
  const m = String(isoStr).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
  if (!m) return isoStr;
  return `${m[3]}.${m[2]}.${m[1]} | ${m[4]}:${m[5]}`;
}

function switchTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabName}`);
  });
  if (tabName === "catalog") loadCatalog();
  if (tabName === "audit") loadAuditAndQuarantine();
}

function renderQuota(q) {
  if (!q) return;
  const pill = $("quotaPill");
  $("quotaPillValue").textContent = `${q.remaining} נותרו מתוך ${q.monthly_limit}`;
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
        <span>${escapeHtml(r.label)}</span>
        <span class="${r.ok ? "health-ok" : "health-pending"}">${r.ok ? "● " : "○ "}${escapeHtml(r.val)}</span>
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
      alert("ניתן להעלות קובץ תמונה בלבד (JPG, PNG או WebP).");
      input.value = "";
      return;
    }
    if (file.size > 10 * 1024 * 1024) {
      alert("גודל התמונה חורג מ-10MB. אנא בחר תמונה קטנה יותר.");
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
            <strong>#${s.id} – ${escapeHtml(s.furniture_type)} ב-${escapeHtml(s.city)}</strong>
            <span class="status-chip ${isActive ? "chip-active" : "chip-closed"}">${isActive ? "מעקב יומי פעיל" : "סגור"}</span>
            <div class="muted">
              נמצאו ${s.items_count} פריטים מאומתים | נוצר: ${escapeHtml(formatHeDate(s.created_at))}
              ${s.last_run_at ? ` | ריצה אחרונה: ${escapeHtml(formatHeDate(s.last_run_at))}` : ""}
            </div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn btn-outline btn-sm" onclick="openSearchCatalog(${s.id})">צפה בתוצאות</button>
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
  await loadSearches();
  await loadAuditAndQuarantine();
};

window.runDailyNow = async function (searchId) {
  const res = await fetch(`/api/searches/${searchId}/run-daily`, { method: "POST" });
  const data = await res.json();
  alert(
    data.ok
      ? `הסריקה היומית הושלמה: ${data.daily_run.items_approved} פריטים חדשים אושרו, ${data.daily_run.items_quarantined} נחסמו בשער.`
      : data.message
  );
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

  const grid = $("catalogGrid");
  if (!items.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">
      אין פריטים התואמים לסינון הנוכחי. נסו להרחיב את טווח המרחק או העלות, או לחצו לאיפוס.
      <div style="margin-top:12px;"><button class="btn btn-outline btn-sm" onclick="resetCatalogFilters()">איפוס סינון</button></div>
    </div>`;
    return;
  }

  grid.innerHTML = items.map((item) => renderItemCard(item)).join("");
}

function scoreColorClass(score) {
  if (score >= 75) return "score-high";
  if (score >= 55) return "score-mid";
  return "score-low";
}

function renderItemCard(item) {
  const hasStaged = Boolean(item.staged_image_path);
  const mode = state.cardViewMode[item.id] || (hasStaged ? "staged" : "original");
  const shownImg = mode === "staged" && hasStaged ? item.staged_image_path : item.image_url;

  return `
    <article class="item-card" id="card-${item.id}">
      <div class="item-img-wrap" onclick="openItemModal(${item.id})" title="לחץ להשוואה ופירוט ציון">
        <img src="${escapeHtml(shownImg)}" alt="${escapeHtml(item.title)}" id="img-${item.id}" onerror="handleImgError(this)">
        <span class="source-badge">${escapeHtml(item.source_site)}</span>
        <span class="score-badge ${scoreColorClass(item.fit_score)}">התאמה: ${item.fit_score}/100</span>
        ${
          hasStaged && mode === "staged"
            ? `<span class="mode-badge">הדמיה בחדר שלך</span>`
            : ""
        }
      </div>

      <div class="item-body">
        <h3 class="item-title">${escapeHtml(item.title)}</h3>
        <div class="meta-chips">
          <span class="chip">📍 ${escapeHtml(item.city)} (${item.distance_km} ק"מ)</span>
          <span class="chip">🚚 הובלה משוערת: ${item.estimated_delivery_ils} ש"ח</span>
          <span class="chip">✨ מצב: ${escapeHtml(item.item_condition)}</span>
          <span class="chip">📦 גודל: ${escapeHtml(item.size_class)}</span>
        </div>
        <p class="item-desc">${escapeHtml(item.short_summary_he || item.description || "")}</p>

        <div class="item-actions">
          <button class="btn btn-accent" id="stageBtn-${item.id}" onclick="stageItem(${item.id})">
            ${hasStaged ? "✨ הצג לי הדמיה של המוצר (שמור ב-Cache)" : "✨ הצג לי הדמיה של המוצר בחדר שלי"}
          </button>

          <div class="item-actions-row">
            <button class="btn btn-outline btn-sm" onclick="openItemModal(${item.id})">
              פירוט ציון והשוואה
            </button>
            <a class="btn btn-outline btn-sm" href="${safeHref(item.listing_url)}" target="_blank" rel="noopener">
              למודעה המקורית ↗
            </a>
          </div>

          <div class="stage-feedback" id="stageMsg-${item.id}"></div>
        </div>
      </div>
    </article>
  `;
}

window.openItemModal = function (itemId) {
  const item = state.catalog.find((x) => x.id === itemId);
  if (!item) return;
  state.activeModalItemId = itemId;

  $("modalTitle").textContent = item.title;
  $("modalSubtitle").textContent = `${item.source_site} | ${item.city} (${item.distance_km} ק"מ) | הובלה משוערת: ${item.estimated_delivery_ils} ש"ח`;
  $("modalOrigImg").src = item.image_url;

  const hasStaged = Boolean(item.staged_image_path);
  $("modalRightLabel").textContent = hasStaged ? "הדמיה בחלל האמיתי שלך (שמורה ב-Cache)" : "תמונת החדר שלך (לחץ להפקת הדמיה)";
  $("modalStagedImg").src = hasStaged ? item.staged_image_path : item.room_image_path;
  $("modalOrigLink").href = item.listing_url;
  $("modalStageBtn").textContent = hasStaged ? "✨ טען הדמיה מה-Cache" : "✨ הפק הדמיה של המוצר בחדר שלי";

  const sb = item.score_breakdown || { style_pts: 0, distance_pts: 0, condition_pts: 0, image_pts: 0, total: item.fit_score };
  const metrics = [
    { name: "התאמת סגנון (תהליך 1)", pts: sb.style_pts, max: 45 },
    { name: "קרבה גאוגרפית (Haversine)", pts: sb.distance_pts, max: 35 },
    { name: "מצב הפריט (חילוץ AI)", pts: sb.condition_pts, max: 15 },
    { name: "תמונה אמיתית מאומתת", pts: sb.image_pts, max: 5 },
  ];
  $("modalDssBars").innerHTML = metrics
    .map(
      (m) => `
      <div class="dss-metric">
        <div class="row-between"><span>${m.name}</span><strong>${m.pts}/${m.max}</strong></div>
        <div class="dss-track"><div class="dss-fill" style="width:${Math.round((m.pts / m.max) * 100)}%"></div></div>
      </div>`
    )
    .join("");

  $("itemModal").classList.remove("hidden");
};

window.stageItem = async function (itemId) {
  const btn = $(`stageBtn-${itemId}`);
  const msg = $(`stageMsg-${itemId}`);
  if (btn) {
    btn.disabled = true;
    btn.textContent = "מפיק הדמיה בחלל האמיתי שלך...";
  }
  if (msg) {
    msg.style.color = "#17355e";
    msg.textContent = "בודק Cache / מפעיל מודל תמונה (כולל שער אימות דטרמיניסטי)...";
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
      if (msg) {
        msg.style.color = "#b91c1c";
        msg.textContent = data.error || "אירעה שגיאה בהפקת ההדמיה.";
      }
      if (btn) {
        btn.disabled = false;
        btn.textContent = "נסה שוב הדמיה בחדר";
      }
      return;
    }

    const item = state.catalog.find((x) => x.id === itemId);
    if (item) {
      item.staged_image_path = data.staged_image_url;
      state.cardViewMode[itemId] = "staged";
      const cardEl = $(`card-${itemId}`);
      if (cardEl) cardEl.outerHTML = renderItemCard(item);
      const newMsg = $(`stageMsg-${itemId}`);
      if (newMsg) {
        newMsg.style.color = "#15803d";
        newMsg.textContent = data.cache_hit
          ? `נטען מיד מה-Cache (אותה תמונה בדיוק, 0 שניות, 0 עלות).`
          : `הדמיה נוצרה ואומתה (${data.provider_used}, ${(data.duration_ms / 1000).toFixed(1)} שנ', ניסיונות חוזרים: ${data.retries_used}).`;
      }
      if (state.activeModalItemId === itemId && !$("itemModal").classList.contains("hidden")) {
        openItemModal(itemId);
      }
    }
  } catch (err) {
    if (msg) {
      msg.style.color = "#b91c1c";
      msg.textContent = `שגיאת תקשורת: ${err.message}`;
    }
    if (btn) {
      btn.disabled = false;
      btn.textContent = "✨ הצג לי הדמיה של המוצר בחדר שלי";
    }
  }
};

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

  $("auditLogBody").innerHTML = logs.length
    ? logs
        .map(
          (l) => `
          <tr>
            <td dir="ltr">${escapeHtml(formatHeDate(l.created_at))}</td>
            <td dir="ltr">${escapeHtml(l.run_id)}</td>
            <td>${escapeHtml(l.process_name)}</td>
            <td>${escapeHtml(l.trigger_source)}</td>
            <td><strong>${escapeHtml(l.status)}</strong></td>
            <td>${escapeHtml(l.provider_used)} ${l.cache_hit ? "(Cache Hit)" : ""}</td>
            <td>${l.retries_used}</td>
            <td>${l.items_in} / ${l.items_approved} / ${l.items_quarantined}</td>
            <td>${l.duration_ms}</td>
            <td>${escapeHtml(l.details)}</td>
          </tr>`
        )
        .join("")
    : `<tr><td colspan="10" style="text-align:center;">אין רשומות לוג עדיין.</td></tr>`;

  $("quarantineBody").innerHTML = quar.length
    ? quar
        .map(
          (q) => `
          <tr>
            <td dir="ltr">${escapeHtml(formatHeDate(q.created_at))}</td>
            <td>${escapeHtml(q.process_name)}</td>
            <td>${escapeHtml(q.source_site)}</td>
            <td>${escapeHtml(q.title)}</td>
            <td style="color:#b91c1c;font-weight:600;">${escapeHtml(q.rejection_reason)}</td>
            <td dir="ltr">${
              safeHref(q.listing_url) !== "#"
                ? `<a href="${safeHref(q.listing_url)}" target="_blank" rel="noopener">קישור</a>`
                : "–"
            }</td>
          </tr>`
        )
        .join("")
    : `<tr><td colspan="6" style="text-align:center;">אין חריגים שנחסמו עדיין.</td></tr>`;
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
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  setupImagePreview("inspirationImage", "inspPreviewWrap", "inspDropzone");
  setupImagePreview("roomImage", "roomPreviewWrap", "roomDropzone");

  $("modalCloseBtn").addEventListener("click", () => $("itemModal").classList.add("hidden"));
  $("itemModal").addEventListener("click", (e) => {
    if (e.target.id === "itemModal") $("itemModal").classList.add("hidden");
  });
  $("modalStageBtn").addEventListener("click", () => {
    if (state.activeModalItemId) stageItem(state.activeModalItemId);
  });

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
    msg.style.color = "#17355e";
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
        msg.style.color = "#b91c1c";
        msg.textContent = data.detail || "שגיאה ביצירת החיפוש.";
        btn.disabled = false;
        return;
      }

      animateProgress(5); // all 4 steps done!
      msg.style.color = "#15803d";
      const approved = data.enrich_summary ? data.enrich_summary.items_approved : null;
      msg.textContent =
        data.pipeline_mode === "make_webhook"
          ? `בקשה #${data.search_id} נשלחה ל-Make בהצלחה! התוצאות יופיעו אוטומטית בגלריה.`
          : `בקשה #${data.search_id} הושלמה (${approved ?? 0} פריטים מאומתים). עובר לתוצאות...`;

      await loadSearches();
      $("filterSearchId").value = String(data.search_id);
      await loadCatalog();
      await loadAuditAndQuarantine();
      setTimeout(() => switchTab("catalog"), 700);
    } catch (err) {
      clearTimeout(t1);
      clearTimeout(t2);
      $("pipelineProgress").classList.add("hidden");
      msg.style.color = "#b91c1c";
      msg.textContent = `שגיאה: ${err.message}`;
    } finally {
      btn.disabled = false;
    }
  });

  await loadMeta();
  await loadSearches();
  await loadCatalog();
  await loadAuditAndQuarantine();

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
