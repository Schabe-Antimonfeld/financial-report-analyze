"use strict";
/**
 * 研报观点 · 数据管理台前端。
 *
 * 纯原生 JS，无打包步骤：所有请求同源、带 HttpOnly 会话 Cookie；页面内不出现
 * 管理令牌。动态内容一律经 esc() 转义后写入 DOM，避免把研报正文当 HTML 执行。
 */
(() => {
  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => Array.from(document.querySelectorAll(selector));

  const state = {
    options: null,
    overview: null,
    view: "overview",
    files: [],
    queueKind: "report_metadata",
    queuePage: 1,
    queueData: null,
    libPage: 1,
    libData: null,
    datasetPage: 1,
    datasetData: null,
    datasetSelected: new Set(),
    report: null,
    viewer: null,
  };

  const VIEW_META = {
    overview: { title: "概览", sub: "数据规模与待清洗数量" },
    ingest: { title: "数据录入", sub: "上传原文、登记版本并触发解析" },
    dataset: { title: "资料目录", sub: "直接管理 data 目录：扫描、导入、删除与库内对账" },
    clean: { title: "数据清洗", sub: "按口径复核元数据、观点与证据" },
    library: { title: "原文库", sub: "查看任意原文的完整文件并重新解析" },
    audit: { title: "操作日志", sub: "最近的管理端改动记录" },
  };

  const DATASET_STATUS = {
    synced: ["已同步", "ok"],
    missing: ["待导入", "warn"],
    changed: ["内容已变", "accent"],
    db_only: ["库内残留", "danger"],
  };

  const DIRECTION_BADGE = {
    bullish: ["看多", "ok"],
    bearish: ["看空", "danger"],
    range: ["震荡", "warn"],
  };
  const STATEMENT_BADGE = {
    unconditional: ["无条件", "accent"],
    conditional: ["条件", "warn"],
    scenario: ["情景", "warn"],
    none: ["无观点", "muted"],
  };
  const REVIEW_BADGE = {
    recognized: ["已识别", "ok"],
    unresolved: ["未解决", "warn"],
    review: ["待复核", "danger"],
  };
  const STATUS_BADGE = {
    inserted: ["新增", "ok"],
    updated: ["新版本", "accent"],
    skipped: ["已存在", "muted"],
    failed: ["失败", "danger"],
  };

  // ------------------------------------------------------------------ 工具

  const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

  function esc(value) {
    return String(value === null || value === undefined ? "" : value).replace(
      /[&<>"']/g,
      (char) => ESCAPES[char]
    );
  }

  function bytes(size) {
    if (size === null || size === undefined) return "—";
    const units = ["B", "KB", "MB", "GB"];
    let value = Number(size);
    let index = 0;
    while (value >= 1024 && index < units.length - 1) {
      value /= 1024;
      index += 1;
    }
    return `${value >= 10 || index === 0 ? Math.round(value) : value.toFixed(1)} ${units[index]}`;
  }

  function shortHash(hash) {
    return hash ? String(hash).slice(0, 12) : "—";
  }

  function number(value) {
    return value === null || value === undefined ? "0" : Number(value).toLocaleString("zh-CN");
  }

  function tag(label, tone) {
    return `<span class="badge-tag ${tone || ""}">${esc(label)}</span>`;
  }

  function directionTag(value) {
    const entry = DIRECTION_BADGE[value];
    return entry ? tag(entry[0], entry[1]) : tag("无方向", "muted");
  }

  function statementTag(value) {
    const entry = STATEMENT_BADGE[value];
    return entry ? tag(entry[0], entry[1]) : tag(value || "—", "muted");
  }

  function reviewTag(value) {
    const entry = REVIEW_BADGE[value];
    return entry ? tag(entry[0], entry[1]) : tag(value || "—", "muted");
  }

  function statusTag(value) {
    const entry = STATUS_BADGE[value];
    return entry ? tag(entry[0], entry[1]) : tag(value || "—", "muted");
  }

  function optionsOf(key) {
    const list = (state.options && state.options[key]) || [];
    return list.map((item) => `<option value="${esc(item.value)}">${esc(item.label)}</option>`).join("");
  }

  function selectOptions(key, current) {
    const list = (state.options && state.options[key]) || [];
    return list
      .map(
        (item) =>
          `<option value="${esc(item.value)}"${item.value === current ? " selected" : ""}>${esc(
            item.label
          )}</option>`
      )
      .join("");
  }

  function toast(message, tone) {
    const el = $("#toast");
    el.textContent = message;
    el.className = "toast" + (tone ? " " + tone : "");
    el.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => {
      el.hidden = true;
    }, 3600);
  }

  class ApiError extends Error {
    constructor(message, code) {
      super(message);
      this.code = code;
    }
  }

  async function api(path, init) {
    const config = Object.assign({ credentials: "same-origin", headers: {} }, init || {});
    if (config.body && !(config.body instanceof FormData)) {
      config.headers["Content-Type"] = "application/json";
      config.body = JSON.stringify(config.body);
    }
    let response;
    try {
      response = await fetch(path, config);
    } catch (error) {
      throw new ApiError("无法连接服务，请确认后端已启动", "network");
    }
    const type = response.headers.get("content-type") || "";
    const payload = type.includes("application/json") ? await response.json() : await response.text();
    if (response.status === 401) {
      showLogin("登录已过期，请重新登录");
      throw new ApiError("登录已过期", "unauthorized");
    }
    if (!response.ok) {
      const detail = payload && payload.detail ? payload.detail : response.statusText;
      throw new ApiError(typeof detail === "string" ? detail : "请求失败", payload && payload.error);
    }
    return payload;
  }

  // ------------------------------------------------------------------ 登录

  function showLogin(message) {
    $("#shell").hidden = true;
    $("#login").hidden = false;
    const error = $("#login-error");
    if (message) {
      error.textContent = message;
      error.hidden = false;
    } else {
      error.hidden = true;
    }
    const input = $("#login-token");
    if (!input.value) input.focus();
  }

  function showShell() {
    $("#login").hidden = true;
    $("#shell").hidden = false;
  }

  async function login(event) {
    event.preventDefault();
    const button = $("#login-submit");
    const token = $("#login-token").value.trim();
    if (!token) return;
    button.disabled = true;
    button.textContent = "登录中…";
    try {
      await api("/admin/session", { method: "POST", body: { token } });
      $("#login-token").value = "";
      showShell();
      await startConsole();
      toast("已登录", "ok");
    } catch (error) {
      $("#login-error").textContent = error.message;
      $("#login-error").hidden = false;
    } finally {
      button.disabled = false;
      button.textContent = "登录";
    }
  }

  async function logout() {
    try {
      await api("/admin/session", { method: "DELETE" });
    } catch (error) {
      /* 会话已失效也照常回到登录页 */
    }
    showLogin();
  }

  async function guard(fn) {
    try {
      return await fn();
    } catch (error) {
      if (error && error.code === "unauthorized") return undefined;
      toast(error.message || "操作失败", "error");
      return undefined;
    }
  }

  // ------------------------------------------------------------------ 概览

  function renderOverview() {
    const data = state.overview;
    if (!data) return;
    const totals = data.totals || {};
    const cards = [
      ["原文篇数", totals.articles, `${number(totals.versions)} 个版本`],
      ["报告数", totals.reports, `关联 ${number(totals.contents)} 份内容`],
      ["观点数", totals.opinions, `证据 ${number(totals.evidence)} 条`],
      ["待清洗", sumQueues(data.queues), "按下方队列拆分"],
    ];
    $("#stat-grid").innerHTML = cards
      .map(
        ([label, value, note]) => `
        <div class="stat">
          <span>${esc(label)}</span>
          <strong>${number(value)}</strong>
          <em>${esc(note)}</em>
        </div>`
      )
      .join("");

    const queueKinds = (state.options && state.options.queue_kinds) || [];
    $("#queue-grid").innerHTML = queueKinds
      .map((kind) => {
        const count = (data.queues && data.queues[kind.value]) || 0;
        return `
        <button class="queue-card${count === 0 ? " done" : ""}" data-action="open-queue" data-kind="${esc(
          kind.value
        )}">
          <span class="q-label">${esc(kind.label)}</span>
          <span class="q-count">${number(count)}</span>
        </button>`;
      })
      .join("");

    const pending = sumQueues(data.queues);
    const badge = $("#nav-badge-clean");
    badge.textContent = pending;
    badge.hidden = pending === 0;
    $("#conn-dot").className = "dot ok";
    $("#conn-text").textContent = "数据库已连接";
  }

  function sumQueues(queues) {
    return Object.values(queues || {}).reduce((total, value) => total + Number(value || 0), 0);
  }

  async function loadOverview() {
    state.overview = await api("/admin/overview");
    renderOverview();
  }

  // ------------------------------------------------------------------ 录入

  function renderFiles() {
    const list = $("#file-list");
    if (!state.files.length) {
      list.innerHTML = "";
      return;
    }
    list.innerHTML = state.files
      .map(
        (file, index) => `
        <li>
          <span class="file-name">${esc(file.name)}</span>
          <span class="file-size">${bytes(file.size)}</span>
          <button class="icon-btn" data-action="remove-file" data-index="${index}" aria-label="移除">✕</button>
        </li>`
      )
      .join("");
    $("#inp-path").disabled = state.files.length > 1;
  }

  function addFiles(fileList) {
    const suffixes = (state.options && state.options.upload_suffixes) || [".pdf", ".html", ".htm", ".png"];
    const maxBytes = (state.options && state.options.max_upload_bytes) || 0;
    let rejected = 0;
    Array.from(fileList).forEach((file) => {
      const name = file.name.toLowerCase();
      if (!suffixes.some((suffix) => name.endsWith(suffix))) {
        rejected += 1;
        return;
      }
      if (maxBytes && file.size > maxBytes) {
        rejected += 1;
        return;
      }
      if (!state.files.some((item) => item.name === file.name && item.size === file.size)) {
        state.files.push(file);
      }
    });
    renderFiles();
    if (rejected) {
      toast(`已忽略 ${rejected} 个不支持或超限的文件`, "error");
      return;
    }
    const limit = (state.options && state.options.max_files_per_request) || 20;
    if (state.files.length > limit) {
      state.files = state.files.slice(0, limit);
      toast(`一次最多上传 ${limit} 个文件`, "error");
    }
  }

  async function uploadFiles() {
    if (!state.files.length) {
      toast("请先选择文件", "error");
      return;
    }
    const button = $("#btn-upload");
    button.disabled = true;
    button.innerHTML = '<span class="spin"></span>上传中…';
    try {
      const form = new FormData();
      state.files.forEach((file) => form.append("files", file, file.name));
      const institution = $("#inp-institution").value.trim();
      const collected = $("#inp-collected").value;
      const relative = $("#inp-path").value.trim();
      if (institution) form.append("institution", institution);
      if (collected) form.append("collected_on", collected);
      if (relative) form.append("relative_path", relative);
      form.append("write_to_disk", $("#inp-write-disk").checked ? "true" : "false");
      const result = await api("/admin/articles", { method: "POST", body: form });
      renderUploadResults(result);
      state.files = [];
      renderFiles();
      $("#inp-path").value = "";
      toast(`上传完成：成功 ${result.succeeded}，跳过 ${result.skipped}，失败 ${result.failed}`, result.failed ? "error" : "ok");
      await loadOverview();
    } finally {
      button.disabled = false;
      button.textContent = "上传并入库";
    }
  }

  function renderUploadResults(result) {
    const items = result.items || [];
    $("#upload-summary").textContent = result.count
      ? `共 ${result.count} 个，成功 ${result.succeeded}，跳过 ${result.skipped}，失败 ${result.failed}`
      : "";
    if (!items.length) {
      $("#upload-results").className = "empty";
      $("#upload-results").textContent = "还没有上传记录";
      return;
    }
    $("#upload-results").className = "";
    $("#upload-results").innerHTML = `
      <div class="table-wrap">
        <table>
          <thead><tr><th>文件</th><th>状态</th><th>格式</th><th>文章</th><th>指纹</th><th>操作</th></tr></thead>
          <tbody>
            ${items
              .map((item) => {
                const id = item.article_id;
                const actions = id
                  ? `<div class="form-row">
                       <button class="tiny ghost" data-action="analyze" data-id="${id}" data-dry="1">解析预览</button>
                       <button class="tiny primary" data-action="analyze" data-id="${id}" data-dry="0">解析入库</button>
                     </div>`
                  : "";
                const detail = item.detail
                  ? `<div class="inline-note">${esc(item.detail)}</div>`
                  : item.format_issue
                  ? `<div class="inline-note">问题码：${esc(item.format_issue)}</div>`
                  : "";
                return `<tr>
                  <td><div>${esc(item.filename || item.relative_path || "—")}</div>
                    <div class="inline-note mono">${esc(item.relative_path || "")}</div></td>
                  <td>${statusTag(item.status)}${detail}</td>
                  <td>${esc(item.format || "—")}</td>
                  <td class="num">${id ? "#" + id : "—"}</td>
                  <td class="mono">${esc(shortHash(item.content_hash))}</td>
                  <td>${actions}</td>
                </tr>`;
              })
              .join("")}
          </tbody>
        </table>
      </div>`;
  }

  async function analyzeArticle(articleId, dryRun) {
    toast(dryRun ? "正在解析（预览）…" : "正在解析并写库…");
    const wasClean = state.view === "clean";
    const result = await guard(() =>
      api(`/admin/articles/${articleId}/analyze?dry_run=${dryRun ? "true" : "false"}`, { method: "POST" })
    );
    if (!result) return;
    if (state.view !== "ingest") await switchView("ingest");
    renderAnalysis(result, dryRun);
    if (!dryRun) {
      await loadOverview();
      if (wasClean) await loadQueue(state.queueKind, state.queuePage, false);
    }
  }

  function renderAnalysis(result, dryRun) {
    const panel = $("#analysis-panel");
    panel.hidden = false;
    $("#analysis-title").textContent = `文章 #${result.article_id} · ${dryRun ? "解析预览" : "解析入库结果"}`;
    const metadata = result.metadata || {};
    const save = result.save_result;
    const scopes = result.scopes || [];
    const issues = result.issues || [];
    const stats = result.stats || {};
    $("#analysis-body").innerHTML = `
      <div class="report-meta-grid">
        <div class="kv">
          <div><span>机构</span><b>${esc(metadata.institution || "未识别")}</b></div>
          <div><span>标题</span><b>${esc(metadata.title || "未识别")}</b></div>
          <div><span>发布日期</span><b>${esc(metadata.published_on || "未知")} · ${esc(
      metadata.date_source || "—"
    )}</b></div>
        </div>
        <div class="kv">
          <div><span>格式 / 文本块</span><b>${esc(result.format || "—")} · ${number(stats.block_count)}</b></div>
          <div><span>模型调用</span><b>${number(stats.model_calls)}</b></div>
          <div><span>保存状态</span><b>${
            save
              ? statusTag(save.status) + (save.error_code ? " " + esc(save.error_code) : "")
              : tag("预览未写库", "muted")
          }</b></div>
        </div>
      </div>
      ${
        issues.length
          ? `<div class="notice">${issues
              .map((issue) => `${esc(issue.code)}${issue.detail ? "：" + esc(issue.detail) : ""}`)
              .join("；")}</div>`
          : ""
      }
      ${
        scopes.length
          ? `<div class="table-wrap" style="margin-top:14px">
              <table>
                <thead><tr><th>品种</th><th>合约</th><th>周期</th><th>方向</th><th>陈述</th><th>复核</th><th>证据</th></tr></thead>
                <tbody>${scopes
                  .map(
                    (scope) => `<tr>
                      <td>${esc(scope.product_id || "—")}</td>
                      <td>${esc(scope.contract || "—")}</td>
                      <td>${esc(scope.period_key || "—")}${
                      scope.period_definition ? `<div class="inline-note">${esc(scope.period_definition)}</div>` : ""
                    }</td>
                      <td>${directionTag(scope.direction)}</td>
                      <td>${statementTag(scope.statement_type)}</td>
                      <td>${reviewTag(scope.review_state)}</td>
                      <td class="num">${number(scope.evidence_count || (scope.evidence || []).length)}</td>
                    </tr>`
                  )
                  .join("")}</tbody>
              </table>
            </div>`
          : `<div class="empty">规则没有抽取到观点${dryRun ? "，可正式解析后查看" : ""}</div>`
      }`;
  }

  // ------------------------------------------------------------------ 清洗队列

  async function loadQueue(kind, page, refreshOverview) {
    state.queueKind = kind || state.queueKind;
    state.queuePage = page || 1;
    if (refreshOverview !== false) {
      await guard(loadOverview);
    }
    const data = await guard(() =>
      api(`/admin/queue/${state.queueKind}?page=${state.queuePage}&page_size=20`)
    );
    if (!data) return;
    state.queueData = data;
    renderQueueTabs();
    renderQueueTable(data);
    renderPager("#queue-pager", data, "queue-page");
  }

  function renderQueueTabs() {
    const kinds = (state.options && state.options.queue_kinds) || [];
    const counts = (state.overview && state.overview.queues) || {};
    $("#queue-tabs").innerHTML = kinds
      .map(
        (kind) => `
        <button class="queue-tab${kind.value === state.queueKind ? " active" : ""}"
                data-action="queue-kind" data-kind="${esc(kind.value)}">
          ${esc(kind.label)}<span class="count">${number(counts[kind.value] || 0)}</span>
        </button>`
      )
      .join("");
  }

  const QUEUE_TABLE = {
    report_metadata: {
      head: ["报告", "机构 / 标题", "发布日期", "观点数", "操作"],
      row: (item) => `
        <td class="num">#${esc(item.report_id)}<div class="inline-note">文章 #${esc(item.raw_article_id)}</div></td>
        <td><div>${esc(item.institution || "未识别")}</div>
            <div class="inline-note">${esc(item.title || "无标题")}</div></td>
        <td>${item.published_on ? esc(item.published_on) : tag("未知", "danger")}
            <div class="inline-note">${esc(item.date_source || "无来源")}${
        item.metadata_review ? " · 待复核" : ""
      }</div></td>
        <td class="num">${number(item.opinion_count)}</td>
        <td><button class="tiny primary" data-action="open-report" data-id="${esc(item.report_id)}">打开</button></td>`,
    },
    opinion_review: {
      head: ["观点", "品种 / 周期", "方向", "陈述", "复核状态", "报告", "操作"],
      row: (item) => `
        <td class="num">#${esc(item.opinion_id)}<div class="inline-note">${esc(item.sort_day || "")}</div></td>
        <td><div>${esc(item.product_id)}${item.contract_key ? " · " + esc(item.contract_key) : ""}</div>
            <div class="inline-note">${esc(item.period_key)}${item.period_definition ? " · " + esc(item.period_definition) : ""}</div></td>
        <td>${directionTag(item.direction)}</td>
        <td>${statementTag(item.statement_type)}</td>
        <td>${reviewTag(item.review_state)}
            <div class="inline-note">${esc(item.reason_code || "")}</div></td>
        <td>#${esc(item.report_id)}<div class="inline-note">${esc(item.institution || "")}</div></td>
        <td><button class="tiny primary" data-action="open-report" data-id="${esc(item.report_id)}" data-focus="${esc(
        item.opinion_id
      )}">打开</button></td>`,
    },
    article_format: {
      head: ["文章", "相对路径", "格式", "问题", "大小", "操作"],
      row: (item) => `
        <td class="num">#${esc(item.article_id)}</td>
        <td class="mono">${esc(item.relative_path)}</td>
        <td>${esc(item.file_format)}
            ${item.extension_mismatch ? tag("扩展名不符", "warn") : ""}</td>
        <td>${item.format_issue ? tag(item.format_issue, "danger") : tag("正常", "ok")}</td>
        <td class="num">${bytes(item.byte_size)}</td>
        <td><div class="form-row">
          <button class="tiny ghost" data-action="view-article" data-id="${esc(item.article_id)}">完整文件</button>
          <button class="tiny primary" data-action="analyze" data-id="${esc(item.article_id)}" data-dry="0">解析入库</button>
          ${
            item.report_count
              ? ""
              : `<button class="tiny danger" data-action="delete-article" data-id="${esc(
                  item.article_id
                )}">删除</button>`
          }
        </div></td>`,
    },
    failed_attempts: {
      head: ["文章", "相对路径", "状态", "错误码", "时间", "操作"],
      row: (item) => `
        <td class="num">#${esc(item.article_id)}</td>
        <td class="mono">${esc(item.relative_path)}</td>
        <td>${tag(item.status, "danger")}</td>
        <td>${esc(item.error_code || "—")}</td>
        <td class="nowrap">${esc(item.finished_at || item.started_at || "—")}</td>
        <td><div class="form-row">
          <button class="tiny ghost" data-action="view-article" data-id="${esc(item.article_id)}">完整文件</button>
          <button class="tiny primary" data-action="analyze" data-id="${esc(item.article_id)}" data-dry="1">解析预览</button>
        </div></td>`,
    },
    stale_evidence: {
      head: ["证据", "摘录", "品种 / 方向", "版本", "操作"],
      row: (item) => `
        <td class="num">#${esc(item.evidence_id)}<div class="inline-note">观点 #${esc(item.opinion_id)}</div></td>
        <td><span class="quote">${esc((item.quote || "").slice(0, 120))}${
        (item.quote || "").length > 120 ? "…" : ""
      }</span></td>
        <td>${esc(item.product_id || "—")} ${directionTag(item.direction)}</td>
        <td>${tag("旧版本", "warn")}<div class="inline-note mono">${esc(shortHash(item.content_hash))}</div></td>
        <td><div class="form-row">
          <button class="tiny primary" data-action="view-evidence" data-id="${esc(item.evidence_id)}">完整文件</button>
          <button class="tiny ghost" data-action="open-report" data-id="${esc(item.report_id)}">报告</button>
        </div></td>`,
    },
  };

  function renderQueueTable(data) {
    const spec = QUEUE_TABLE[data.kind];
    const wrap = $("#queue-table");
    if (!data.items || !data.items.length) {
      wrap.innerHTML = `<div class="table-empty">该队列暂无记录</div>`;
      return;
    }
    wrap.innerHTML = `
      <table>
        <thead><tr>${spec.head.map((title) => `<th>${esc(title)}</th>`).join("")}</tr></thead>
        <tbody>${data.items.map((item) => `<tr>${spec.row(item)}</tr>`).join("")}</tbody>
      </table>`;
  }

  function renderPager(selector, data, action) {
    const element = $(selector);
    if (!data || data.pages <= 1) {
      element.innerHTML = data && data.total ? `<span>共 ${number(data.total)} 条</span>` : "";
      return;
    }
    element.innerHTML = `
      <span>共 ${number(data.total)} 条 · 第 ${data.page}/${data.pages} 页</span>
      <button class="ghost tiny" data-action="${action}" data-page="${data.page - 1}" ${
      data.page <= 1 ? "disabled" : ""
    }>上一页</button>
      <button class="ghost tiny" data-action="${action}" data-page="${data.page + 1}" ${
      data.page >= data.pages ? "disabled" : ""
    }>下一页</button>`;
  }

  // ------------------------------------------------------------------ 报告抽屉

  async function openReport(reportId, focusOpinionId) {
    const detail = await guard(() => api(`/admin/reports/${reportId}`));
    if (!detail) return;
    state.report = detail;
    const report = detail.report;
    $("#drawer-title").textContent = `${report.institution || "未识别机构"} · ${report.title || "无标题"}`;
    $("#drawer-sub").textContent = `报告 #${report.report_id} · 文章 #${report.raw_article_id} · ${
      report.file_format
    } · ${bytes(report.byte_size)} · 指纹 ${shortHash(report.content_hash)}`;
    renderDrawerBody(detail, focusOpinionId);
    $("#drawer").hidden = false;
    $("#drawer-backdrop").hidden = false;
    if (focusOpinionId) {
      const target = document.getElementById("opinion-" + focusOpinionId);
      if (target) {
        target.scrollIntoView({ block: "center", behavior: "smooth" });
        target.focus({ preventScroll: true });
      }
    }
  }

  function closeDrawer() {
    $("#drawer").hidden = true;
    $("#drawer-backdrop").hidden = true;
    state.report = null;
  }

  function renderDrawerBody(detail, focusOpinionId) {
    const report = detail.report;
    const opinions = detail.opinions || [];
    const attempts = detail.attempts || [];
    const body = $("#drawer-body");
    body.innerHTML = `
      <div class="panel">
        <div class="panel-head">
          <h2>报告元数据</h2>
          <div class="detail-head-actions">
            <button class="tiny ghost" data-action="view-article" data-id="${esc(report.raw_article_id)}">完整源文件</button>
            <button class="tiny ghost" data-action="analyze" data-id="${esc(report.raw_article_id)}" data-dry="0">重新解析</button>
          </div>
        </div>
        <div class="report-meta-grid">
          <label class="field"><span>机构</span>
            <input id="meta-institution" value="${esc(report.institution || "")}" maxlength="128"></label>
          <label class="field"><span>标题</span>
            <input id="meta-title" value="${esc(report.title || "")}" maxlength="2000"></label>
          <label class="field"><span>发布日期</span>
            <input id="meta-date" type="date" value="${esc(report.published_on || "")}"></label>
          <label class="field"><span>日期来源</span>
            <select id="meta-source">${selectOptions("date_sources", report.date_source || "")}</select></label>
        </div>
        <div class="row-end">
          <label class="check"><input type="checkbox" id="meta-reviewed" ${
            report.metadata_review ? "" : "checked"
          }> 已复核</label>
          <button class="primary" data-action="save-meta" data-id="${esc(report.report_id)}">保存元数据</button>
        </div>
        <p class="inline-note" style="margin-top:8px">修改发布日期会同步该报告全部观点的排序日，趋势图按新日期统计。</p>
      </div>

      <div class="panel">
        <div class="panel-head">
          <h2>观点（${opinions.length}）</h2>
          <span class="muted">方向与陈述类型按研报原文人工确认</span>
        </div>
        <div style="display:grid;gap:12px">
          ${
            opinions.length
              ? opinions.map((opinion) => renderOpinionCard(opinion, String(opinion.opinion_id) === String(focusOpinionId))).join("")
              : `<div class="empty">这份报告还没有观点</div>`
          }
        </div>
      </div>

      <div class="panel">
        <div class="panel-head"><h2>解析记录</h2></div>
        ${
          attempts.length
            ? `<div class="table-wrap"><table>
                <thead><tr><th>分析号</th><th>状态</th><th>错误码</th><th>观点数</th><th>开始</th><th>结束</th></tr></thead>
                <tbody>${attempts
                  .map(
                    (attempt) => `<tr>
                      <td class="num">#${esc(attempt.attempt_id)}</td>
                      <td>${tag(attempt.status, attempt.status === "saved" ? "ok" : "warn")}</td>
                      <td>${esc(attempt.error_code || "—")}</td>
                      <td class="num">${number(attempt.result_count)}</td>
                      <td class="nowrap">${esc(attempt.started_at || "—")}</td>
                      <td class="nowrap">${esc(attempt.finished_at || "—")}</td>
                    </tr>`
                  )
                  .join("")}</tbody>
              </table></div>`
            : `<div class="empty">没有解析记录</div>`
        }
      </div>`;
  }

  function renderOpinionCard(opinion, highlight) {
    const evidence = opinion.evidence || [];
    return `
      <div class="opinion-card" id="opinion-${esc(opinion.opinion_id)}"
           style="${highlight ? "border-color:var(--accent);box-shadow:0 0 0 3px rgba(47,107,255,.12)" : ""}">
        <div class="opinion-top">
          <div class="opinion-key">${esc(opinion.product_id)}${
      opinion.contract_key ? " · " + esc(opinion.contract_key) : ""
    } <small>${esc(opinion.period_key)}</small></div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            ${directionTag(opinion.direction)} ${statementTag(opinion.statement_type)} ${reviewTag(
      opinion.review_state
    )}
            ${tag("证据 " + evidence.length, "muted")}
          </div>
        </div>
        <div class="opinion-form">
          <label class="field"><span>方向</span>
            <select id="op-direction-${esc(opinion.opinion_id)}">
              <option value="">（无方向）</option>
              ${selectOptions("directions", opinion.direction || "")}
            </select></label>
          <label class="field"><span>陈述类型</span>
            <select id="op-statement-${esc(opinion.opinion_id)}">
              ${selectOptions("statement_types", opinion.statement_type || "none")}
            </select></label>
          <label class="field"><span>复核状态</span>
            <select id="op-review-${esc(opinion.opinion_id)}">
              ${selectOptions("review_states", opinion.review_state || "unresolved")}
            </select></label>
          <label class="field"><span>期限口径</span>
            <input id="op-definition-${esc(opinion.opinion_id)}" value="${esc(
      opinion.period_definition || ""
    )}" maxlength="128" placeholder="<=1w"></label>
        </div>
        ${
          opinion.outlook_text
            ? `<div class="inline-note">观点原文：${esc(opinion.outlook_text.slice(0, 200))}</div>`
            : ""
        }
        <div class="evidence-list">
          ${
            evidence.length
              ? evidence.map((item) => renderEvidenceRow(item)).join("")
              : `<div class="inline-note">这条观点没有证据，建议删除或补跑解析。</div>`
          }
        </div>
        <div class="row-end">
          <button class="tiny danger" data-action="delete-opinion" data-id="${esc(opinion.opinion_id)}" data-report="${esc(
      opinion.report_id
    )}">删除观点</button>
          <button class="tiny primary" data-action="save-opinion" data-id="${esc(opinion.opinion_id)}" data-report="${esc(
      opinion.report_id
    )}">保存观点</button>
        </div>
      </div>`;
  }

  function renderEvidenceRow(item) {
    const location = item.location || {};
    const bits = [];
    if (location.page !== undefined && location.page !== null) bits.push(`第 ${location.page} 页`);
    if (location.heading_path && location.heading_path.length)
      bits.push(location.heading_path.map(esc).join(" / "));
    if (location.char_start !== undefined) bits.push(`字符 ${location.char_start}–${location.char_end}`);
    if (item.contract) bits.push(`合约 ${esc(item.contract)}`);
    return `
      <div class="evidence-row">
        <div class="ev-quote">“${esc(item.quote || "")}”</div>
        <div class="ev-meta">
          ${tag(item.kind || "证据", "accent")}
          ${tag(item.rule_id || "—", "muted")}
          ${item.is_current_version ? "" : tag("旧版本", "warn")}
          ${bits.length ? `<span class="inline-note">${bits.join(" · ")}</span>` : ""}
        </div>
        <div class="ev-actions">
          <button class="tiny primary" data-action="view-evidence" data-id="${esc(item.evidence_id)}">完整源文件</button>
          <button class="tiny ghost" data-action="copy-quote" data-quote="${esc(item.quote || "")}">复制摘录</button>
        </div>
      </div>`;
  }

  async function saveMetadata(reportId) {
    const assigned = {
      institution: $("#meta-institution").value.trim() || null,
      title: $("#meta-title").value.trim() || null,
      published_on: $("#meta-date").value || null,
      date_source: $("#meta-source").value || null,
      metadata_review: !$("#meta-reviewed").checked,
    };
    const result = await guard(() =>
      api(`/admin/reports/${reportId}`, { method: "PATCH", body: assigned })
    );
    if (!result) return;
    toast("元数据已保存", "ok");
    await openReport(reportId);
    await loadOverview();
    if (state.view === "clean") await loadQueue(state.queueKind, 1, false);
  }

  async function saveOpinion(opinionId, reportId) {
    const assigned = {
      direction: $("#op-direction-" + opinionId).value || null,
      statement_type: $("#op-statement-" + opinionId).value,
      review_state: $("#op-review-" + opinionId).value,
      period_definition: $("#op-definition-" + opinionId).value.trim() || null,
    };
    const result = await guard(() =>
      api(`/admin/opinions/${opinionId}`, { method: "PATCH", body: assigned })
    );
    if (!result) return;
    toast("观点已保存", "ok");
    await openReport(reportId);
    await loadOverview();
    if (state.view === "clean") await loadQueue(state.queueKind, state.queuePage, false);
  }

  async function deleteOpinion(opinionId, reportId) {
    if (!window.confirm("删除这条观点？其证据会一并删除，且不可撤销。")) return;
    const result = await guard(() =>
      api(`/admin/opinions/${opinionId}`, { method: "DELETE" })
    );
    if (!result) return;
    toast("观点已删除", "ok");
    await openReport(reportId);
    await loadOverview();
    if (state.view === "clean") await loadQueue(state.queueKind, state.queuePage, false);
  }

  async function deleteArticle(articleId) {
    if (
      !window.confirm(
        "删除这篇原文及其版本记录？只有未被报告或证据引用时才能删除，删除后不可撤销。"
      )
    ) {
      return;
    }
    const result = await guard(() =>
      api(`/admin/articles/${articleId}`, { method: "DELETE" })
    );
    if (!result) return;
    toast("原文已删除", "ok");
    await loadOverview();
    if (state.view === "library") await loadLibrary(state.libPage);
    if (state.view === "clean") await loadQueue(state.queueKind, state.queuePage, false);
  }

  // ------------------------------------------------------------------ 源文件查看器

  function viewerUrl(kind, id, params) {
    const base =
      kind === "evidence"
        ? `/admin/evidence/${id}/file`
        : `/admin/articles/${id}/file`;
    const search = new URLSearchParams(params || {});
    return base + (search.toString() ? "?" + search.toString() : "");
  }

  async function openArticleViewer(articleId) {
    const detail = await guard(() => api(`/admin/articles/${articleId}`));
    if (!detail) return;
    openViewer({
      kind: "article",
      id: articleId,
      title: detail.filename,
      subtitle: `${detail.relative_path} · ${detail.file_format} · ${bytes(
        detail.byte_size
      )} · ${detail.format_issue ? "格式问题：" + detail.format_issue : "格式正常"}`,
      format: detail.file_format,
      quote: "",
      detail,
    });
  }

  async function openEvidenceViewer(evidenceId) {
    const detail = await guard(() => api(`/admin/evidence/${evidenceId}`));
    if (!detail) return;
    openViewer({
      kind: "evidence",
      id: evidenceId,
      title: detail.filename,
      subtitle: `${detail.relative_path} · ${detail.file_format} · ${bytes(
        detail.byte_size
      )} · ${detail.is_current_version ? "当前版本" : "旧版本"}`,
      format: detail.file_format,
      quote: detail.quote || "",
      detail,
    });
  }

  function openViewer(config) {
    state.viewer = Object.assign({ render: false }, config);
    const viewer = $("#viewer");
    viewer.hidden = false;
    $("#viewer-title").textContent = state.viewer.title;
    $("#viewer-sub").textContent = state.viewer.subtitle || "";
    const downloadUrl =
      state.viewer.downloadUrl ||
      viewerUrl(state.viewer.kind, state.viewer.id, { mode: "download" });
    $("#viewer-download").href = downloadUrl;
    $("#viewer-download").setAttribute("download", "");
    const toggle = $("#viewer-toggle");
    toggle.hidden = state.viewer.format !== "html";
    toggle.textContent = state.viewer.render ? "源码视图" : "渲染视图";
    renderViewerStage();
    renderViewerSide();
  }

  function renderViewerStage() {
    const viewer = state.viewer;
    const stage = $("#viewer-stage");
    if (!viewer) return;
    let url =
      viewer.inlineUrl || viewerUrl(viewer.kind, viewer.id, { mode: "inline" });
    if (viewer.format === "html" && viewer.render) {
      url += (url.includes("?") ? "&" : "?") + "render=1";
    }
    if (viewer.format === "png" && !viewer.render) {
      stage.innerHTML = `<img src="${esc(url)}" alt="原文图片">`;
      return;
    }
    stage.innerHTML = `<iframe src="${esc(url)}" title="源文件" referrerpolicy="no-referrer"></iframe>`;
  }

  function renderViewerSide() {
    const viewer = state.viewer;
    const side = $("#viewer-side");
    if (!viewer) return;
    const detail = viewer.detail;
    const rows = [];
    if (detail) {
      rows.push(["相对路径", detail.relative_path]);
      rows.push(["格式 / 大小", `${detail.file_format} · ${bytes(detail.byte_size)}`]);
      rows.push(["版本指纹", shortHash(detail.content_hash)]);
      rows.push(["当前版本", detail.is_current_version ? "是" : "否（原文已更新）"]);
      if (detail.location && Object.keys(detail.location).length) {
        rows.push(["位置", JSON.stringify(detail.location)]);
      }
      if (detail.attachment_chain && detail.attachment_chain.length) {
        rows.push(["附件链", detail.attachment_chain.map((x) => x.relative_path || x).join(" → ")]);
      }
      rows.push(["同源证据", `${detail.sibling_count} 条`]);
    }
    side.innerHTML = `
      <div>
        <h4>证据摘录</h4>
        <div class="viewer-quote">${esc(viewer.quote || "（本次未附带摘录，可对照原文）")}</div>
      </div>
      ${
        rows.length
          ? `<div><h4>文件信息</h4><div class="kv">${rows
              .map(
                ([label, value]) =>
                  `<div><span>${esc(label)}</span><b>${esc(value)}</b></div>`
              )
              .join("")}</div></div>`
          : `<div class="inline-note">打开完整文件后可在左侧预览；下载按钮保存原始字节。</div>`
      }
      <div class="inline-note">HTML 默认以纯文本显示，避免执行第三方原文中的脚本；「渲染视图」在沙箱中渲染，仅用于定位段落。</div>`;
  }

  function closeViewer() {
    $("#viewer").hidden = true;
    $("#viewer-stage").innerHTML = "";
    state.viewer = null;
  }

  // ------------------------------------------------------------------ 资料目录

  async function loadDataset(page) {
    state.datasetPage = page || 1;
    const params = new URLSearchParams({ page: String(state.datasetPage), page_size: "50" });
    const query = $("#dataset-query").value.trim();
    const format = $("#dataset-format").value;
    const status = $("#dataset-status").value;
    if (query) params.set("query", query);
    if (format) params.set("file_format", format);
    if (status) params.set("status", status);
    const data = await guard(() => api(`/admin/dataset/files?${params.toString()}`));
    if (!data) return;
    state.datasetData = data;
    $("#dataset-root").textContent = data.root_exists
      ? data.root
      : data.root + "（目录不存在，上传时会自动创建）";
    renderDatasetStats(data);
    renderDatasetTable(data);
    renderPager("#dataset-pager", data, "dataset-page");
    renderDatasetSelection();
  }

  function renderDatasetStats(data) {
    const counts = data.counts || {};
    const chips = [
      ["磁盘文件", number(data.disk_total), ""],
      ["已同步", number(counts.synced), "ok"],
      ["待导入", number(counts.missing), "warn"],
      ["内容已变", number(counts.changed), "accent"],
      ["库内残留", number(counts.db_only), "danger"],
      ["磁盘总大小", bytes(data.disk_bytes), ""],
    ];
    $("#dataset-stats").innerHTML = chips
      .map(
        ([label, value, tone]) =>
          `<span class="chip ${tone}">${esc(label)}<b>${esc(value)}</b></span>`
      )
      .join("");
  }

  function renderDatasetTable(data) {
    const wrap = $("#dataset-table");
    if (!data.items.length) {
      wrap.innerHTML = `<div class="table-empty">目录里没有匹配的文件（先在 data 目录放入原文，或调整筛选）</div>`;
      return;
    }
    wrap.innerHTML = `
      <table>
        <thead>
          <tr>
            <th class="select-cell"><input type="checkbox" id="dataset-select-all" aria-label="全选本页"></th>
            <th>相对路径</th><th>格式</th><th>大小</th><th>修改时间</th><th>状态</th><th>操作</th>
          </tr>
        </thead>
        <tbody>
          ${data.items
            .map((item) => {
              const [label, tone] = DATASET_STATUS[item.status] || [item.status, "muted"];
              const path = item.relative_path;
              const actions = [];
              if (item.status === "missing" || item.status === "changed") {
                actions.push(
                  `<button class="tiny primary" data-action="dataset-import-one" data-path="${esc(path)}">${
                    item.status === "missing" ? "导入" : "更新"
                  }</button>`
                );
              } else if (item.status === "synced") {
                actions.push(
                  `<button class="tiny ghost" data-action="dataset-import-one" data-path="${esc(
                    path
                  )}">重新导入</button>`
                );
              }
              if (item.on_disk) {
                actions.push(
                  `<button class="tiny ghost" data-action="dataset-view" data-path="${esc(path)}">查看</button>`
                );
              }
              if (item.in_db) {
                actions.push(
                  `<button class="tiny ghost" data-action="view-article" data-id="${esc(
                    item.article_id
                  )}">库内</button>`
                );
              }
              actions.push(
                `<button class="tiny danger" data-action="dataset-delete-one" data-path="${esc(
                  path
                )}">删除</button>`
              );
              return `<tr>
                <td class="select-cell"><input type="checkbox" class="dataset-check" data-path="${esc(
                  path
                )}" aria-label="选择"></td>
                <td class="mono dataset-path">${esc(path)}</td>
                <td>${esc(item.file_format || "—")}</td>
                <td class="num">${item.on_disk ? bytes(item.disk_size) : "—"}</td>
                <td class="nowrap">${esc(item.modified_at || "—")}</td>
                <td>${tag(label, tone)}${
                  item.status === "changed"
                    ? `<div class="inline-note">${bytes(item.db_size)} → ${bytes(item.disk_size)}</div>`
                    : ""
                }${item.report_count ? `<div class="inline-note">${item.report_count} 份报告</div>` : ""}</td>
                <td><div class="form-row">${actions.join("")}</div></td>
              </tr>`;
            })
            .join("")}
        </tbody>
      </table>`;
  }

  function renderDatasetSelection() {
    const selected = state.datasetSelected;
    const count = selected.size;
    $("#dataset-batch").hidden = count === 0;
    $("#dataset-selected").textContent = `已选 ${count} 个`;
    $$("#dataset-table .dataset-check").forEach((box) => {
      box.checked = selected.has(box.dataset.path);
    });
    const all = $("#dataset-select-all");
    if (all) {
      const boxes = $$("#dataset-table .dataset-check");
      all.checked = boxes.length > 0 && boxes.every((box) => box.checked);
    }
  }

  async function importDatasetPaths(paths, dryRun) {
    if (!paths.length) {
      toast("请先选择要导入的文件", "error");
      return;
    }
    const result = await guard(() =>
      api("/admin/dataset/import", { method: "POST", body: { paths, dry_run: !!dryRun } })
    );
    if (!result) return;
    if (dryRun) {
      toast(`将导入 ${result.imported} 个文件`, "ok");
      return;
    }
    state.datasetSelected.clear();
    toast(
      `导入完成：写入 ${result.imported}，跳过 ${result.skipped}，失败 ${result.failed}`,
      result.failed ? "error" : "ok"
    );
    await loadDataset(state.datasetPage);
    await loadOverview();
  }

  async function syncDataset(status) {
    let total = 0;
    let emptyRounds = 0;
    for (let round = 0; round < 60; round += 1) {
      const result = await guard(() =>
        api("/admin/dataset/import", { method: "POST", body: { status, limit: 200 } })
      );
      if (!result) return;
      total += result.imported || 0;
      if (!result.remaining) break;
      if (!result.imported) {
        emptyRounds += 1;
        if (emptyRounds >= 2) break;
      }
      toast(`同步中：已完成 ${total} 个，剩余 ${result.remaining} 个…`);
    }
    toast(`同步完成：处理 ${total} 个文件`, "ok");
    await loadDataset(state.datasetPage);
    await loadOverview();
  }

  async function deleteDatasetPaths(paths) {
    if (!paths.length) {
      toast("请先选择要删除的文件", "error");
      return;
    }
    const deleteDb = $("#dataset-del-db").checked;
    const message = deleteDb
      ? `删除选中的 ${paths.length} 个文件？会同时删除库内副本，被报告引用的会自动跳过。`
      : `只删除磁盘上的 ${paths.length} 个文件？库内副本保留。`;
    if (!window.confirm(message)) return;
    const result = await guard(() =>
      api("/admin/dataset/delete", {
        method: "POST",
        body: { paths, delete_db: deleteDb, delete_file: true },
      })
    );
    if (!result) return;
    state.datasetSelected.clear();
    toast(
      `删除完成：成功 ${result.deleted}，被引用跳过 ${result.referenced}，失败 ${result.failed}`,
      result.failed || result.referenced ? "error" : "ok"
    );
    await loadDataset(state.datasetPage);
    await loadOverview();
  }

  function openDatasetViewer(path) {
    const name = String(path).split("/").pop() || path;
    const suffix = (name.split(".").pop() || "").toLowerCase();
    const format = suffix === "htm" ? "html" : suffix;
    const base = `/admin/dataset/file?path=${encodeURIComponent(path)}`;
    openViewer({
      kind: "dataset",
      id: 0,
      title: name,
      subtitle: path + " · 磁盘文件（" + (format || "未知") + "）",
      format,
      quote: "",
      inlineUrl: base + "&mode=inline",
      downloadUrl: base + "&mode=download",
    });
  }

  // ------------------------------------------------------------------ 原文库

  async function loadLibrary(page) {
    state.libPage = page || 1;
    const params = new URLSearchParams({ page: String(state.libPage), page_size: "20" });
    const query = $("#lib-query").value.trim();
    const format = $("#lib-format").value;
    if (query) params.set("query", query);
    if (format) params.set("file_format", format);
    if ($("#lib-issue").checked) params.set("issue_only", "true");
    const data = await guard(() => api(`/admin/articles?${params.toString()}`));
    if (!data) return;
    state.libData = data;
    const wrap = $("#lib-table");
    if (!data.items.length) {
      wrap.innerHTML = `<div class="table-empty">没有匹配的原文</div>`;
    } else {
      wrap.innerHTML = `
        <table>
          <thead><tr><th>文章</th><th>相对路径</th><th>格式</th><th>大小</th><th>采集日</th><th>机构提示</th><th>状态</th><th>操作</th></tr></thead>
          <tbody>${data.items
            .map(
              (item) => `<tr>
                <td class="num">#${esc(item.article_id)}</td>
                <td class="mono">${esc(item.relative_path)}</td>
                <td>${esc(item.file_format)}</td>
                <td class="num">${bytes(item.byte_size)}</td>
                <td class="nowrap">${esc(item.collected_on || "—")}</td>
                <td>${esc(item.institution_hint || "—")}</td>
                <td>${
                  item.format_issue
                    ? tag(item.format_issue, "danger")
                    : item.extension_mismatch
                    ? tag("扩展名不符", "warn")
                    : tag("正常", "ok")
                }</td>
                <td><div class="form-row">
                  <button class="tiny primary" data-action="view-article" data-id="${esc(item.article_id)}">完整文件</button>
                  <button class="tiny ghost" data-action="analyze" data-id="${esc(item.article_id)}" data-dry="1">解析预览</button>
                  <button class="tiny ghost" data-action="analyze" data-id="${esc(item.article_id)}" data-dry="0">解析入库</button>
                  ${
                    item.report_count
                      ? ""
                      : `<button class="tiny danger" data-action="delete-article" data-id="${esc(
                          item.article_id
                        )}">删除</button>`
                  }
                </div></td>
              </tr>`
            )
            .join("")}</tbody>
        </table>`;
    }
    renderPager("#lib-pager", data, "lib-page");
  }

  // ------------------------------------------------------------------ 操作日志

  async function loadAudit() {
    const data = await guard(() => api("/admin/audit?limit=100"));
    if (!data) return;
    const notice = $("#audit-notice");
    if (!data.table_ready) {
      notice.hidden = false;
      notice.innerHTML =
        "审计表尚未创建：请执行 <code>mysql -u root -p futures_reports &lt; backend/database/003_admin_audit.sql</code>，之后的改动会开始记录。";
    } else {
      notice.hidden = true;
    }
    const wrap = $("#audit-table");
    if (!data.items.length) {
      wrap.innerHTML = `<div class="table-empty">还没有改动记录</div>`;
      return;
    }
    wrap.innerHTML = `
      <table>
        <thead><tr><th>时间</th><th>动作</th><th>对象</th><th>操作人</th><th>变更</th></tr></thead>
        <tbody>${data.items
          .map((item) => {
            const changed = diff(item.before_json, item.after_json);
            return `<tr>
              <td class="nowrap">${esc(item.created_at || "—")}</td>
              <td>${esc(item.action)}</td>
              <td>${esc(item.target_kind)}${item.target_id ? " #" + esc(item.target_id) : ""}</td>
              <td>${esc(item.reviewer)}</td>
              <td><span class="small">${changed ? esc(changed) : "—"}</span></td>
            </tr>`;
          })
          .join("")}</tbody>
      </table>`;
  }

  function diff(before, after) {
    if (!after) return "删除";
    if (!before) return "新增";
    const keys = new Set([...Object.keys(before), ...Object.keys(after)]);
    const parts = [];
    keys.forEach((key) => {
      const left = before[key];
      const right = after[key];
      if (JSON.stringify(left) !== JSON.stringify(right) && right !== undefined) {
        parts.push(`${key}: ${formatValue(left)} → ${formatValue(right)}`);
      }
    });
    return parts.join("；");
  }

  function formatValue(value) {
    if (value === null || value === undefined) return "空";
    if (typeof value === "object") return JSON.stringify(value);
    const text = String(value);
    return text.length > 40 ? text.slice(0, 40) + "…" : text;
  }

  // ------------------------------------------------------------------ 视图切换

  async function switchView(view) {
    state.view = view;
    $$(".nav-item").forEach((item) => item.classList.toggle("active", item.dataset.view === view));
    $$(".view").forEach((section) => {
      section.hidden = section.id !== "view-" + view;
    });
    const meta = VIEW_META[view];
    $("#page-title").textContent = meta.title;
    $("#page-sub").textContent = meta.sub;
    if (location.hash !== "#" + view) {
      history.replaceState(null, "", "#" + view);
    }
    if (view === "overview") await guard(loadOverview);
    if (view === "dataset") await guard(() => loadDataset(1));
    if (view === "clean") await loadQueue(state.queueKind, 1);
    if (view === "library") await guard(() => loadLibrary(1));
    if (view === "audit") await guard(loadAudit);
  }

  /** 支持 #clean、#library、#report/12、#evidence/34 这类可直接分享的深链。 */
  async function openFromHash(initialHash) {
    const hash = String(initialHash === undefined ? location.hash : initialHash).replace(/^#/, "");
    if (!hash) return;
    if (hash.startsWith("report/")) {
      await switchView("clean");
      await openReport(hash.slice("report/".length));
      return;
    }
    if (hash.startsWith("evidence/")) {
      await switchView("clean");
      await openEvidenceViewer(hash.slice("evidence/".length));
      return;
    }
    if (VIEW_META[hash] && hash !== "overview") await switchView(hash);
  }

  // ------------------------------------------------------------------ 事件

  function bindEvents() {
    $("#login-form").addEventListener("submit", login);
    $("#btn-logout").addEventListener("click", logout);
    $("#btn-refresh").addEventListener("click", () => switchView(state.view));

    $("#nav").addEventListener("click", (event) => {
      const button = event.target.closest("[data-view]");
      if (button) switchView(button.dataset.view);
    });

    $("#queue-grid").addEventListener("click", (event) => {
      const card = event.target.closest('[data-action="open-queue"]');
      if (!card) return;
      state.queueKind = card.dataset.kind;
      switchView("clean");
    });

    const dropzone = $("#dropzone");
    dropzone.addEventListener("click", () => $("#file-input").click());
    dropzone.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") $("#file-input").click();
    });
    ["dragenter", "dragover"].forEach((name) =>
      dropzone.addEventListener(name, (event) => {
        event.preventDefault();
        dropzone.classList.add("drag");
      })
    );
    ["dragleave", "drop"].forEach((name) =>
      dropzone.addEventListener(name, (event) => {
        event.preventDefault();
        dropzone.classList.remove("drag");
      })
    );
    dropzone.addEventListener("drop", (event) => {
      if (event.dataTransfer && event.dataTransfer.files) addFiles(event.dataTransfer.files);
    });
    $("#file-input").addEventListener("change", (event) => {
      addFiles(event.target.files);
      event.target.value = "";
    });
    $("#file-list").addEventListener("click", (event) => {
      const button = event.target.closest('[data-action="remove-file"]');
      if (!button) return;
      state.files.splice(Number(button.dataset.index), 1);
      renderFiles();
    });
    $("#btn-clear-files").addEventListener("click", () => {
      state.files = [];
      renderFiles();
    });
    $("#btn-upload").addEventListener("click", () => guard(uploadFiles));
    $("#btn-close-analysis").addEventListener("click", () => {
      $("#analysis-panel").hidden = true;
    });

    $("#queue-tabs").addEventListener("click", (event) => {
      const tab = event.target.closest('[data-action="queue-kind"]');
      if (!tab) return;
      loadQueue(tab.dataset.kind, 1, false);
    });
    $("#queue-pager").addEventListener("click", (event) => {
      const button = event.target.closest('[data-action="queue-page"]');
      if (button && !button.disabled) loadQueue(state.queueKind, Number(button.dataset.page), false);
    });
    $("#lib-pager").addEventListener("click", (event) => {
      const button = event.target.closest('[data-action="lib-page"]');
      if (button && !button.disabled) loadLibrary(Number(button.dataset.page));
    });
    $("#lib-form").addEventListener("submit", (event) => {
      event.preventDefault();
      loadLibrary(1);
    });

    $("#dataset-form").addEventListener("submit", (event) => {
      event.preventDefault();
      loadDataset(1);
    });
    $("#dataset-refresh").addEventListener("click", () => loadDataset(state.datasetPage));
    $("#dataset-pager").addEventListener("click", (event) => {
      const button = event.target.closest('[data-action="dataset-page"]');
      if (button && !button.disabled) loadDataset(Number(button.dataset.page));
    });
    $("#dataset-table").addEventListener("change", (event) => {
      const target = event.target;
      if (target.id === "dataset-select-all") {
        const boxes = $$("#dataset-table .dataset-check");
        if (target.checked) {
          boxes.forEach((box) => state.datasetSelected.add(box.dataset.path));
        } else {
          boxes.forEach((box) => state.datasetSelected.delete(box.dataset.path));
        }
        renderDatasetSelection();
        return;
      }
      if (target.classList.contains("dataset-check")) {
        if (target.checked) state.datasetSelected.add(target.dataset.path);
        else state.datasetSelected.delete(target.dataset.path);
        renderDatasetSelection();
      }
    });
    $("#dataset-clear").addEventListener("click", () => {
      state.datasetSelected.clear();
      renderDatasetSelection();
    });
    $("#dataset-import").addEventListener("click", () =>
      guard(() => importDatasetPaths([...state.datasetSelected], false))
    );
    $("#dataset-sync").addEventListener("click", () =>
      guard(async () => {
        await syncDataset("missing");
        await syncDataset("changed");
      })
    );
    $("#dataset-delete").addEventListener("click", () =>
      guard(() => deleteDatasetPaths([...state.datasetSelected]))
    );

    $("#drawer-close").addEventListener("click", closeDrawer);
    $("#drawer-backdrop").addEventListener("click", closeDrawer);
    $("#viewer-close").addEventListener("click", closeViewer);
    $("#viewer").addEventListener("click", (event) => {
      if (event.target === $("#viewer")) closeViewer();
    });
    $("#viewer-toggle").addEventListener("click", () => {
      if (!state.viewer) return;
      state.viewer.render = !state.viewer.render;
      $("#viewer-toggle").textContent = state.viewer.render ? "源码视图" : "渲染视图";
      renderViewerStage();
    });

    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      if (!$("#viewer").hidden) closeViewer();
      else if (!$("#drawer").hidden) closeDrawer();
    });

    // 统一的按钮委托：队列、抽屉、上传结果、原文库都走这里
    document.addEventListener("click", (event) => {
      const button = event.target.closest("[data-action]");
      if (!button) return;
      const action = button.dataset.action;
      const id = button.dataset.id;
      if (action === "open-report") {
        openReport(id, button.dataset.focus);
      } else if (action === "queue-page") {
        /* 已单独绑定 */
      } else if (action === "lib-page") {
        /* 已单独绑定 */
      } else if (action === "analyze") {
        guard(() => analyzeArticle(id, button.dataset.dry === "1"));
      } else if (action === "view-article") {
        guard(() => openArticleViewer(id));
      } else if (action === "view-evidence") {
        guard(() => openEvidenceViewer(id));
      } else if (action === "save-meta") {
        guard(() => saveMetadata(id));
      } else if (action === "save-opinion") {
        guard(() => saveOpinion(id, button.dataset.report));
      } else if (action === "delete-opinion") {
        guard(() => deleteOpinion(id, button.dataset.report));
      } else if (action === "delete-article") {
        guard(() => deleteArticle(id));
      } else if (action === "dataset-import-one") {
        guard(() => importDatasetPaths([button.dataset.path], false));
      } else if (action === "dataset-delete-one") {
        guard(() => deleteDatasetPaths([button.dataset.path]));
      } else if (action === "dataset-view") {
        openDatasetViewer(button.dataset.path);
      } else if (action === "copy-quote") {
        copyText(button.dataset.quote || "");
      }
    });
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast("摘录已复制", "ok");
    } catch (error) {
      toast("当前浏览器不允许自动复制，请手动选择", "error");
    }
  }

  // ------------------------------------------------------------------ 启动

  async function startConsole() {
    try {
      state.options = await api("/admin/options");
      const hint = $("#upload-hint");
      hint.textContent = `支持 ${state.options.upload_suffixes.join(" / ")}，单文件上限 ${bytes(
        state.options.max_upload_bytes
      )}，一次最多 ${state.options.max_files_per_request} 个`;
      await loadOverview();
      // 先记下深链，switchView 会把 hash 改写成默认视图
      const initialHash = location.hash;
      await switchView("overview");
      await openFromHash(initialHash);
    } catch (error) {
      if (error.code !== "unauthorized") toast(error.message, "error");
    }
  }

  async function boot() {
    bindEvents();
    try {
      await api("/admin/session");
    } catch (error) {
      if (error.code !== "unauthorized") {
        $("#login-hint").textContent =
          error.code === "admin_auth_unconfigured"
            ? "服务端还没有配置 admin.token，请先在 config.local.json 的 admin 段填写令牌并重启服务。"
            : "无法连接管理端：" + error.message;
      }
      showLogin();
      return;
    }
    showShell();
    await startConsole();
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
