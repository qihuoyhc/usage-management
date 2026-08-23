(() => {
  "use strict";

  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const toastRegion = document.querySelector("[data-toast-region]");
  const recordDialog = document.querySelector("#record-dialog");
  const jsonView = document.querySelector("#record-json");
  const jsonSearch = document.querySelector("[data-json-search]");
  let currentJsonText = "";

  const showToast = (message, type = "success") => {
    if (!toastRegion) return;
    const toast = document.createElement("div");
    toast.className = `toast ${type === "error" ? "error" : ""}`;
    toast.textContent = message;
    toastRegion.appendChild(toast);
    window.setTimeout(() => toast.remove(), 3200);
  };

  const copyText = async (value, successMessage = "已复制") => {
    const text = String(value);
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        // navigator.clipboard is unavailable on plain HTTP (non-localhost),
        // so fall back to a hidden textarea and the legacy copy command.
        const helper = document.createElement("textarea");
        helper.value = text;
        helper.setAttribute("readonly", "");
        helper.style.position = "fixed";
        helper.style.top = "0";
        helper.style.left = "-9999px";
        helper.style.opacity = "0";
        // A modal <dialog> makes the rest of the page inert, so the helper
        // must live inside the open dialog to receive focus and selection.
        const openDialogs = document.querySelectorAll("dialog[open]");
        (openDialogs[openDialogs.length - 1] || document.body).appendChild(helper);
        helper.focus();
        helper.select();
        helper.setSelectionRange(0, helper.value.length);
        const succeeded = document.execCommand("copy");
        helper.remove();
        if (!succeeded) throw new Error("copy command rejected");
      }
      showToast(successMessage);
      return true;
    } catch (error) {
      console.error("[copy] failed:", error);
      showToast("复制失败，请手动复制。", "error");
      return false;
    }
  };

  const formatToken = (value) => {
    const number = Number(value || 0);
    const absolute = Math.abs(number);
    if (absolute >= 1000000000) return `${(number / 100000000).toFixed(2)} 亿`;
    if (absolute >= 100000000) return `${(number / 1000000).toFixed(2)} 百万`;
    return new Intl.NumberFormat("zh-CN").format(number);
  };

  const formatUsd = (value) => {
    const number = Number(value || 0);
    if (number === 0) return "$0";
    if (Math.abs(number) < 0.01) return `$${number.toFixed(6)}`;
    return `$${number.toFixed(2)}`;
  };

  const closeSidebar = () => document.body.classList.remove("sidebar-open");
  document.querySelector("[data-sidebar-collapse]")?.addEventListener("click", () => {
    document.body.classList.toggle("sidebar-is-collapsed");
  });
  document.querySelector("[data-sidebar-open]")?.addEventListener("click", () => {
    document.body.classList.add("sidebar-open");
  });
  document.querySelector("[data-sidebar-scrim]")?.addEventListener("click", closeSidebar);
  document.querySelectorAll("[data-page-refresh]").forEach((button) => {
    button.addEventListener("click", () => window.location.reload());
  });

  const scrollKey = `usage-manager-scroll:${window.location.pathname}${window.location.search}`;
  const storedScroll = sessionStorage.getItem(scrollKey);
  if (storedScroll) {
    requestAnimationFrame(() => window.scrollTo({ top: Number(storedScroll) || 0 }));
    sessionStorage.removeItem(scrollKey);
  }
  const rememberScroll = () => sessionStorage.setItem(scrollKey, String(window.scrollY));

  const loginForm = document.querySelector("[data-login-form]");
  if (loginForm) {
    loginForm.addEventListener("submit", () => {
      const submit = loginForm.querySelector('[type="submit"]');
      if (!submit) return;
      submit.disabled = true;
      submit.textContent = "正在验证...";
    });
  }

  document.querySelectorAll("[data-password-toggle]").forEach((button) => {
    button.addEventListener("click", () => {
      const input = document.querySelector(button.dataset.passwordToggle);
      if (!input) return;
      const showing = input.type === "text";
      input.type = showing ? "password" : "text";
      button.textContent = showing ? "显示" : "隐藏";
      input.focus();
    });
  });

  document.querySelectorAll("[data-paste-target]").forEach((button) => {
    button.addEventListener("click", async () => {
      const input = document.querySelector(button.dataset.pasteTarget);
      if (!input) return;
      try {
        input.value = await navigator.clipboard.readText();
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.focus();
      } catch (error) {
        input.focus();
        showToast("浏览器未允许读取剪贴板，请使用 Ctrl+V。", "error");
      }
    });
  });

  document.querySelectorAll("[data-key-form]").forEach((form) => {
    const submit = form.querySelector('[type="submit"]');
    const displayName = form.elements.display_name;
    const initialValue = displayName.value.trim();
    const updateDirtyState = () => {
      if (submit) submit.disabled = displayName.value.trim() === initialValue;
    };
    displayName.addEventListener("input", updateDirtyState);
    updateDirtyState();
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (submit?.disabled) return;
      const message = form.querySelector(".form-message");
      submit.disabled = true;
      submit.textContent = "保存中...";
      try {
        const response = await fetch(`/api/keys/${form.dataset.keyForm}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
          body: JSON.stringify({ display_name: displayName.value.trim() || null }),
        });
        if (!response.ok) throw new Error("request failed");
        if (message) message.textContent = "保存成功。";
        showToast("用户名设置已保存");
        window.setTimeout(() => window.location.reload(), 450);
      } catch (error) {
        if (message) message.textContent = "保存失败，请检查输入后重试。";
        submit.disabled = false;
        submit.textContent = "保存设置";
      }
    });
  });

  document.querySelectorAll("[data-secret-field]").forEach((field) => {
    const display = field.querySelector("[data-secret-display]");
    const revealButton = field.querySelector("[data-secret-reveal]");
    const copyButton = field.querySelector("[data-secret-copy]");
    const maskedValue = display?.textContent || "";
    let secretValue = "";
    let hideTimer = 0;

    const mask = () => {
      window.clearTimeout(hideTimer);
      secretValue = "";
      if (display) display.textContent = maskedValue;
      if (revealButton) revealButton.textContent = "查看";
      field.classList.remove("is-revealed");
    };

    const loadSecret = async () => {
      if (secretValue) return secretValue;
      const response = await fetch(`/api/keys/${field.dataset.keyId}`, { cache: "no-store" });
      if (!response.ok) throw new Error("request failed");
      const payload = await response.json();
      secretValue = String(payload.api_key || "");
      return secretValue;
    };

    revealButton?.addEventListener("click", async () => {
      if (field.classList.contains("is-revealed")) {
        mask();
        return;
      }
      revealButton.disabled = true;
      try {
        const value = await loadSecret();
        if (display) display.textContent = value;
        revealButton.textContent = "隐藏";
        field.classList.add("is-revealed");
        hideTimer = window.setTimeout(mask, 30000);
      } catch (error) {
        showToast("无法查看 Key，请稍后重试。", "error");
      } finally {
        revealButton.disabled = false;
      }
    });

    copyButton?.addEventListener("click", async () => {
      copyButton.disabled = true;
      try {
        const value = await loadSecret();
        await copyText(value, "API Key 已复制");
        if (!field.classList.contains("is-revealed")) secretValue = "";
      } catch (error) {
        showToast("无法复制 Key，请稍后重试。", "error");
      } finally {
        copyButton.disabled = false;
      }
    });

    window.addEventListener("blur", mask);
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) mask();
    });
  });

  const sensitiveKey = /(^|_)(api_?key|authorization|access_?token|refresh_?token|secret|credential|password)($|_)/i;
  const sanitizeSensitive = (value, key = "") => {
    if (sensitiveKey.test(key)) return "[已脱敏]";
    if (Array.isArray(value)) return value.map((item) => sanitizeSensitive(item));
    if (value && typeof value === "object") {
      return Object.fromEntries(Object.entries(value).map(([childKey, childValue]) => [
        childKey,
        sanitizeSensitive(childValue, childKey),
      ]));
    }
    if (typeof value === "string") {
      return value
        .replace(/Bearer\s+[A-Za-z0-9._~+/=-]+/gi, "Bearer [已脱敏]")
        .replace(/\bsk-[A-Za-z0-9_-]{8,}\b/g, "sk-[已脱敏]");
    }
    return value;
  };

  const updateJsonSearch = () => {
    if (!jsonView) return;
    const query = jsonSearch?.value.trim().toLocaleLowerCase() || "";
    if (!query) {
      jsonView.textContent = currentJsonText;
      return;
    }
    const matching = currentJsonText.split("\n").filter((line) => line.toLocaleLowerCase().includes(query));
    jsonView.textContent = matching.length ? matching.join("\n") : "未找到匹配内容";
  };

  const openRecord = async (recordId) => {
    if (!recordDialog || !jsonView) return;
    currentJsonText = "正在加载...";
    jsonView.textContent = currentJsonText;
    jsonSearch && (jsonSearch.value = "");
    recordDialog.showModal();
    try {
      const response = await fetch(`/api/records/${recordId}`, { cache: "no-store" });
      if (!response.ok) throw new Error("request failed");
      const record = await response.json();
      let raw;
      try {
        raw = JSON.parse(record.raw_json);
      } catch (error) {
        raw = { raw: record.raw_json };
      }
      currentJsonText = JSON.stringify(sanitizeSensitive(raw), null, 2);
      jsonView.textContent = currentJsonText;
    } catch (error) {
      currentJsonText = "请求详情加载失败，请关闭后重试。";
      jsonView.textContent = currentJsonText;
    }
  };

  document.querySelectorAll("[data-record-id]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      openRecord(button.dataset.recordId);
    });
  });
  document.querySelectorAll("[data-open-record]").forEach((row) => {
    const open = (event) => {
      if (event.target.closest("a, button, input, select")) return;
      openRecord(row.dataset.openRecord);
    };
    row.addEventListener("click", open);
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        open(event);
      }
    });
  });
  document.querySelector("[data-close-dialog]")?.addEventListener("click", () => recordDialog?.close());
  jsonSearch?.addEventListener("input", updateJsonSearch);
  document.querySelector("[data-json-wrap]")?.addEventListener("click", (event) => {
    const button = event.currentTarget;
    const wrapping = jsonView?.classList.toggle("json-wrap");
    button.setAttribute("aria-pressed", String(Boolean(wrapping)));
  });
  document.querySelector("[data-copy-json]")?.addEventListener("click", () => copyText(currentJsonText, "JSON 已复制"));

  const errorLogDialog = document.querySelector("#error-log-dialog");
  const errorLogView = document.querySelector("#error-log-content");
  const errorLogSearch = document.querySelector("[data-error-log-content-search]");
  const errorLogCopy = document.querySelector("[data-error-log-copy]");
  let currentErrorLogText = "";
  let errorLogSearchTimer = 0;
  const updateErrorLogSearch = () => {
    if (!errorLogView) return;
    const query = errorLogSearch?.value.trim().toLocaleLowerCase() || "";
    if (!query) {
      errorLogView.value = currentErrorLogText;
      return;
    }
    const matching = currentErrorLogText.split("\n").filter((line) => line.toLocaleLowerCase().includes(query));
    errorLogView.value = matching.length ? matching.join("\n") : "未找到匹配内容";
  };
  const openErrorLog = async (name) => {
    if (!errorLogDialog || !errorLogView) return;
    const title = errorLogDialog.querySelector("#error-log-dialog-title");
    if (title) title.textContent = name;
    currentErrorLogText = "正在读取完整日志...";
    errorLogView.value = currentErrorLogText;
    errorLogSearch && (errorLogSearch.value = "");
    if (errorLogCopy) errorLogCopy.disabled = true;
    errorLogDialog.showModal();
    try {
      const response = await fetch(`/api/error-logs/${encodeURIComponent(name)}`, { cache: "no-store" });
      if (!response.ok) throw new Error("request failed");
      currentErrorLogText = await response.text();
      errorLogView.value = currentErrorLogText || "日志文件为空";
      if (errorLogCopy) errorLogCopy.disabled = false;
    } catch (error) {
      currentErrorLogText = "日志读取失败，请关闭后重试。";
      errorLogView.value = currentErrorLogText;
    }
  };
  document.querySelectorAll("[data-error-log-open]").forEach((button) => {
    button.addEventListener("click", () => openErrorLog(button.dataset.errorLogOpen));
  });
  document.querySelector("[data-error-log-close]")?.addEventListener("click", () => errorLogDialog?.close());
  errorLogSearch?.addEventListener("input", () => {
    window.clearTimeout(errorLogSearchTimer);
    errorLogSearchTimer = window.setTimeout(updateErrorLogSearch, 250);
  });
  document.querySelector("[data-error-log-wrap]")?.addEventListener("click", (event) => {
    const wrapping = errorLogView?.classList.toggle("json-wrap");
    if (errorLogView) errorLogView.wrap = wrapping ? "soft" : "off";
    event.currentTarget.setAttribute("aria-pressed", String(Boolean(wrapping)));
  });
  errorLogCopy?.addEventListener("click", () => copyText(currentErrorLogText, "日志已复制"));

  const confirmDialog = document.querySelector("#confirm-dialog");
  const confirmMessage = document.querySelector("#confirm-message");
  const confirmSubmit = document.querySelector("[data-confirm-submit]");
  const confirmAction = (message, label = "确认删除") => new Promise((resolve) => {
    if (!confirmDialog) {
      resolve(window.confirm(message));
      return;
    }
    if (confirmMessage) confirmMessage.textContent = message;
    if (confirmSubmit) confirmSubmit.textContent = label;
    const handleClose = () => resolve(confirmDialog.returnValue === "confirm");
    confirmDialog.addEventListener("close", handleClose, { once: true });
    confirmDialog.showModal();
  });

  document.querySelectorAll("[data-delete-record]").forEach((button) => {
    button.addEventListener("click", async (event) => {
      event.stopPropagation();
      if (!(await confirmAction("确认删除这条请求记录？删除后相关统计会同步减少。", "删除记录"))) return;
      button.disabled = true;
      try {
        const response = await fetch(`/api/records/${button.dataset.deleteRecord}`, {
          method: "DELETE",
          headers: { "X-CSRF-Token": csrf },
        });
        if (!response.ok) throw new Error("request failed");
        showToast("请求记录已删除");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        button.disabled = false;
        showToast("删除失败，请稍后重试。", "error");
      }
    });
  });

  document.querySelectorAll("[data-delete-user-input]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (!(await confirmAction("确认删除这条对话输入？同一用户的相同可见文本归档会一并删除，但不会影响 Token 与费用统计。", "删除输入"))) return;
      button.disabled = true;
      try {
        const response = await fetch(`/api/conversation-inputs/${button.dataset.deleteUserInput}`, {
          method: "DELETE",
          headers: { "X-CSRF-Token": csrf },
        });
        if (!response.ok) throw new Error("request failed");
        showToast("对话输入已删除");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        button.disabled = false;
        showToast("删除失败，请稍后重试。", "error");
      }
    });
  });

  document.querySelectorAll("[data-delete-key]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (!(await confirmAction("确认删除此 Key 及其全部请求记录？此操作不可恢复。", "删除 Key"))) return;
      button.disabled = true;
      try {
        const response = await fetch(`/api/keys/${button.dataset.deleteKey}`, {
          method: "DELETE",
          headers: { "X-CSRF-Token": csrf },
        });
        if (!response.ok) throw new Error("request failed");
        showToast("Key 已删除");
        window.setTimeout(() => window.location.assign("/keys"), 350);
      } catch (error) {
        button.disabled = false;
        showToast("删除失败，请稍后重试。", "error");
      }
    });
  });

  const closeMenus = (except = null) => {
    document.querySelectorAll("[data-dropdown-toggle]").forEach((button) => {
      const menu = button.nextElementSibling;
      if (button === except) return;
      button.setAttribute("aria-expanded", "false");
      if (menu) menu.hidden = true;
    });
  };
  document.querySelectorAll("[data-dropdown-toggle]").forEach((button) => {
    button.setAttribute("aria-expanded", "false");
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      const menu = button.nextElementSibling;
      if (!menu) return;
      const willOpen = menu.hidden;
      closeMenus(button);
      menu.hidden = !willOpen;
      button.setAttribute("aria-expanded", String(willOpen));
      if (willOpen) {
        requestAnimationFrame(() => {
          const rect = button.getBoundingClientRect();
          const menuRect = menu.getBoundingClientRect();
          const top = rect.bottom + menuRect.height + 8 > window.innerHeight
            ? Math.max(8, rect.top - menuRect.height - 6)
            : rect.bottom + 6;
          const left = Math.max(8, Math.min(rect.right - menuRect.width, window.innerWidth - menuRect.width - 8));
          menu.style.top = `${top}px`;
          menu.style.left = `${left}px`;
        });
      }
    });
  });
  document.addEventListener("click", () => closeMenus());
  window.addEventListener("scroll", () => closeMenus(), { passive: true });
  window.addEventListener("resize", () => closeMenus());

  const bindCopyButtons = (scope = document) => {
    scope.querySelectorAll("[data-copy-value]").forEach((button) => {
      if (button.dataset.copyBound === "1") return;
      button.dataset.copyBound = "1";
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        copyText(button.dataset.copyValue, "已复制");
      });
    });
  };
  bindCopyButtons();

  document.querySelectorAll("[data-row-href]").forEach((row) => {
    const navigate = (event) => {
      if (event.target.closest("a, button, input, select")) return;
      rememberScroll();
      window.location.assign(row.dataset.rowHref);
    };
    row.addEventListener("click", navigate);
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter") navigate(event);
    });
    row.querySelectorAll("a").forEach((link) => link.addEventListener("click", rememberScroll));
  });

  const accountErrorDialog = document.querySelector("#account-error-dialog");
  const accountErrorMessage = document.querySelector("#account-error-message");
  document.querySelectorAll("[data-account-error]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      if (!accountErrorDialog || !accountErrorMessage) return;
      accountErrorMessage.textContent = button.dataset.accountError || "暂无错误信息";
      accountErrorDialog.showModal();
    });
  });
  document.querySelector("[data-close-account-error]")?.addEventListener("click", () => accountErrorDialog?.close());

  const quotaCycleDialog = document.querySelector("#account-quota-cycle-dialog");
  document.querySelector("[data-close-quota-cycle]")?.addEventListener("click", () => quotaCycleDialog?.close());
  if (
    quotaCycleDialog
    && new URLSearchParams(window.location.search).get("show_quota_cycles") === "1"
  ) {
    quotaCycleDialog.showModal();
    const cleanUrl = new URL(window.location.href);
    cleanUrl.searchParams.delete("show_quota_cycles");
    window.history.replaceState({}, "", `${cleanUrl.pathname}${cleanUrl.search}${cleanUrl.hash}`);
  }

  const accountUsageForm = document.querySelector("[data-account-usage-filter]");
  const accountUsageResults = document.querySelector("[data-account-usage-results]");
  const accountUsageReset = document.querySelector("[data-account-usage-reset]");
  if (accountUsageForm && accountUsageResults) {
    let usageRequest = null;
    const loadAccountUsage = async () => {
      usageRequest?.abort();
      usageRequest = new AbortController();
      const submit = accountUsageForm.querySelector('[type="submit"]');
      const params = new URLSearchParams();
      new FormData(accountUsageForm).forEach((value, key) => {
        const normalized = String(value).trim();
        if (normalized) params.set(key, normalized);
      });
      accountUsageResults.classList.add("is-loading");
      accountUsageResults.setAttribute("aria-busy", "true");
      if (submit) submit.disabled = true;
      try {
        const response = await fetch(`/accounts/model-usage?${params}`, {
          signal: usageRequest.signal,
          headers: { "X-Requested-With": "fetch" },
        });
        if (!response.ok) throw new Error("request failed");
        accountUsageResults.innerHTML = await response.text();
        bindCopyButtons(accountUsageResults);
        const pageUrl = new URL(window.location.href);
        ["auth_index", "start", "end"].forEach((key) => {
          if (params.has(key)) pageUrl.searchParams.set(key, params.get(key));
          else pageUrl.searchParams.delete(key);
        });
        window.history.replaceState({}, "", `${pageUrl.pathname}${pageUrl.search}${pageUrl.hash}`);
      } catch (error) {
        if (error.name !== "AbortError") showToast("账号用量查询失败，请稍后重试。", "error");
      } finally {
        accountUsageResults.classList.remove("is-loading");
        accountUsageResults.removeAttribute("aria-busy");
        if (submit) submit.disabled = false;
      }
    };
    accountUsageForm.addEventListener("submit", (event) => {
      event.preventDefault();
      loadAccountUsage();
    });
    accountUsageReset?.addEventListener("click", () => {
      accountUsageForm.reset();
      loadAccountUsage();
    });
  }

  document.querySelector("[data-health-check-now]")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    button.textContent = "检查中...";
    try {
      const response = await fetch("/api/accounts/health/check-now", {
        method: "POST",
        headers: { "X-CSRF-Token": csrf },
      });
      if (!response.ok) throw new Error("request failed");
      showToast("检查已完成，正在刷新");
      window.setTimeout(() => window.location.reload(), 350);
    } catch (error) {
      button.disabled = false;
      button.textContent = "立即检查";
      showToast("检查失败，请稍后重试。", "error");
    }
  });
  document.querySelector("[data-health-refresh]")?.addEventListener("click", () => window.location.reload());

  document.querySelectorAll(".pagination[data-total-pages]").forEach((pagination) => {
    const totalPages = Number(pagination.dataset.totalPages || 1);
    if (totalPages < 2) return;
    const form = document.createElement("form");
    const label = document.createElement("label");
    const input = document.createElement("input");
    const button = document.createElement("button");
    form.className = "page-jump";
    label.textContent = "跳至";
    input.type = "number";
    input.min = "1";
    input.max = String(totalPages);
    input.value = new URLSearchParams(window.location.search).get("page") || "1";
    input.setAttribute("aria-label", "跳转页码");
    button.type = "submit";
    button.textContent = "跳转";
    label.appendChild(input);
    form.append(label, button);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const page = Math.max(1, Math.min(totalPages, Number(input.value) || 1));
      const params = new URLSearchParams(window.location.search);
      params.set("page", String(page));
      window.location.assign(`${window.location.pathname}?${params}`);
    });
    pagination.insertBefore(form, pagination.querySelector("a") || null);
  });

  document.querySelectorAll("[data-mini-bars]").forEach((chart) => {
    const items = [...chart.querySelectorAll("[data-value]")];
    const maxValue = Math.max(...items.map((item) => Number(item.dataset.value || 0)), 1);
    items.forEach((item) => {
      const bar = item.querySelector("i b");
      if (bar) bar.style.height = `${Math.max(1.5, Number(item.dataset.value || 0) / maxValue * 100)}%`;
    });
  });

  const svgNamespace = "http://www.w3.org/2000/svg";
  const reportPieLayouts = [...document.querySelectorAll("[data-report-pie]")];
  const renderReportPieConnectors = (layout) => {
    const svg = layout.querySelector("[data-pie-connectors]");
    const pie = layout.querySelector("[data-report-pie-chart]");
    if (!svg || !pie) return;
    svg.replaceChildren();
    const details = [...layout.querySelectorAll("[data-pie-detail]")];
    if (window.matchMedia("(max-width: 767px)").matches) return;
    const layoutRect = layout.getBoundingClientRect();
    const pieRect = pie.getBoundingClientRect();
    if (!layoutRect.width || !layoutRect.height || !pieRect.width) return;
    svg.setAttribute("viewBox", `0 0 ${layoutRect.width} ${layoutRect.height}`);
    const centerX = pieRect.left - layoutRect.left + pieRect.width / 2;
    const centerY = pieRect.top - layoutRect.top + pieRect.height / 2;
    const radius = pieRect.width * .49;
    const clamp = (value, minimum, maximum) => Math.max(minimum, Math.min(maximum, value));
    const edgePadding = 10;
    const orbitX = Math.min(layoutRect.width * .3, 350);
    const orbitY = Math.min(layoutRect.height * .4, 190);
    const nodes = details.map((detail, index) => {
      const angle = Number(detail.dataset.pieAngle || 0) * Math.PI / 180;
      const unitX = Math.sin(angle);
      const unitY = -Math.cos(angle);
      const width = detail.offsetWidth;
      const height = detail.offsetHeight;
      const directionalExtent = Math.abs(unitX) * width / 2 + Math.abs(unitY) * height / 2;
      const side = unitX >= 0 ? 1 : -1;
      const desiredY = clamp(centerY + unitY * orbitY, height / 2 + edgePadding, layoutRect.height - height / 2 - edgePadding);
      return { detail, index, angle, unitX, unitY, width, height, directionalExtent, side, desiredY, x: centerX, y: desiredY };
    });
    [-1, 1].forEach((side) => {
      const sideNodes = nodes.filter((node) => node.side === side).sort((a, b) => a.desiredY - b.desiredY);
      let cursor = edgePadding;
      sideNodes.forEach((node) => {
        node.y = Math.max(node.desiredY, cursor + node.height / 2);
        cursor = node.y + node.height / 2 + 8;
      });
      const bottomOverflow = cursor - 8 - (layoutRect.height - edgePadding);
      if (bottomOverflow > 0) sideNodes.forEach((node) => { node.y -= bottomOverflow; });
      for (let index = sideNodes.length - 2; index >= 0; index -= 1) {
        const node = sideNodes[index];
        const next = sideNodes[index + 1];
        node.y = Math.min(node.y, next.y - (node.height + next.height) / 2 - 8);
      }
      if (sideNodes.length) {
        const topOverflow = edgePadding - (sideNodes[0].y - sideNodes[0].height / 2);
        if (topOverflow > 0) sideNodes.forEach((node) => { node.y += topOverflow; });
      }
      sideNodes.forEach((node) => {
        const normalizedY = clamp((node.y - centerY) / orbitY, -.94, .94);
        const ellipseDistance = Math.sqrt(1 - normalizedY * normalizedY) * orbitX;
        const minimumDistance = radius + node.width / 2 + 34;
        const horizontalDistance = Math.max(ellipseDistance, minimumDistance);
        node.x = clamp(centerX + side * horizontalDistance, node.width / 2 + edgePadding, layoutRect.width - node.width / 2 - edgePadding);
      });
    });
    nodes.forEach((node) => {
      const { detail, index, angle, width, height } = node;
      detail.style.left = `${node.x}px`;
      detail.style.top = `${node.y}px`;
      const startX = centerX + Math.sin(angle) * radius;
      const startY = centerY - Math.cos(angle) * radius;
      const radialX = centerX + Math.sin(angle) * (radius + 18);
      const radialY = centerY - Math.cos(angle) * (radius + 18);
      const toRadialX = radialX - node.x;
      const toRadialY = radialY - node.y;
      const edgeScale = Math.min(
        Math.abs(toRadialX) > .01 ? width / 2 / Math.abs(toRadialX) : Number.POSITIVE_INFINITY,
        Math.abs(toRadialY) > .01 ? height / 2 / Math.abs(toRadialY) : Number.POSITIVE_INFINITY,
      );
      const endX = node.x + toRadialX * edgeScale;
      const endY = node.y + toRadialY * edgeScale;
      const group = document.createElementNS(svgNamespace, "g");
      group.classList.add("report-pie-connector");
      group.dataset.connectorIndex = String(index);
      detail.dataset.connectorIndex = String(index);
      group.style.setProperty("--pie-color", detail.style.getPropertyValue("--pie-color"));
      const path = document.createElementNS(svgNamespace, "path");
      path.setAttribute("d", `M ${startX.toFixed(2)} ${startY.toFixed(2)} L ${radialX.toFixed(2)} ${radialY.toFixed(2)} L ${endX.toFixed(2)} ${endY.toFixed(2)}`);
      const dot = document.createElementNS(svgNamespace, "circle");
      dot.setAttribute("cx", startX.toFixed(2));
      dot.setAttribute("cy", startY.toFixed(2));
      dot.setAttribute("r", "3");
      group.append(path, dot);
      svg.appendChild(group);
      if (!detail.dataset.connectorBound) {
        const setActive = (active) => {
          const current = layout.querySelector(`[data-connector-index="${detail.dataset.connectorIndex}"]`);
          current?.classList.toggle("is-active", active);
        };
        detail.addEventListener("mouseenter", () => setActive(true));
        detail.addEventListener("mouseleave", () => setActive(false));
        detail.addEventListener("focus", () => setActive(true));
        detail.addEventListener("blur", () => setActive(false));
        detail.dataset.connectorBound = "true";
      }
    });
  };
  if (reportPieLayouts.length) {
    const renderReportPies = () => reportPieLayouts.forEach(renderReportPieConnectors);
    renderReportPies();
    const reportPieObserver = new ResizeObserver(renderReportPies);
    reportPieLayouts.forEach((layout) => reportPieObserver.observe(layout));
    window.addEventListener("resize", renderReportPies, { passive: true });
  }

  const pricingRoot = document.querySelector("[data-pricing-table]");
  if (pricingRoot) {
    const search = pricingRoot.querySelector("[data-pricing-search]");
    const family = pricingRoot.querySelector("[data-pricing-family]");
    const rows = [...pricingRoot.querySelectorAll("[data-pricing-row]")];
    const empty = pricingRoot.querySelector(".pricing-empty");
    const filter = () => {
      const query = search.value.trim().toLocaleLowerCase();
      const selectedFamily = family.value.toLocaleLowerCase();
      let visible = 0;
      rows.forEach((row) => {
        const model = row.dataset.model || "";
        const matches = (!query || model.includes(query)) && (!selectedFamily || model.includes(selectedFamily));
        row.hidden = !matches;
        if (matches) visible += 1;
      });
      if (empty) empty.hidden = visible > 0;
    };
    search.addEventListener("input", filter);
    family.addEventListener("change", filter);
  }

  const priceDialog = document.querySelector("#price-dialog");
  const priceForm = document.querySelector("[data-price-form]");
  if (priceDialog && priceForm) {
    const priceTitle = priceDialog.querySelector("#price-dialog-title");
    const priceMessage = priceDialog.querySelector("[data-price-form-message]");
    const priceSubmit = priceForm.querySelector("[data-price-submit]");
    const modelInput = priceForm.elements.model;
    const openPriceDialog = (values = {}) => {
      priceForm.reset();
      if (priceMessage) priceMessage.textContent = "";
      modelInput.value = values.model || "";
      priceForm.elements.input_per_million.value = values.input || "";
      priceForm.elements.cached_input_per_million.value = values.cached || "";
      priceForm.elements.output_per_million.value = values.output || "";
      priceForm.elements.source.value = values.source && values.source !== "自定义" ? values.source : "";
      const editing = Boolean(values.model);
      if (priceTitle) priceTitle.textContent = editing ? `编辑价格 · ${values.model}` : "添加模型价格";
      modelInput.readOnly = editing;
      priceDialog.showModal();
      (editing ? priceForm.elements.input_per_million : modelInput).focus();
    };
    document.querySelector("[data-price-add]")?.addEventListener("click", () => openPriceDialog());
    document.querySelectorAll("[data-price-edit]").forEach((button) => {
      button.addEventListener("click", () => openPriceDialog(button.dataset));
    });
    priceDialog.querySelectorAll("[data-price-cancel]").forEach((button) => {
      button.addEventListener("click", () => priceDialog.close());
    });
    priceForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const fail = (message) => {
        if (priceMessage) priceMessage.textContent = message;
      };
      const model = modelInput.value.trim();
      const parsePrice = (name, required) => {
        const raw = priceForm.elements[name].value.trim();
        if (!raw) return required ? null : undefined;
        const number = Number(raw);
        return Number.isFinite(number) && number >= 0 ? raw : null;
      };
      const input = parsePrice("input_per_million", true);
      const output = parsePrice("output_per_million", true);
      const cached = parsePrice("cached_input_per_million", false);
      if (!model) return fail("请填写模型名称。");
      if (input === null || output === null || cached === null) return fail("价格必须是大于等于 0 的数字。");
      fail("");
      priceSubmit.disabled = true;
      priceSubmit.textContent = "保存中...";
      try {
        const response = await fetch("/api/pricing/overrides", {
          method: "PUT",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
          body: JSON.stringify({
            model,
            input_per_million: input,
            output_per_million: output,
            cached_input_per_million: cached,
            source: priceForm.elements.source.value.trim() || null,
          }),
        });
        if (!response.ok) throw new Error("request failed");
        showToast("模型价格已保存");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        priceSubmit.disabled = false;
        priceSubmit.textContent = "保存价格";
        fail("保存失败，请稍后重试。");
      }
    });
    document.querySelectorAll("[data-price-delete]").forEach((button) => {
      button.addEventListener("click", async () => {
        const model = button.dataset.priceDelete;
        if (!(await confirmAction(`确认删除 ${model} 的自定义价格？内置模型将恢复为默认价格。`, "删除价格"))) return;
        button.disabled = true;
        try {
          const response = await fetch(`/api/pricing/overrides/${encodeURIComponent(model)}`, {
            method: "DELETE",
            headers: { "X-CSRF-Token": csrf },
          });
          if (!response.ok) throw new Error("request failed");
          showToast("自定义价格已删除");
          window.setTimeout(() => window.location.reload(), 350);
        } catch (error) {
          button.disabled = false;
          showToast("删除失败，请稍后重试。", "error");
        }
      });
    });
  }

  const datesBetween = (first, last) => {
    const dates = [];
    const cursor = new Date(`${first}T00:00:00Z`);
    const final = new Date(`${last}T00:00:00Z`);
    while (cursor <= final) {
      dates.push(cursor.toISOString().slice(0, 10));
      cursor.setUTCDate(cursor.getUTCDate() + 1);
    }
    return dates;
  };

  const startForRange = (end, days) => {
    const date = new Date(`${end}T00:00:00Z`);
    date.setUTCDate(date.getUTCDate() - (days - 1));
    return date.toISOString().slice(0, 10);
  };

  const renderChart = (svg, dates, seriesItems, options = {}) => {
    const svgNamespace = "http://www.w3.org/2000/svg";
    const colors = ["#2563eb", "#5b7bd5", "#168a4b", "#8b5cf6", "#d97706", "#0891b2", "#be3e76", "#64748b"];
    const formatter = options.formatter || formatToken;
    const suffix = options.suffix || "Token";
    const axisLabelFormatter = options.axisLabelFormatter || ((value) => value.slice(5));
    const tooltipLabelFormatter = options.tooltipLabelFormatter || ((value) => value);
    const addSvg = (name, attributes, text = "") => {
      const node = document.createElementNS(svgNamespace, name);
      Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
      if (text) node.textContent = text;
      svg.appendChild(node);
      return node;
    };

    svg.replaceChildren();
    const viewBox = (svg.getAttribute("viewBox") || "0 0 760 300").split(/\s+/).map(Number);
    const width = viewBox[2] || 760;
    const height = viewBox[3] || 300;
    const allValues = seriesItems.flatMap((series) => series.values || []);
    const maxValue = Math.max(...allValues, 1);
    const left = options.leftPadding ?? Math.min(142, Math.max(70, formatter(maxValue).length * 8 + 16));
    const right = options.rightPadding ?? 20;
    const top = 16;
    const bottom = 38;
    const plotWidth = width - left - right;
    const plotHeight = height - top - bottom;

    for (let tick = 0; tick <= 4; tick += 1) {
      const y = top + plotHeight * tick / 4;
      const value = Math.round(maxValue * (1 - tick / 4));
      addSvg("line", { x1: left, x2: width - right, y1: y, y2: y, class: "chart-grid" });
      addSvg("text", { x: left - 9, y: y + 4, "text-anchor": "end", class: "chart-axis-label" }, formatter(value));
    }

    const labelEvery = Math.max(1, Math.ceil(dates.length / 7));
    dates.forEach((date, index) => {
      if (index % labelEvery === 0 || index === dates.length - 1) {
        const x = left + plotWidth * index / Math.max(dates.length - 1, 1);
        addSvg("text", { x, y: height - 12, "text-anchor": "middle", class: "chart-axis-label" }, axisLabelFormatter(date));
      }
    });

    seriesItems.forEach((series, seriesIndex) => {
      const color = series.color || colors[seriesIndex % colors.length];
      const points = (series.values || []).map((value, index) => ({
        x: left + plotWidth * index / Math.max(series.values.length - 1, 1),
        y: top + plotHeight - value / maxValue * plotHeight,
        value,
        date: dates[index],
      }));
      if (options.area && seriesItems.length === 1 && points.length) {
        addSvg("polygon", {
          points: `${points[0].x},${top + plotHeight} ${points.map((point) => `${point.x},${point.y}`).join(" ")} ${points.at(-1).x},${top + plotHeight}`,
          fill: color,
          class: "chart-area",
        });
      }
      const lineClass = `chart-line${series.isTotal ? " chart-line-total" : ""}${series.isAverage ? " chart-line-average" : ""}`;
      if (options.smooth && points.length > 1) {
        const path = points.slice(1).reduce((value, point, index) => {
          const previous = points[index];
          const middleX = (previous.x + point.x) / 2;
          return `${value} C ${middleX},${previous.y} ${middleX},${point.y} ${point.x},${point.y}`;
        }, `M ${points[0].x},${points[0].y}`);
        addSvg("path", { d: path, class: lineClass, stroke: color });
      } else {
        addSvg("polyline", { points: points.map((point) => `${point.x},${point.y}`).join(" "), class: lineClass, stroke: color });
      }
      const showPoints = typeof options.showPoints === "function"
        ? options.showPoints(series, seriesIndex)
        : options.showPoints !== false;
      if (showPoints) {
        points.forEach((point) => {
          const circle = addSvg("circle", { cx: point.x, cy: point.y, r: series.isTotal ? 4 : 3.5, class: `chart-point${series.isTotal ? " chart-point-total" : ""}`, stroke: color });
          const title = document.createElementNS(svgNamespace, "title");
          title.textContent = `${series.label} ${tooltipLabelFormatter(point.date)}: ${formatter(point.value)} ${suffix}`;
          circle.appendChild(title);
        });
      }
    });

    if (options.aggregateHover && options.tooltip && dates.length) {
      const tooltip = options.tooltip;
      const shell = svg.closest(".chart-shell");
      const hoverGuide = addSvg("line", {
        x1: left,
        x2: left,
        y1: top,
        y2: top + plotHeight,
        class: "chart-hover-guide",
        opacity: "0",
      });
      const hoverPoints = seriesItems.map((series, index) => addSvg("circle", {
        cx: left,
        cy: top + plotHeight,
        r: 5,
        class: "chart-hover-point",
        stroke: series.color || colors[index % colors.length],
        opacity: "0",
      }));
      const hideTooltip = () => {
        tooltip.hidden = true;
        hoverGuide.setAttribute("opacity", "0");
        hoverPoints.forEach((point) => point.setAttribute("opacity", "0"));
      };
      const showTooltip = (event) => {
        const rect = svg.getBoundingClientRect();
        const screenPoint = svg.createSVGPoint();
        screenPoint.x = event.clientX;
        screenPoint.y = event.clientY;
        const screenMatrix = svg.getScreenCTM();
        const svgX = screenMatrix
          ? screenPoint.matrixTransform(screenMatrix.inverse()).x
          : (event.clientX - rect.left) / rect.width * width;
        const position = Math.max(0, Math.min(dates.length - 1, Math.round((svgX - left) / plotWidth * Math.max(dates.length - 1, 1))));
        const pointX = left + plotWidth * position / Math.max(dates.length - 1, 1);
        hoverGuide.setAttribute("x1", String(pointX));
        hoverGuide.setAttribute("x2", String(pointX));
        hoverGuide.setAttribute("opacity", "1");
        hoverPoints.forEach((point, index) => {
          const value = Number(seriesItems[index]?.values[position] || 0);
          point.setAttribute("cx", String(pointX));
          point.setAttribute("cy", String(top + plotHeight - value / maxValue * plotHeight));
          point.setAttribute("opacity", "1");
        });
        tooltip.replaceChildren();
        tooltip.dataset.date = dates[position];
        const heading = document.createElement("strong");
        heading.textContent = tooltipLabelFormatter(dates[position]);
        tooltip.appendChild(heading);
        const total = [...(options.totalSeries || options.totalTokenSeries || seriesItems)].reduce((sum, series) => sum + Number(series.values?.[position] ?? series.tokenValues?.[position] ?? 0), 0);
        if (options.showTotalInTooltip !== false) {
          const totalRow = document.createElement("span");
          totalRow.className = "chart-tooltip-total";
          totalRow.innerHTML = `<span>${options.totalLabel || "当日总 Token"}</span><b>${formatter(total)}</b>`;
          tooltip.appendChild(totalRow);
        }
        [...(options.tooltipSeries || seriesItems)].sort((leftSeries, rightSeries) => Number(rightSeries.values[position] || 0) - Number(leftSeries.values[position] || 0)).forEach((series) => {
          const row = document.createElement("span");
          row.className = "chart-tooltip-user";
          const label = document.createElement("span");
          const metrics = document.createElement("span");
          metrics.className = "chart-tooltip-user-metrics";
          const ratio = document.createElement("em");
          const value = document.createElement("b");
          label.textContent = series.label;
          const userValue = Number(series.values?.[position] ?? series.tokenValues?.[position] ?? 0);
          ratio.textContent = `${total > 0 ? (userValue / total * 100).toFixed(1) : "0.0"}%`;
          value.textContent = `${formatter(series.values[position])} ${suffix}`;
          metrics.append(ratio, value);
          row.append(label, metrics);
          tooltip.appendChild(row);
        });
        tooltip.hidden = false;
        if (shell) {
          const shellRect = shell.getBoundingClientRect();
          const svgPoint = svg.createSVGPoint();
          svgPoint.x = pointX;
          svgPoint.y = top;
          const pointClientX = screenMatrix
            ? svgPoint.matrixTransform(screenMatrix).x
            : rect.left + pointX / width * rect.width;
          const rightSide = pointClientX - shellRect.left + 16;
          const leftSide = pointClientX - shellRect.left - tooltip.offsetWidth - 16;
          tooltip.style.left = `${Math.max(10, rightSide + tooltip.offsetWidth < shell.clientWidth ? rightSide : leftSide)}px`;
          tooltip.style.top = `${Math.max(10, rect.top - shellRect.top + 12)}px`;
        }
      };
      const hoverArea = addSvg("rect", { x: left, y: top, width: plotWidth, height: plotHeight, fill: "transparent", class: "chart-hover-area" });
      hoverArea.addEventListener("pointermove", showTooltip);
      hoverArea.addEventListener("pointerleave", hideTooltip);
    }
  };

  const singleChart = document.querySelector("[data-usage-chart]");
  if (singleChart) {
    const svg = singleChart.querySelector("svg");
    const status = singleChart.querySelector(".chart-status");
    const metricSelect = document.querySelector("[data-chart-metric]");
    const rangeSelect = document.querySelector("[data-chart-range]");
    const end = singleChart.dataset.end;
    const loadChart = async () => {
      const days = Number(rangeSelect?.value || datesBetween(singleChart.dataset.start, end).length || 7);
      const start = startForRange(end, days);
      const dates = datesBetween(start, end);
      status.textContent = "正在加载趋势数据...";
      const params = new URLSearchParams({ start, end });
      if (singleChart.dataset.apiKeyId) params.set("api_key_id", singleChart.dataset.apiKeyId);
      try {
        const response = await fetch(`/api/reports/daily?${params}`);
        if (!response.ok) throw new Error("request failed");
        const payload = await response.json();
        const metric = metricSelect?.value || "tokens";
        const byDate = new Map((payload.items || []).map((item) => [item.period, item]));
        const series = metric === "cost"
          ? { label: "估算费用", values: dates.map((date) => Number(byDate.get(date)?.estimated_cost_usd || 0)) }
          : { label: "Token", values: dates.map((date) => Number(byDate.get(date)?.total_tokens || 0)) };
        renderChart(svg, dates, [series], { area: true, formatter: metric === "cost" ? formatUsd : formatToken, suffix: metric === "cost" ? "USD" : "Token" });
        status.textContent = "";
      } catch (error) {
        svg.replaceChildren();
        status.textContent = "趋势数据加载失败，请稍后重试。";
      }
    };
    metricSelect?.addEventListener("change", loadChart);
    rangeSelect?.addEventListener("change", loadChart);
    loadChart();
  }

  const hourlyChart = document.querySelector("[data-hourly-usage-chart]");
  if (hourlyChart) {
    const svg = hourlyChart.querySelector("svg");
    const status = hourlyChart.querySelector(".chart-status");
    const legend = hourlyChart.querySelector("[data-hourly-chart-legend]");
    const tooltip = hourlyChart.querySelector("[data-hourly-chart-tooltip]");
    const filterForm = document.querySelector("[data-hourly-chart-filter]");
    const quickRangeContainer = document.querySelector("[data-trend-quick-ranges]");
    const metricSelect = document.querySelector("[data-hourly-chart-metric]");
    const filterHint = document.querySelector("[data-trend-filter-hint]");
    const zoomInButton = document.querySelector("[data-trend-zoom-in]");
    const zoomOutButton = document.querySelector("[data-trend-zoom-out]");
    const zoomResetButton = document.querySelector("[data-trend-zoom-reset]");
    const panInput = document.querySelector("[data-trend-pan]");
    const viewportLabel = document.querySelector("[data-trend-viewport-label]");
    const colors = ["#2563eb", "#16a34a", "#9333ea", "#ea580c", "#0891b2", "#be123c", "#4f46e5", "#64748b"];
    const granularityLabels = { "5m": "5 分钟", hour: "小时", day: "日", week: "周", month: "月" };
    let periods = [];
    let rawSeries = [];
    let selectedSeries = new Set();
    let activeGranularity = "hour";
    let viewportStart = 0;
    let viewportSize = 0;
    let activeRangeId = "";
    let dragStartX = null;
    let dragStartIndex = 0;

    const quickRanges = {
      "5m": [["1h", "1 小时", 3600], ["6h", "6 小时", 21600], ["12h", "12 小时", 43200], ["1d", "1 天", 86400], ["3d", "3 天", 259200], ["7d", "7 天", 604800]],
      hour: [["1d", "1 天", 86400], ["3d", "3 天", 259200], ["7d", "7 天", 604800], ["15d", "15 天", 1296000], ["30d", "30 天", 2592000]],
      day: [["7d", "7 天", 604800], ["30d", "30 天", 2592000], ["90d", "3 个月", 7776000], ["180d", "6 个月", 15552000], ["365d", "1 年", 31536000]],
      week: [["30d", "1 个月", 2592000], ["90d", "3 个月", 7776000], ["180d", "6 个月", 15552000], ["365d", "1 年", 31536000], ["730d", "2 年", 63072000]],
      month: [["180d", "6 个月", 15552000], ["365d", "1 年", 31536000], ["730d", "2 年", 63072000], ["1095d", "3 年", 94608000], ["1825d", "5 年", 157680000]],
    };

    const localDateTimeText = (value) => {
      const year = value.getFullYear();
      const month = String(value.getMonth() + 1).padStart(2, "0");
      const day = String(value.getDate()).padStart(2, "0");
      const hour = String(value.getHours()).padStart(2, "0");
      const minute = String(value.getMinutes()).padStart(2, "0");
      const second = String(value.getSeconds()).padStart(2, "0");
      return `${year}-${month}-${day}T${hour}:${minute}:${second}`;
    };

    const selectedGranularity = () =>
      filterForm?.dataset.granularity
      || filterForm?.querySelector('[name="granularity"]:checked')?.value
      || "hour";

    const rangeButtons = () => [...document.querySelectorAll("[data-trend-range]")];

    const setActiveRange = (range) => {
      activeRangeId = String(range || "");
      rangeButtons().forEach((button) => {
        const active = button.dataset.trendRange === activeRangeId;
        button.classList.toggle("is-active", active);
        button.setAttribute("aria-pressed", String(active));
      });
    };

    const updateFilterHint = (rangeLabel = "自定义日期") => {
      if (!filterHint) return;
      filterHint.textContent = `已选择${rangeLabel}，${granularityLabels[selectedGranularity()]}粒度`;
    };

    const setQuickRange = (rangeId, seconds, label) => {
      if (!filterForm) return;
      const end = new Date();
      end.setMilliseconds(0);
      const start = new Date(end.getTime() - Number(seconds) * 1000);
      filterForm.elements.start.value = localDateTimeText(start);
      filterForm.elements.end.value = localDateTimeText(end);
      setActiveRange(rangeId);
      updateFilterHint(`最近 ${label}`);
    };

    const renderQuickRanges = () => {
      if (!quickRangeContainer) return;
      quickRangeContainer.querySelectorAll("button").forEach((button) => button.remove());
      const ranges = quickRanges[selectedGranularity()] || quickRanges.hour;
      const defaultRangeId = filterForm?.dataset.defaultRange || "";
      const effectiveDefaultRangeId = ranges.some(([id]) => id === defaultRangeId)
        ? defaultRangeId
        : String(ranges[0]?.[0] || "");
      ranges.forEach(([id, label, seconds], index) => {
        const button = document.createElement("button");
        button.type = "button";
        button.dataset.trendRange = id;
        button.textContent = label;
        button.setAttribute("aria-pressed", "false");
        button.addEventListener("click", () => {
          setQuickRange(id, seconds, label);
          loadHourly();
        });
        quickRangeContainer.appendChild(button);
        if (
          !activeRangeId
          && id === effectiveDefaultRangeId
        ) setQuickRange(id, seconds, label);
      });
      setActiveRange(activeRangeId);
    };

    const axisLabel = (value) => {
      if (activeGranularity === "month") return value;
      if (activeGranularity === "week") return `周 ${value.slice(5)}`;
      if (activeGranularity === "day") return value.slice(5);
      return value.slice(5).replace("T", " ");
    };

    const tooltipLabel = (value) => {
      if (activeGranularity === "month") return `${value} 月`;
      if (activeGranularity === "week") return `${value} 起始周`;
      return value.replace("T", " ");
    };

    const renderHourly = () => {
      const metric = metricSelect?.value || "tokens";
      const size = viewportSize > 0 ? Math.min(viewportSize, periods.length) : periods.length;
      const startIndex = Math.max(0, Math.min(viewportStart, Math.max(periods.length - size, 0)));
      const visiblePeriods = periods.slice(startIndex, startIndex + size);
      const fullMetricSeries = rawSeries.map((series) => (
        metric === "cost"
          ? series.costValues
          : metric === "requests"
            ? series.requestValues
            : series.tokenValues
      ));
      const bucketAverages = periods.map((_, index) => {
        const values = fullMetricSeries.map((series) => Number(series[index] || 0));
        const total = values.reduce((sum, value) => sum + value, 0);
        const activeUsers = values.filter((value) => value > 0).length;
        return activeUsers > 0 ? total / activeUsers : null;
      }).filter((value) => value !== null);
      // Empty hours are excluded. Each non-empty hour uses its active-user count.
      const averageBucketCount = bucketAverages.length;
      const intervalAverage = averageBucketCount > 0
        ? bucketAverages.reduce((sum, value) => sum + value, 0) / averageBucketCount
        : 0;
      const selected = rawSeries
        .filter((series) => selectedSeries.has(series.id))
        .map((series) => ({
          ...series,
          values: (metric === "cost"
            ? series.costValues
            : metric === "requests"
              ? series.requestValues
              : series.tokenValues).slice(startIndex, startIndex + size),
        }));
      const allMetricSeries = rawSeries.map((series) => ({
        values: (metric === "cost"
          ? series.costValues
          : metric === "requests"
            ? series.requestValues
            : series.tokenValues).slice(startIndex, startIndex + size),
      }));
      const bucketLabel = granularityLabels[activeGranularity];
      const formatter = metric === "cost" ? formatUsd : formatToken;
      const metricLabel = metric === "cost" ? "费用" : metric === "requests" ? "请求数" : "Token";
      const averageLabel = `非空${bucketLabel}活跃用户人均${metricLabel} · ${formatter(intervalAverage)}`;
      const averageLegend = legend?.querySelector("[data-hourly-average-label]");
      if (averageLegend) averageLegend.textContent = averageLabel;
      const averageSeries = {
        id: "interval-average",
        label: averageLabel,
        color: "#dc2626",
        isAverage: true,
        values: visiblePeriods.map(() => intervalAverage),
      };
      renderChart(svg, visiblePeriods, [...selected, averageSeries], {
        aggregateHover: visiblePeriods.length > 0,
        smooth: true,
        showPoints: false,
        leftPadding: 84,
        rightPadding: 8,
        tooltip,
        tooltipSeries: selected,
        totalSeries: allMetricSeries,
        totalLabel: metric === "cost" ? `当${bucketLabel}总费用` : metric === "requests" ? `当${bucketLabel}总请求数` : `当${bucketLabel}总 Token`,
        formatter,
        suffix: metric === "cost" ? "USD" : metric === "requests" ? "次" : "Token",
        axisLabelFormatter: axisLabel,
        tooltipLabelFormatter: tooltipLabel,
      });
      viewportStart = startIndex;
      if (panInput) {
        panInput.max = String(Math.max(periods.length - size, 0));
        panInput.value = String(startIndex);
        panInput.disabled = periods.length <= size;
      }
      if (viewportLabel) {
        viewportLabel.textContent = visiblePeriods.length
          ? `${tooltipLabel(visiblePeriods[0])} 至 ${tooltipLabel(visiblePeriods.at(-1))} · 滚轮缩放，拖动平移`
          : "滚轮缩放，按住拖动平移";
      }
    };

    const zoomViewport = (factor, centerRatio = 0.5) => {
      if (periods.length < 2) return;
      const currentSize = viewportSize > 0 ? viewportSize : periods.length;
      const minimumSize = Math.min(periods.length, 6);
      const nextSize = Math.max(minimumSize, Math.min(periods.length, Math.round(currentSize * factor)));
      const center = viewportStart + currentSize * centerRatio;
      viewportSize = nextSize;
      viewportStart = Math.round(center - nextSize * centerRatio);
      renderHourly();
    };

    const renderHourlyLegend = () => {
      if (!legend) return;
      legend.replaceChildren();
      rawSeries.forEach((series) => {
        const item = document.createElement("button");
        item.type = "button";
        item.className = "chart-legend-item";
        item.style.setProperty("--legend-color", series.color);
        item.setAttribute("aria-pressed", String(selectedSeries.has(series.id)));
        item.innerHTML = `<i class="chart-legend-swatch"></i><span></span>`;
        item.querySelector("span").textContent = series.label;
        item.addEventListener("click", () => {
          if (selectedSeries.has(series.id)) selectedSeries.delete(series.id);
          else selectedSeries.add(series.id);
          renderHourlyLegend();
          renderHourly();
        });
        legend.appendChild(item);
      });
      if (rawSeries.length) {
        const averageItem = document.createElement("span");
        averageItem.className = "chart-legend-item chart-legend-average";
        averageItem.innerHTML = `<i class="chart-legend-swatch"></i><span data-hourly-average-label>非空${granularityLabels[activeGranularity]}活跃用户人均</span>`;
        legend.appendChild(averageItem);
        const actions = document.createElement("div");
        actions.className = "chart-legend-actions";
        [["显示全部", true], ["全部隐藏", false]].forEach(([label, enabled]) => {
          const button = document.createElement("button");
          button.type = "button";
          button.className = "chart-legend-action";
          button.textContent = label;
          button.addEventListener("click", () => {
            selectedSeries = enabled
              ? new Set(rawSeries.map((series) => series.id))
              : new Set();
            renderHourlyLegend();
            renderHourly();
          });
          actions.appendChild(button);
        });
        legend.appendChild(actions);
      }
    };

    const loadHourly = async () => {
      const formData = new FormData(filterForm);
      const start = String(formData.get("start") || "");
      const end = String(formData.get("end") || "");
      const granularity = selectedGranularity();
      if (!start || !end) {
        status.textContent = "请选择开始时间和结束时间。";
        return;
      }
      if (start > end) {
        status.textContent = "开始时间不能晚于结束时间。";
        return;
      }
      const selectedSeconds = (new Date(end) - new Date(start)) / 1000;
      if (granularity === "5m" && selectedSeconds > 31 * 86400) {
        status.textContent = "5 分钟粒度最多查询 31 天，请缩短日期范围。";
        return;
      }
      activeGranularity = granularity;
      const activeButton = rangeButtons().find((button) => button.classList.contains("is-active"));
      const rangeLabel = activeButton ? `最近 ${activeButton.textContent.trim()}` : "自定义时间";
      const params = new URLSearchParams({ granularity, start, end });
      const submit = filterForm?.querySelector('[type="submit"]');
      status.textContent = `正在加载${rangeLabel}${granularityLabels[granularity]}数据...`;
      status.classList.add("is-loading");
      hourlyChart.classList.add("is-loading");
      rangeButtons().forEach((button) => { button.disabled = true; });
      if (submit) submit.disabled = true;
      try {
        const response = await fetch(`/api/analysis/usage-trend-by-key?${params}`, { cache: "no-store" });
        if (!response.ok) throw new Error("request failed");
        const payload = await response.json();
        periods = payload.periods || [];
        viewportStart = 0;
        viewportSize = periods.length;
        if (filterForm && payload.start && payload.end) {
          filterForm.elements.start.value = String(payload.start);
          filterForm.elements.end.value = String(payload.end);
        }
        const selectedApiKeyId = String(hourlyChart.dataset.apiKeyId || "");
        rawSeries = (payload.items || [])
          .filter((item) => !selectedApiKeyId || String(item.api_key_id) === selectedApiKeyId)
          .map((item, index) => {
          const byPeriod = new Map((item.points || []).map((point) => [point.period, point]));
          return {
            id: String(item.api_key_id),
            label: item.label,
            color: colors[index % colors.length],
            tokenValues: periods.map((period) => Number(byPeriod.get(period)?.total_tokens || 0)),
            requestValues: periods.map((period) => Number(byPeriod.get(period)?.requests || 0)),
            costValues: periods.map((period) => Number(byPeriod.get(period)?.estimated_cost_usd || 0)),
          };
        });
        selectedSeries = new Set(rawSeries.map((series) => series.id));
        renderHourlyLegend();
        renderHourly();
        status.textContent = rawSeries.length ? "" : "所选时间范围暂无用户用量。";
      } catch (error) {
        svg.replaceChildren();
        status.textContent = "趋势数据加载失败，请稍后重试。";
      } finally {
        status.classList.remove("is-loading");
        hourlyChart.classList.remove("is-loading");
        rangeButtons().forEach((button) => { button.disabled = false; });
        if (submit) submit.disabled = false;
      }
    };
    filterForm?.querySelectorAll('input[type="datetime-local"]').forEach((input) => {
      input.addEventListener("change", () => {
        setActiveRange("");
        updateFilterHint();
      });
    });
    filterForm?.querySelectorAll('[name="granularity"]').forEach((input) => {
      input.addEventListener("change", () => {
        activeRangeId = "";
        renderQuickRanges();
        loadHourly();
      });
    });
    filterForm?.addEventListener("submit", (event) => {
      event.preventDefault();
      loadHourly();
    });
    metricSelect?.addEventListener("change", renderHourly);
    zoomInButton?.addEventListener("click", () => zoomViewport(0.6));
    zoomOutButton?.addEventListener("click", () => zoomViewport(1.7));
    zoomResetButton?.addEventListener("click", () => {
      viewportStart = 0;
      viewportSize = periods.length;
      renderHourly();
    });
    panInput?.addEventListener("input", () => {
      viewportStart = Number(panInput.value || 0);
      renderHourly();
    });
    svg?.addEventListener("wheel", (event) => {
      event.preventDefault();
      const rect = svg.getBoundingClientRect();
      zoomViewport(event.deltaY < 0 ? 0.75 : 1.35, (event.clientX - rect.left) / Math.max(rect.width, 1));
    }, { passive: false });
    svg?.addEventListener("pointerdown", (event) => {
      dragStartX = event.clientX;
      dragStartIndex = viewportStart;
      svg.setPointerCapture(event.pointerId);
      svg.classList.add("is-dragging");
    });
    svg?.addEventListener("pointermove", (event) => {
      if (dragStartX === null || viewportSize >= periods.length) return;
      const width = Math.max(svg.getBoundingClientRect().width, 1);
      viewportStart = dragStartIndex - Math.round((event.clientX - dragStartX) / width * viewportSize);
      renderHourly();
    });
    const stopDragging = () => {
      dragStartX = null;
      svg?.classList.remove("is-dragging");
    };
    svg?.addEventListener("pointerup", stopDragging);
    svg?.addEventListener("pointercancel", stopDragging);
    renderQuickRanges();
    loadHourly();
  }

  const multiChart = document.querySelector("[data-multi-usage-chart]");
  if (multiChart) {
    const svg = multiChart.querySelector("svg");
    const status = multiChart.querySelector(".chart-status");
    const legend = multiChart.querySelector("[data-chart-legend]");
    const totalSummary = document.querySelector("[data-chart-total-summary]");
    const totalSummaryValue = totalSummary?.querySelector("[data-chart-total-value]");
    const totalSummaryDate = totalSummary?.querySelector("[data-chart-total-date]");
    const totalSummaryMetric = totalSummary?.querySelector(".chart-total-copy > span");
    const totalTrend = totalSummary?.querySelector("[data-chart-total-trend]");
    const metricSelect = document.querySelector("[data-multi-chart-metric]");
    const start = multiChart.dataset.start;
    const end = multiChart.dataset.end;
    const dates = datesBetween(start, end);
    const colors = ["#2563eb", "#5b7bd5", "#16a34a", "#9333ea", "#ea580c", "#0891b2", "#be123c", "#4f46e5"];
    let rawSeries = [];
    let displaySeries = [];
    let selectedSeries = new Set();

    const renderTotalTrend = (values, metric) => {
      if (!totalTrend || !values.length) return;
      const metricLabel = metric === "cost" ? "费用" : metric === "requests" ? "请求数" : "Token";
      if (totalSummaryMetric) totalSummaryMetric.textContent = `30 天总${metricLabel}`;
      if (totalSummary) totalSummary.title = `最近 30 天全部用户${metricLabel}总量走势`;
      const namespace = "http://www.w3.org/2000/svg";
      const add = (name, attributes) => {
        const node = document.createElementNS(namespace, name);
        Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
        totalTrend.appendChild(node);
        return node;
      };
      const width = 180;
      const height = 48;
      const horizontalPadding = 4;
      const verticalPadding = 5;
      const plotWidth = width - horizontalPadding * 2;
      const plotHeight = height - verticalPadding * 2;
      const maxValue = Math.max(...values, 1);
      const points = values.map((value, index) => ({
        x: horizontalPadding + plotWidth * index / Math.max(values.length - 1, 1),
        y: verticalPadding + plotHeight - Number(value || 0) / maxValue * plotHeight,
      }));
      totalTrend.replaceChildren();
      const areaPath = `M ${points[0].x},${height - verticalPadding} L ${points.map((point) => `${point.x},${point.y}`).join(" L ")} L ${points.at(-1).x},${height - verticalPadding} Z`;
      add("path", { d: areaPath, class: "chart-total-sparkline-area" });
      add("polyline", { points: points.map((point) => `${point.x},${point.y}`).join(" "), class: "chart-total-sparkline-line" });
      const guide = add("line", { x1: points.at(-1).x, x2: points.at(-1).x, y1: verticalPadding, y2: height - verticalPadding, class: "chart-total-sparkline-guide", opacity: "0" });
      const focus = add("circle", { cx: points.at(-1).x, cy: points.at(-1).y, r: 3.2, class: "chart-total-sparkline-point" });
      const showPoint = (position) => {
        const point = points[position];
        focus.setAttribute("cx", String(point.x));
        focus.setAttribute("cy", String(point.y));
        guide.setAttribute("x1", String(point.x));
        guide.setAttribute("x2", String(point.x));
        guide.setAttribute("opacity", position === points.length - 1 ? "0" : "1");
        const formatValue = metric === "cost" ? formatUsd : formatToken;
        if (totalSummaryValue) totalSummaryValue.textContent = formatValue(values[position]);
        if (totalSummaryDate) totalSummaryDate.textContent = `${position === points.length - 1 ? "今日" : dates[position].slice(5)} · 全部用户`;
      };
      const hover = add("rect", { x: 0, y: 0, width, height, class: "chart-total-sparkline-hover" });
      hover.addEventListener("pointermove", (event) => {
        const rect = totalTrend.getBoundingClientRect();
        const position = Math.max(0, Math.min(values.length - 1, Math.round((event.clientX - rect.left) / Math.max(rect.width, 1) * (values.length - 1))));
        showPoint(position);
      });
      hover.addEventListener("pointerleave", () => showPoint(values.length - 1));
      showPoint(values.length - 1);
    };

    const renderSelectedSeries = () => {
      const metric = metricSelect?.value || "tokens";
      const selected = displaySeries.filter((series) => selectedSeries.has(series.id)).map((series) => ({
        ...series,
        values: metric === "cost" ? series.costValues : metric === "requests" ? series.requestValues : series.tokenValues,
      }));
      const metricTotals = rawSeries.map((series) => ({
        values: metric === "cost" ? series.costValues : metric === "requests" ? series.requestValues : series.tokenValues,
      }));
      const dailyTotals = dates.map((_, index) => rawSeries.reduce((sum, series) => {
        const values = metric === "cost" ? series.costValues : metric === "requests" ? series.requestValues : series.tokenValues;
        return sum + Number(values[index] || 0);
      }, 0));
      renderTotalTrend(dailyTotals, metric);
      renderChart(svg, dates, selected, {
        aggregateHover: rawSeries.length > 0 && selected.length > 0,
        smooth: true,
        tooltip: multiChart.querySelector("[data-chart-tooltip]"),
        tooltipSeries: selected,
        totalSeries: metricTotals,
        totalLabel: metric === "cost" ? "当日总费用" : metric === "requests" ? "当日总请求数" : "当日总 Token",
        showTotalInTooltip: true,
        formatter: metric === "cost" ? formatUsd : formatToken,
        suffix: metric === "cost" ? "USD" : metric === "requests" ? "次" : "Token",
      });
    };

    const renderLegend = () => {
      if (!legend) return;
      legend.replaceChildren();
      if (!displaySeries.length) return;
      const actions = document.createElement("div");
      actions.className = "chart-legend-actions";
      [["显示全部", true], ["全部隐藏", false]].forEach(([labelText, select]) => {
        const action = document.createElement("button");
        action.type = "button";
        action.className = "chart-legend-action";
        action.textContent = labelText;
        action.addEventListener("click", () => {
          selectedSeries = select ? new Set(displaySeries.map((series) => series.id)) : new Set();
          renderLegend();
          renderSelectedSeries();
        });
        actions.appendChild(action);
      });
      displaySeries.forEach((series) => {
        const item = document.createElement("button");
        item.type = "button";
        item.className = "chart-legend-item";
        item.style.setProperty("--legend-color", series.color);
        item.setAttribute("aria-pressed", String(selectedSeries.has(series.id)));
        item.title = series.label;
        const swatch = document.createElement("i");
        swatch.className = "chart-legend-swatch";
        const label = document.createElement("span");
        label.textContent = series.label;
        item.append(swatch, label);
        item.addEventListener("click", () => {
          if (selectedSeries.has(series.id)) selectedSeries.delete(series.id);
          else selectedSeries.add(series.id);
          renderLegend();
          renderSelectedSeries();
        });
        legend.appendChild(item);
      });
      legend.appendChild(actions);
    };

    const buildDisplaySeries = () => {
      displaySeries = rawSeries.map((series, index) => ({
        ...series,
        color: colors[index % colors.length],
      }));
      selectedSeries = new Set(displaySeries.map((series) => series.id));
    };

    const loadChart = async () => {
      status.textContent = "正在加载趋势数据...";
      try {
        const response = await fetch(`/api/analysis/daily-by-key?${new URLSearchParams({ start, end })}`);
        if (!response.ok) throw new Error("request failed");
        const payload = await response.json();
        rawSeries = (payload.items || []).map((item) => {
          const byDate = new Map((item.points || []).map((point) => [point.period, point]));
          const tokenValues = dates.map((date) => Number(byDate.get(date)?.total_tokens || 0));
          return {
            id: String(item.api_key_id),
            label: item.label,
            tokenValues,
            costValues: dates.map((date) => Number(byDate.get(date)?.estimated_cost_usd || 0)),
            totalTokens: tokenValues.reduce((sum, value) => sum + value, 0),
            requestValues: dates.map((date) => Number(byDate.get(date)?.requests || 0)),
          };
        });
        buildDisplaySeries();
        renderLegend();
        renderSelectedSeries();
        status.textContent = "";
      } catch (error) {
        svg.replaceChildren();
        status.textContent = "趋势数据加载失败，请稍后重试。";
      }
    };
    metricSelect?.addEventListener("change", renderSelectedSeries);
    loadChart();
  }
})();
