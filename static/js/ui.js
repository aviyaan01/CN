/* Shared UI utilities: theme, toasts, accessible modal, Ctrl+K palette, presenter mode, guided tour */

const THEME_KEY = "netchat_theme";
const PRESENTER_KEY = "netchat_presenter";
const TOUR_DONE_KEY = "netchat_tour_done";

export function apiUrl(path) {
  const base = (window.NETCHAT && window.NETCHAT.API_BASE) || "";
  return base.replace(/\/+$/, "") + path;
}

export function wsUrl(path) {
  const base = (window.NETCHAT && window.NETCHAT.WS_BASE) || "";
  if (base) return base.replace(/\/+$/, "") + path;
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}${path}`;
}

export function applyTheme(theme, persist = true) {
  const isLight = theme === "light";
  const resolved = isLight ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", resolved);
  document.documentElement.style.colorScheme = resolved;
  if (persist) {
    try {
      localStorage.setItem(THEME_KEY, resolved);
    } catch {
      // Ignore storage restrictions
    }
  }
  const btn = document.getElementById("theme-toggle");
  if (btn) {
    btn.setAttribute("aria-label", isLight ? "Switch to dark theme" : "Switch to light theme");
    btn.textContent = isLight ? "Dark" : "Light";
  }
}

let _themeMediaListenerBound = false;
export function initTheme() {
  let saved = null;
  try {
    saved = localStorage.getItem(THEME_KEY);
  } catch {
    saved = null;
  }
  const hasSaved = saved === "light" || saved === "dark";
  const sysLight = Boolean(window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches);
  applyTheme(hasSaved ? saved : (sysLight ? "light" : "dark"), false);

  if (!_themeMediaListenerBound && window.matchMedia) {
    _themeMediaListenerBound = true;
    const mq = window.matchMedia("(prefers-color-scheme: light)");
    const onSysChange = (ev) => {
      try {
        const currentSaved = localStorage.getItem(THEME_KEY);
        if (currentSaved === "light" || currentSaved === "dark") return;
      } catch {}
      applyTheme(ev.matches ? "light" : "dark", false);
    };
    if (typeof mq.addEventListener === "function") mq.addEventListener("change", onSysChange);
  }
}

export function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme");
  applyTheme(current === "light" ? "dark" : "light", true);
}

export function applyPresenter(on) {
  document.documentElement.setAttribute("data-presenter", on ? "true" : "false");
  try {
    localStorage.setItem(PRESENTER_KEY, on ? "true" : "false");
  } catch {
    // Ignore
  }
  const btn = document.getElementById("presenter-toggle");
  if (btn) {
    btn.classList.toggle("btn-primary", on);
    btn.textContent = on ? "Presenter: ON" : "Presenter";
  }
}

export function initPresenter() {
  let saved = false;
  try {
    saved = localStorage.getItem(PRESENTER_KEY) === "true";
  } catch {
    saved = false;
  }
  applyPresenter(saved);
}

let toastContainer = null;
const TOAST_ICONS = {
  success: "✓",
  error: "!",
  warning: "⚠",
  info: "i",
};

function ensureToastContainer() {
  if (!toastContainer) {
    toastContainer = document.createElement("div");
    toastContainer.className = "toast-container";
    toastContainer.setAttribute("aria-live", "polite");
    toastContainer.setAttribute("aria-atomic", "false");
    document.body.appendChild(toastContainer);
  }
  return toastContainer;
}

/**
 * Unified accessible toast manager supporting status variants, dismiss button,
 * progress indicator, and action/Undo callbacks.
 */
export function showToast(message, options = {}) {
  const opts = typeof options === "string" ? { type: options } : (options || {});
  const type = TOAST_ICONS[opts.type] ? opts.type : "info";
  const duration = Number.isFinite(opts.duration) ? Math.max(0, Number(opts.duration)) : 3200;
  const actionLabel = opts.actionLabel ? String(opts.actionLabel) : "";
  const onAction = typeof opts.onAction === "function" ? opts.onAction : null;
  const onExpire = typeof opts.onExpire === "function" ? opts.onExpire : null;

  const container = ensureToastContainer();
  while (container.children.length >= 5) {
    const oldest = container.firstElementChild;
    if (oldest) oldest.remove();
    else break;
  }

  const el = document.createElement("div");
  el.className = `toast toast-${type}`;
  el.setAttribute("role", type === "error" || type === "warning" ? "alert" : "status");

  const icon = document.createElement("span");
  icon.className = "toast-icon";
  icon.setAttribute("aria-hidden", "true");
  icon.textContent = TOAST_ICONS[type];

  const body = document.createElement("span");
  body.className = "toast-body";
  body.textContent = String(message || "");

  el.append(icon, body);

  let settled = false;
  let timerId = null;

  const finish = (reason) => {
    if (settled) return;
    settled = true;
    if (timerId) { clearTimeout(timerId); timerId = null; }
    el.classList.add("toast-leaving");
    setTimeout(() => el.remove(), 160);
    if (reason === "expire" && onExpire) {
      try { onExpire(); } catch {}
    }
  };

  if (actionLabel && onAction) {
    const actBtn = document.createElement("button");
    actBtn.type = "button";
    actBtn.className = "toast-action";
    actBtn.textContent = actionLabel;
    actBtn.addEventListener("click", () => {
      if (settled) return;
      settled = true;
      if (timerId) { clearTimeout(timerId); timerId = null; }
      el.classList.add("toast-leaving");
      setTimeout(() => el.remove(), 120);
      try { onAction(); } catch {}
    });
    el.appendChild(actBtn);
  }

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "toast-close";
  closeBtn.setAttribute("aria-label", "Dismiss notification");
  closeBtn.textContent = "×";
  closeBtn.addEventListener("click", () => finish("expire"));
  el.appendChild(closeBtn);

  if (duration > 0) {
    const bar = document.createElement("span");
    bar.className = "toast-progress";
    bar.style.animationDuration = `${duration}ms`;
    el.appendChild(bar);
    timerId = setTimeout(() => finish("expire"), duration);
  }

  container.appendChild(el);
  return {
    dismiss: () => finish("expire"),
    cancel: () => finish("cancel"),
  };
}

export function toast(message, kind = "info", durationMs = 3200) {
  return showToast(message, { type: kind, duration: durationMs });
}

// --- Inline field-level form validation helpers ---
function _errorAnchorFor(inputEl) {
  const pwWrap = inputEl.closest(".pw-row");
  return pwWrap || inputEl;
}

export function setFieldError(inputEl, message) {
  if (!inputEl) return;
  const msg = String(message || "").trim();
  if (!msg) { clearFieldError(inputEl); return; }
  inputEl.classList.add("is-invalid");
  inputEl.setAttribute("aria-invalid", "true");
  const anchor = _errorAnchorFor(inputEl);
  let errEl = anchor.parentElement?.querySelector(`.field-error[data-for="${inputEl.id}"]`);
  if (!errEl) {
    errEl = document.createElement("span");
    errEl.className = "field-error";
    errEl.setAttribute("role", "alert");
    if (inputEl.id) {
      errEl.dataset.for = inputEl.id;
      errEl.id = `${inputEl.id}-error`;
      inputEl.setAttribute("aria-describedby", errEl.id);
    }
    anchor.insertAdjacentElement("afterend", errEl);
  }
  errEl.textContent = msg;
  errEl.hidden = false;
}

export function clearFieldError(inputEl) {
  if (!inputEl) return;
  inputEl.classList.remove("is-invalid");
  inputEl.removeAttribute("aria-invalid");
  const anchor = _errorAnchorFor(inputEl);
  const errEl = anchor.parentElement?.querySelector(`.field-error[data-for="${inputEl.id}"]`);
  if (errEl) {
    errEl.textContent = "";
    errEl.hidden = true;
  }
}

export function clearFormErrors(formEl) {
  if (!formEl) return;
  formEl.querySelectorAll(".is-invalid").forEach((el) => {
    el.classList.remove("is-invalid");
    el.removeAttribute("aria-invalid");
  });
  formEl.querySelectorAll(".field-error").forEach((el) => {
    el.textContent = "";
    el.hidden = true;
  });
  formEl.querySelectorAll(".error-text").forEach((el) => {
    el.textContent = "";
    el.hidden = true;
  });
}

export function bindClearErrorsOnInput(formEl) {
  if (!formEl || formEl.dataset.errClearBound === "1") return;
  formEl.dataset.errClearBound = "1";
  const handler = (e) => {
    const t = e.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT")) {
      clearFieldError(t);
    }
  };
  formEl.addEventListener("input", handler);
  formEl.addEventListener("change", handler);
}

export function confirmModal({ title, body, confirmText = "Confirm", danger = false }) {
  return new Promise((resolve) => {
    const prevFocus = document.activeElement;
    const backdrop = document.createElement("div");
    backdrop.className = "modal-backdrop";
    backdrop.setAttribute("role", "dialog");
    backdrop.setAttribute("aria-modal", "true");

    const card = document.createElement("div");
    card.className = "modal-card";

    const h = document.createElement("h3");
    h.className = "section-title";
    h.textContent = title;

    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = body;

    const actions = document.createElement("div");
    actions.className = "modal-actions";

    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "btn";
    cancelBtn.textContent = "Cancel";

    const okBtn = document.createElement("button");
    okBtn.type = "button";
    okBtn.className = "btn " + (danger ? "btn-danger" : "btn-primary");
    okBtn.textContent = confirmText;

    actions.append(cancelBtn, okBtn);
    card.append(h, p, actions);
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);

    function close(val) {
      document.removeEventListener("keydown", onKey);
      backdrop.remove();
      if (prevFocus && typeof prevFocus.focus === "function") prevFocus.focus();
      resolve(val);
    }

    function onKey(e) {
      if (e.key === "Escape") close(false);
      if (e.key === "Tab") {
        const focusables = [cancelBtn, okBtn];
        const idx = focusables.indexOf(document.activeElement);
        e.preventDefault();
        focusables[(idx + 1) % focusables.length].focus();
      }
    }

    cancelBtn.addEventListener("click", () => close(false));
    okBtn.addEventListener("click", () => close(true));
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) close(false);
    });
    document.addEventListener("keydown", onKey);
    okBtn.focus();
  });
}

export function openShortcutsModal() {
  const backdrop = document.createElement("div");
  backdrop.className = "modal-backdrop";
  const card = document.createElement("div");
  card.className = "modal-card";

  const h = document.createElement("h3");
  h.className = "section-title";
  h.textContent = "Keyboard Shortcuts";

  const list = document.createElement("div");
  const shortcuts = [
    ["Ctrl + K", "Open Command Palette"],
    ["?", "Show Keyboard Shortcuts"],
    ["Enter", "Send message (in chat)"],
    ["Shift + Enter", "New line (in chat)"],
    ["/", "Slash command autocomplete"],
    ["Esc", "Close modals / palette"],
  ];
  for (const [k, desc] of shortcuts) {
    const row = document.createElement("div");
    row.style.display = "flex";
    row.style.justifyContent = "space-between";
    row.style.padding = "4px 0";
    const ks = document.createElement("code");
    ks.textContent = k;
    const ds = document.createElement("span");
    ds.className = "muted";
    ds.textContent = desc;
    row.append(ks, ds);
    list.appendChild(row);
  }

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "btn btn-primary";
  closeBtn.textContent = "Close";
  closeBtn.addEventListener("click", () => backdrop.remove());

  card.append(h, list, closeBtn);
  backdrop.appendChild(card);
  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop) backdrop.remove();
  });
  document.addEventListener("keydown", function esc(e) {
    if (e.key === "Escape") {
      backdrop.remove();
      document.removeEventListener("keydown", esc);
    }
  });
  document.body.appendChild(backdrop);
  closeBtn.focus();
}

export function openCommandPalette(extraCommands = []) {
  const commands = [
    { label: "Go to Chat", hint: "/", action: () => (window.location.href = "/") },
    { label: "Go to Socket Lifecycle", hint: "/lifecycle", action: () => (window.location.href = "/lifecycle") },
    { label: "Go to Network Dashboard", hint: "/dashboard", action: () => (window.location.href = "/dashboard") },
    { label: "Go to Network Lab", hint: "/network-lab", action: () => (window.location.href = "/network-lab") },
    { label: "Go to Architecture", hint: "/architecture", action: () => (window.location.href = "/architecture") },
    { label: "Toggle Dark / Light Theme", hint: "Theme", action: toggleTheme },
    { label: "Toggle Presenter Mode", hint: "Demo", action: () => applyPresenter(document.documentElement.getAttribute("data-presenter") !== "true") },
    { label: "Start Guided Tour", hint: "Help", action: () => startGuidedTour(true) },
    ...extraCommands,
  ];

  const backdrop = document.createElement("div");
  backdrop.className = "modal-backdrop";
  const card = document.createElement("div");
  card.className = "modal-card";

  const input = document.createElement("input");
  input.type = "text";
  input.placeholder = "Type a command...";

  const ul = document.createElement("ul");
  ul.className = "cmd-palette-list";
  let selectedIdx = 0;
  let filtered = commands;

  function render() {
    ul.replaceChildren();
    const q = input.value.trim().toLowerCase();
    filtered = commands.filter((c) => c.label.toLowerCase().includes(q));
    if (selectedIdx >= filtered.length) selectedIdx = 0;

    filtered.forEach((cmd, idx) => {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "cmd-palette-item" + (idx === selectedIdx ? " active" : "");
      const lbl = document.createElement("span");
      lbl.textContent = cmd.label;
      const hint = document.createElement("span");
      hint.className = "muted";
      hint.textContent = cmd.hint || "";
      btn.append(lbl, hint);
      btn.addEventListener("click", () => {
        backdrop.remove();
        cmd.action();
      });
      li.appendChild(btn);
      ul.appendChild(li);
    });
  }

  input.addEventListener("input", () => {
    selectedIdx = 0;
    render();
  });

  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      selectedIdx = (selectedIdx + 1) % Math.max(1, filtered.length);
      render();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      selectedIdx = (selectedIdx - 1 + Math.max(1, filtered.length)) % Math.max(1, filtered.length);
      render();
    } else if (e.key === "Enter" && filtered[selectedIdx]) {
      e.preventDefault();
      backdrop.remove();
      filtered[selectedIdx].action();
    } else if (e.key === "Escape") {
      backdrop.remove();
    }
  });

  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop) backdrop.remove();
  });

  card.append(input, ul);
  backdrop.appendChild(card);
  document.body.appendChild(backdrop);
  render();
  input.focus();
}

export function startGuidedTour(force = false) {
  if (!force) {
    try {
      if (localStorage.getItem(TOUR_DONE_KEY) === "true") return;
    } catch {
      // Continue
    }
  }

  const steps = [
    { selector: 'a[href="/"]', title: "1. Chat", text: "Real-time rooms, Bangla UTF-8, AES-GCM encryption, and chunked file transfer." },
    { selector: 'a[href="/lifecycle"]', title: "2. Socket Lifecycle", text: "Watch TCP socket(), bind(), listen(), accept(), recv(), send(), and close() live." },
    { selector: 'a[href="/dashboard"]', title: "3. Network Dashboard", text: "Monitor connected clients, byte throughput, RTT latency, and rate-limit hits." },
    { selector: 'a[href="/network-lab"]', title: "4. Network Lab", text: "Run ping, traceroute, TCP 3-way handshake probes, backlog queue, and Ethernet frame inspection." },
  ];

  let idx = 0;
  let card = document.createElement("div");
  card.className = "tour-card";
  document.body.appendChild(card);

  function clearHighlights() {
    document.querySelectorAll(".tour-highlight").forEach((el) => el.classList.remove("tour-highlight"));
  }

  function renderStep() {
    clearHighlights();
    const s = steps[idx];
    const target = document.querySelector(s.selector);
    if (target) target.classList.add("tour-highlight");

    card.replaceChildren();
    const h = document.createElement("strong");
    h.textContent = s.title;
    const p = document.createElement("p");
    p.className = "muted";
    p.style.margin = "0";
    p.textContent = s.text;

    const actions = document.createElement("div");
    actions.className = "modal-actions";

    const skipBtn = document.createElement("button");
    skipBtn.type = "button";
    skipBtn.className = "btn";
    skipBtn.textContent = "Finish";
    skipBtn.addEventListener("click", finish);

    const nextBtn = document.createElement("button");
    nextBtn.type = "button";
    nextBtn.className = "btn btn-primary";
    nextBtn.textContent = idx < steps.length - 1 ? "Next" : "Done";
    nextBtn.addEventListener("click", () => {
      if (idx < steps.length - 1) {
        idx += 1;
        renderStep();
      } else {
        finish();
      }
    });

    actions.append(skipBtn, nextBtn);
    card.append(h, p, actions);
  }

  function finish() {
    clearHighlights();
    card.remove();
    try {
      localStorage.setItem(TOUR_DONE_KEY, "true");
    } catch {
      // Ignore
    }
  }

  renderStep();
}

export function initAppShell(extraPaletteCommands = []) {
  initTheme();
  initPresenter();

  const themeBtn = document.getElementById("theme-toggle");
  if (themeBtn) themeBtn.addEventListener("click", toggleTheme);

  const presenterBtn = document.getElementById("presenter-toggle");
  if (presenterBtn) {
    presenterBtn.addEventListener("click", () => {
      const current = document.documentElement.getAttribute("data-presenter") === "true";
      applyPresenter(!current);
    });
  }

  const cmdBtn = document.getElementById("cmd-palette-btn");
  if (cmdBtn) cmdBtn.addEventListener("click", () => openCommandPalette(extraPaletteCommands));

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      openCommandPalette(extraPaletteCommands);
      return;
    }
    const tag = document.activeElement?.tagName;
    if (e.key === "?" && tag !== "INPUT" && tag !== "TEXTAREA") {
      e.preventDefault();
      openShortcutsModal();
    }
  });
}
