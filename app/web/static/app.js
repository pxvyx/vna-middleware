(() => {
  "use strict";

  const OBJECT_KEY_EXT_URL = "http://vna.local/fhir/StructureDefinition/object-key";
  const DEFAULT_INSTANCE_PREVIEW = 50;

  const state = {
    selectedFiles: [],
    patientLinks: { prev: null, next: null },
    studyLinks: { prev: null, next: null },
    lastJsonText: "{}",
  };

  function el(id) {
    return document.getElementById(id);
  }

  function escapeHtml(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toRelativeUrl(rawUrl) {
    if (!rawUrl) return null;
    try {
      const parsed = new URL(rawUrl, window.location.origin);
      return `${parsed.pathname}${parsed.search}`;
    } catch {
      return rawUrl;
    }
  }

  function extractBundleLinks(bundle) {
    const links = { prev: null, next: null };
    if (!bundle || !Array.isArray(bundle.link)) return links;
    for (const item of bundle.link) {
      if (item.relation === "previous") links.prev = toRelativeUrl(item.url);
      if (item.relation === "next") links.next = toRelativeUrl(item.url);
    }
    return links;
  }

  function statusPillClass(status) {
    switch (status) {
      case "STORED":
        return "pill pill-ok";
      case "DUPLICATE":
        return "pill pill-info";
      case "CONFLICT":
        return "pill pill-warn";
      case "REJECTED":
      case "FAILED":
        return "pill pill-err";
      default:
        return "pill pill-muted";
    }
  }

  function setInspector(method, url, status, contentType, latencyMs, payload) {
    const formatted =
      typeof payload === "string" ? payload : JSON.stringify(payload, null, 2);
    state.lastJsonText = formatted;
    el("inspRequest").textContent = `${method} ${url}`;
    el("inspStatus").textContent = String(status);
    el("inspContentType").textContent = contentType || "-";
    el("inspLatency").textContent = `${latencyMs.toFixed(1)} ms`;
    el("inspectorOutput").textContent = formatted;
  }

  async function apiFetchJson(url, options = {}, inspect = true) {
    const method = (options.method || "GET").toUpperCase();
    const start = performance.now();
    const response = await fetch(url, options);
    const latencyMs = performance.now() - start;
    const contentType = response.headers.get("content-type") || "";
    const text = await response.text();
    let data = text;
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = text;
    }
    if (inspect) {
      setInspector(method, url, response.status, contentType, latencyMs, data);
    }
    return { response, data, contentType, latencyMs };
  }

  // ---------------- System Status ----------------
  async function refreshStatus() {
    const healthBadge = el("healthBadge");
    const fhirBadge = el("fhirBadge");

    try {
      const { response, data } = await apiFetchJson("/health", {}, false);
      if (response.ok && data && data.status === "ok") {
        healthBadge.className = "pill pill-ok";
        healthBadge.textContent = `DB: ${data.database || "connected"}`;
      } else {
        healthBadge.className = "pill pill-err";
        healthBadge.textContent = `DB: ${data && data.database ? data.database : "error"}`;
      }
    } catch {
      healthBadge.className = "pill pill-err";
      healthBadge.textContent = "DB: unreachable";
    }

    try {
      const { response, data } = await apiFetchJson("/fhir/metadata", {}, false);
      if (response.ok && data && data.fhirVersion) {
        const resNames = (data.rest && data.rest[0] && Array.isArray(data.rest[0].resource))
          ? data.rest[0].resource.map((r) => r.type).join(", ")
          : "";
        fhirBadge.className = "pill pill-info";
        fhirBadge.textContent = `FHIR R4 v${data.fhirVersion}${resNames ? ` (${resNames})` : ""}`;
      } else {
        fhirBadge.className = "pill pill-err";
        fhirBadge.textContent = "FHIR: error";
      }
    } catch {
      fhirBadge.className = "pill pill-err";
      fhirBadge.textContent = "FHIR: unreachable";
    }
  }

  // ---------------- DICOM Upload (POST /api/ingest) ----------------
  function renderSelectedFiles() {
    const info = el("selectedFilesInfo");
    if (!state.selectedFiles.length) {
      info.textContent = "";
      return;
    }
    const totalBytes = state.selectedFiles.reduce((acc, f) => acc + f.size, 0);
    const totalMiB = (totalBytes / (1024 * 1024)).toFixed(2);
    const previewNames = state.selectedFiles.slice(0, 5).map((f) => f.name).join(", ");
    const suffix = state.selectedFiles.length > 5 ? ` (+${state.selectedFiles.length - 5} tệp)` : "";
    info.textContent = `Đã chọn ${state.selectedFiles.length} tệp (${totalMiB} MiB): ${previewNames}${suffix}`;
  }

  function showIngestBanner(kind, message) {
    const banner = el("ingestStatusBanner");
    banner.className = `banner banner-${kind}`;
    banner.textContent = message;
  }

  function renderIngestResults(httpStatus, payload) {
    const panel = el("ingestResultPanel");
    if (!payload || !payload.summary || !Array.isArray(payload.results)) {
      panel.classList.add("hidden");
      return;
    }
    panel.classList.remove("hidden");
    const s = payload.summary;
    el("ingHttpStatus").textContent = String(httpStatus);
    el("ingProcessed").textContent = String(s.processed ?? 0);
    el("ingStored").textContent = String(s.stored ?? 0);
    el("ingDuplicate").textContent = String(s.duplicate ?? 0);
    el("ingConflict").textContent = String(s.conflict ?? 0);
    el("ingRejected").textContent = String(s.rejected ?? 0);
    el("ingFailed").textContent = String(s.failed ?? 0);
    el("ingMetaUpdated").textContent = String(s.metadata_updated ?? 0);
    el("ingBatchId").textContent = payload.batch_id || "-";

    const tbody = el("ingestResultsBody");
    if (!payload.results.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="empty-cell">Không có kết quả tệp.</td></tr>';
      return;
    }

    tbody.innerHTML = payload.results
      .map((item) => {
        const viewBtn =
          item.study_uid && (item.status === "STORED" || item.status === "DUPLICATE")
            ? `<button type="button" class="btn btn-secondary btn-sm" data-view-study="${escapeHtml(item.study_uid)}">Xem ImagingStudy</button>`
            : `<span class="muted small">${escapeHtml(item.message || "")}</span>`;
        return `
          <tr>
            <td class="mono cell-wrap">${escapeHtml(item.filename)}</td>
            <td><span class="${statusPillClass(item.status)}">${escapeHtml(item.status)}</span></td>
            <td class="mono">${escapeHtml(item.reason_code || "-")}</td>
            <td class="mono cell-wrap">${escapeHtml(item.sop_uid || "-")}</td>
            <td class="mono cell-wrap">${escapeHtml(item.object_key || "-")}</td>
            <td>${viewBtn}</td>
          </tr>`;
      })
      .join("");
  }

  function setupIngestHandlers() {
    const dropZone = el("dropZone");
    const fileInput = el("fileInput");

    dropZone.addEventListener("click", () => fileInput.click());
    dropZone.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        fileInput.click();
      }
    });

    fileInput.addEventListener("change", () => {
      state.selectedFiles = Array.from(fileInput.files || []);
      renderSelectedFiles();
    });

    for (const evt of ["dragenter", "dragover"]) {
      dropZone.addEventListener(evt, (e) => {
        e.preventDefault();
        dropZone.classList.add("dragover");
      });
    }
    for (const evt of ["dragleave", "drop"]) {
      dropZone.addEventListener(evt, (e) => {
        e.preventDefault();
        dropZone.classList.remove("dragover");
      });
    }
    dropZone.addEventListener("drop", (e) => {
      const files = e.dataTransfer && e.dataTransfer.files ? Array.from(e.dataTransfer.files) : [];
      state.selectedFiles = files;
      renderSelectedFiles();
    });

    el("btnClearFiles").addEventListener("click", () => {
      state.selectedFiles = [];
      fileInput.value = "";
      renderSelectedFiles();
      el("ingestStatusBanner").classList.add("hidden");
    });

    el("ingestForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!state.selectedFiles.length) {
        showIngestBanner("warn", "Vui lòng chọn ít nhất một tệp DICOM trước khi nạp.");
        return;
      }

      const btnUpload = el("btnUpload");
      btnUpload.disabled = true;
      btnUpload.textContent = "Đang nạp...";

      const formData = new FormData();
      for (const file of state.selectedFiles) {
        formData.append("files", file, file.name);
      }
      formData.append("update_policy", el("updatePolicy").value);

      try {
        const { response, data } = await apiFetchJson("/api/ingest", {
          method: "POST",
          body: formData,
        });
        renderIngestResults(response.status, data);

        if (response.status === 201 || response.status === 200) {
          showIngestBanner(
            "ok",
            `Hoàn tất (HTTP ${response.status}): STORED=${data.summary.stored}, DUPLICATE=${data.summary.duplicate}.`
          );
          await Promise.all([loadPatients(), loadStudies()]);
        } else if (response.status === 207) {
          showIngestBanner(
            "warn",
            `Kết quả hỗn hợp (HTTP 207): STORED=${data.summary.stored}, DUPLICATE=${data.summary.duplicate}, CONFLICT=${data.summary.conflict}, REJECTED=${data.summary.rejected}, FAILED=${data.summary.failed}.`
          );
          if (data.summary.stored > 0 || data.summary.duplicate > 0) {
            await Promise.all([loadPatients(), loadStudies()]);
          }
        } else {
          const detail = data && data.detail ? data.detail : `HTTP ${response.status}`;
          showIngestBanner("err", `Nạp không thành công: ${detail}`);
        }
      } catch (err) {
        showIngestBanner("err", `Lỗi kết nối tới /api/ingest: ${err.message}`);
      } finally {
        btnUpload.disabled = false;
        btnUpload.textContent = "Nạp DICOM lên VNA";
      }
    });

    el("ingestResultsBody").addEventListener("click", (event) => {
      const btn = event.target.closest("[data-view-study]");
      if (!btn) return;
      const uid = btn.getAttribute("data-view-study");
      if (uid) loadStudyDetail(uid, true);
    });
  }

  // ---------------- Patient Search (GET /fhir/Patient) ----------------
  function buildPatientQueryUrl() {
    const params = new URLSearchParams();
    const identifier = el("patientIdentifier").value.trim();
    if (identifier) params.set("identifier", identifier);
    params.set("_count", el("patientCount").value || "20");
    params.set("_offset", "0");
    return `/fhir/Patient?${params.toString()}`;
  }

  function renderPatientTable(bundle) {
    const tbody = el("patientTableBody");
    const total = bundle && typeof bundle.total === "number" ? bundle.total : 0;
    el("patientTotalBadge").textContent = `Total: ${total}`;

    state.patientLinks = extractBundleLinks(bundle);
    el("btnPatientPrev").disabled = !state.patientLinks.prev;
    el("btnPatientNext").disabled = !state.patientLinks.next;

    const entries = bundle && Array.isArray(bundle.entry) ? bundle.entry : [];
    el("patientPageInfo").textContent = `Đang hiển thị ${entries.length} / ${total} bệnh nhân`;

    if (!entries.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="empty-cell">Không tìm thấy bệnh nhân phù hợp.</td></tr>';
      return;
    }

    tbody.innerHTML = entries
      .map((entry) => {
        const res = entry.resource || {};
        const ident = Array.isArray(res.identifier) && res.identifier[0] ? res.identifier[0] : {};
        const nameObj = Array.isArray(res.name) && res.name[0] ? res.name[0] : {};
        const displayName = nameObj.text || [nameObj.family, ...(nameObj.given || [])].filter(Boolean).join(" ") || "-";
        const systemText = ident.system ? `<div class="muted small mono">${escapeHtml(ident.system)}</div>` : "";
        return `
          <tr>
            <td class="mono cell-wrap">${escapeHtml(res.id)}</td>
            <td><div><strong>${escapeHtml(ident.value || "-")}</strong></div>${systemText}</td>
            <td>${escapeHtml(displayName)}</td>
            <td>${escapeHtml(res.gender || "unknown")}</td>
            <td class="mono">${escapeHtml(res.birthDate || "-")}</td>
            <td>
              <div class="row-actions">
                <button type="button" class="btn btn-primary btn-sm" data-filter-patient="${escapeHtml(res.id)}">Lọc Ca chụp</button>
                <button type="button" class="btn btn-secondary btn-sm" data-inspect-patient="${escapeHtml(res.id)}">Xem JSON</button>
              </div>
            </td>
          </tr>`;
      })
      .join("");
  }

  async function loadPatients(url = null, inspect = true) {
    const target = url || buildPatientQueryUrl();
    try {
      const { response, data } = await apiFetchJson(target, {}, inspect);
      if (response.ok) {
        renderPatientTable(data);
      } else {
        el("patientTableBody").innerHTML =
          `<tr><td colspan="6" class="empty-cell text-err">Lỗi HTTP ${response.status} — xem chi tiết trong JSON Inspector.</td></tr>`;
      }
    } catch (err) {
      el("patientTableBody").innerHTML =
        `<tr><td colspan="6" class="empty-cell text-err">Lỗi tải Patient: ${escapeHtml(err.message)}</td></tr>`;
    }
  }

  // ---------------- ImagingStudy Search & Detail ----------------
  function buildStudyQueryUrl() {
    const params = new URLSearchParams();
    const patient = el("studyPatientFilter").value.trim();
    const modality = el("studyModalityFilter").value.trim();
    const started = el("studyStartedFilter").value.trim();
    if (patient) params.set("patient", patient);
    if (modality) params.set("modality", modality);
    if (started) params.set("started", started);
    params.set("_count", el("studyCount").value || "20");
    params.set("_offset", "0");
    return `/fhir/ImagingStudy?${params.toString()}`;
  }

  function renderStudyTable(bundle) {
    const tbody = el("studyTableBody");
    const total = bundle && typeof bundle.total === "number" ? bundle.total : 0;
    el("studyTotalBadge").textContent = `Total: ${total}`;

    state.studyLinks = extractBundleLinks(bundle);
    el("btnStudyPrev").disabled = !state.studyLinks.prev;
    el("btnStudyNext").disabled = !state.studyLinks.next;

    const entries = bundle && Array.isArray(bundle.entry) ? bundle.entry : [];
    el("studyPageInfo").textContent = `Đang hiển thị ${entries.length} / ${total} ca chụp`;

    if (!entries.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">Không tìm thấy ca chụp phù hợp.</td></tr>';
      return;
    }

    tbody.innerHTML = entries
      .map((entry) => {
        const res = entry.resource || {};
        const mods = Array.isArray(res.modality) ? res.modality.map((m) => m.code) : [];
        const modBadges = mods
          .map((code) => `<span class="pill pill-info">${escapeHtml(code)}</span>`)
          .join(" ");
        const subjectRef = res.subject && res.subject.reference ? res.subject.reference : "-";
        return `
          <tr>
            <td class="mono cell-wrap">${escapeHtml(res.id)}</td>
            <td class="mono cell-wrap">${escapeHtml(subjectRef)}</td>
            <td>${modBadges || "-"}</td>
            <td class="mono">${escapeHtml(res.started || "-")}</td>
            <td class="mono">${escapeHtml(res.numberOfSeries ?? 0)} / ${escapeHtml(res.numberOfInstances ?? 0)}</td>
            <td>${escapeHtml(res.description || "-")}</td>
            <td>
              <button type="button" class="btn btn-primary btn-sm" data-open-study="${escapeHtml(res.id)}">Chi tiết</button>
            </td>
          </tr>`;
      })
      .join("");
  }

  async function loadStudies(url = null, inspect = true) {
    const target = url || buildStudyQueryUrl();
    try {
      const { response, data } = await apiFetchJson(target, {}, inspect);
      if (response.ok) {
        renderStudyTable(data);
      } else {
        el("studyTableBody").innerHTML =
          `<tr><td colspan="7" class="empty-cell text-err">Lỗi HTTP ${response.status} — xem chi tiết trong JSON Inspector.</td></tr>`;
      }
    } catch (err) {
      el("studyTableBody").innerHTML =
        `<tr><td colspan="7" class="empty-cell text-err">Lỗi tải ImagingStudy: ${escapeHtml(err.message)}</td></tr>`;
    }
  }

  function extractObjectKey(instance) {
    if (!instance || !Array.isArray(instance.extension)) return "-";
    const found = instance.extension.find((ext) => ext.url === OBJECT_KEY_EXT_URL);
    return found && found.valueString ? found.valueString : "-";
  }

  function renderInstanceRows(instances) {
    return instances
      .map((inst) => `
        <tr>
          <td class="mono">${escapeHtml(inst.number ?? "-")}</td>
          <td class="mono cell-wrap">${escapeHtml(inst.uid || "-")}</td>
          <td class="mono cell-wrap">${escapeHtml(inst.sopClass && inst.sopClass.code ? inst.sopClass.code : "-")}</td>
          <td class="mono cell-wrap">${escapeHtml(extractObjectKey(inst))}</td>
        </tr>`)
      .join("");
  }

  function renderStudyDetail(study) {
    const panel = el("studyDetailPanel");
    panel.classList.remove("hidden");
    el("studyDetailUid").textContent = study.id || "-";

    const mods = Array.isArray(study.modality) ? study.modality.map((m) => m.code).join(", ") : "-";
    const accession = Array.isArray(study.identifier)
      ? study.identifier.find(
          (i) => i.type && Array.isArray(i.type.coding) && i.type.coding.some((c) => c.code === "ACSN")
        )
      : null;

    el("studyDetailMeta").innerHTML = `
      <div class="meta-item"><span class="k">Status</span><span class="v">${escapeHtml(study.status || "-")}</span></div>
      <div class="meta-item"><span class="k">Subject</span><span class="v mono">${escapeHtml(study.subject ? study.subject.reference : "-")}</span></div>
      <div class="meta-item"><span class="k">Modality</span><span class="v">${escapeHtml(mods)}</span></div>
      <div class="meta-item"><span class="k">Started</span><span class="v mono">${escapeHtml(study.started || "-")}</span></div>
      <div class="meta-item"><span class="k">Accession Number</span><span class="v mono">${escapeHtml(accession ? accession.value : "-")}</span></div>
      <div class="meta-item"><span class="k">Series / Instances</span><span class="v mono">${escapeHtml(study.numberOfSeries ?? 0)} / ${escapeHtml(study.numberOfInstances ?? 0)}</span></div>
    `;

    const container = el("studySeriesContainer");
    container.innerHTML = "";
    const seriesList = Array.isArray(study.series) ? study.series : [];

    for (const ser of seriesList) {
      const card = document.createElement("div");
      card.className = "series-card";

      const instances = Array.isArray(ser.instance) ? ser.instance : [];
      const hasMore = instances.length > DEFAULT_INSTANCE_PREVIEW;
      const shown = hasMore ? instances.slice(0, DEFAULT_INSTANCE_PREVIEW) : instances;

      card.innerHTML = `
        <div class="series-head">
          <div>
            <span class="series-title">Series #${escapeHtml(ser.number ?? "-")}</span>
            <span class="pill pill-info">${escapeHtml(ser.modality && ser.modality.code ? ser.modality.code : "-")}</span>
            <span class="muted small">${escapeHtml(ser.description || "")}</span>
          </div>
          <span class="muted mono small">${escapeHtml(ser.uid || "-")} (${instances.length} instances)</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>#</th>
                <th>SOP Instance UID</th>
                <th>SOP Class</th>
                <th>MinIO Object Key (Extension)</th>
              </tr>
            </thead>
            <tbody>${renderInstanceRows(shown)}</tbody>
          </table>
        </div>
      `;

      if (hasMore) {
        const toggleBtn = document.createElement("button");
        toggleBtn.type = "button";
        toggleBtn.className = "btn btn-secondary btn-sm mt-8";
        let expanded = false;
        toggleBtn.textContent = `Hiển thị toàn bộ ${instances.length} lát cắt`;
        toggleBtn.addEventListener("click", () => {
          expanded = !expanded;
          const tbody = card.querySelector("tbody");
          tbody.innerHTML = renderInstanceRows(
            expanded ? instances : instances.slice(0, DEFAULT_INSTANCE_PREVIEW)
          );
          toggleBtn.textContent = expanded
            ? `Thu gọn về ${DEFAULT_INSTANCE_PREVIEW} lát cắt đầu`
            : `Hiển thị toàn bộ ${instances.length} lát cắt`;
        });
        card.appendChild(toggleBtn);
      }

      container.appendChild(card);
    }
  }

  async function loadStudyDetail(studyUid, scrollIntoView = false) {
    const url = `/fhir/ImagingStudy/${encodeURIComponent(studyUid)}`;
    try {
      const { response, data } = await apiFetchJson(url);
      if (response.ok) {
        renderStudyDetail(data);
        if (scrollIntoView) {
          el("studyDetailPanel").scrollIntoView({ behavior: "smooth", block: "start" });
        }
      }
    } catch (err) {
      setInspector("GET", url, "ERR", "", 0, { error: err.message });
    }
  }

  function setupSearchHandlers() {
    el("btnRefreshStatus").addEventListener("click", refreshStatus);

    el("patientSearchForm").addEventListener("submit", (e) => {
      e.preventDefault();
      loadPatients();
    });
    el("btnPatientReset").addEventListener("click", () => {
      el("patientIdentifier").value = "";
      el("patientCount").value = "20";
      loadPatients();
    });
    el("btnPatientPrev").addEventListener("click", () => {
      if (state.patientLinks.prev) loadPatients(state.patientLinks.prev);
    });
    el("btnPatientNext").addEventListener("click", () => {
      if (state.patientLinks.next) loadPatients(state.patientLinks.next);
    });

    el("patientTableBody").addEventListener("click", (event) => {
      const filterBtn = event.target.closest("[data-filter-patient]");
      if (filterBtn) {
        const pid = filterBtn.getAttribute("data-filter-patient");
        el("studyPatientFilter").value = `Patient/${pid}`;
        loadStudies();
        el("studySection").scrollIntoView({ behavior: "smooth", block: "start" });
        return;
      }
      const inspectBtn = event.target.closest("[data-inspect-patient]");
      if (inspectBtn) {
        const pid = inspectBtn.getAttribute("data-inspect-patient");
        apiFetchJson(`/fhir/Patient/${encodeURIComponent(pid)}`);
      }
    });

    el("studySearchForm").addEventListener("submit", (e) => {
      e.preventDefault();
      loadStudies();
    });
    el("btnStudyReset").addEventListener("click", () => {
      el("studyPatientFilter").value = "";
      el("studyModalityFilter").value = "";
      el("studyStartedFilter").value = "";
      el("studyCount").value = "20";
      loadStudies();
    });
    el("btnStudyPrev").addEventListener("click", () => {
      if (state.studyLinks.prev) loadStudies(state.studyLinks.prev);
    });
    el("btnStudyNext").addEventListener("click", () => {
      if (state.studyLinks.next) loadStudies(state.studyLinks.next);
    });

    el("studyTableBody").addEventListener("click", (event) => {
      const openBtn = event.target.closest("[data-open-study]");
      if (!openBtn) return;
      const uid = openBtn.getAttribute("data-open-study");
      if (uid) loadStudyDetail(uid, true);
    });

    el("btnCloseStudyDetail").addEventListener("click", () => {
      el("studyDetailPanel").classList.add("hidden");
    });

    el("btnCopyJson").addEventListener("click", async () => {
      const btn = el("btnCopyJson");
      try {
        await navigator.clipboard.writeText(state.lastJsonText);
        const orig = btn.textContent;
        btn.textContent = "Đã sao chép!";
        setTimeout(() => (btn.textContent = orig), 1500);
      } catch {
        const orig = btn.textContent;
        btn.textContent = "Không sao chép được";
        setTimeout(() => (btn.textContent = orig), 1500);
      }
    });
  }

  async function init() {
    setupIngestHandlers();
    setupSearchHandlers();
    await refreshStatus();
    await Promise.all([loadPatients(null, false), loadStudies(null, true)]);
  }

  document.addEventListener("DOMContentLoaded", init);
})();
