// Theme (light / dark / system) and sidebar (expanded / collapsed / mobile open).
(function () {
  "use strict";
  const root = document.documentElement;
  const mobile = () => window.matchMedia("(max-width: 860px)").matches;

  function setTheme(theme) {
    if (theme === "system") {
      root.removeAttribute("data-theme");
      localStorage.removeItem("platen-theme");
    } else {
      root.setAttribute("data-theme", theme);
      localStorage.setItem("platen-theme", theme);
    }
    document.querySelectorAll("[data-theme-label]").forEach((el) => {
      el.textContent = theme === "system" ? "System theme" : theme === "dark" ? "Dark theme" : "Light theme";
    });
  }

  function currentTheme() {
    return localStorage.getItem("platen-theme") || "system";
  }

  document.addEventListener("click", (e) => {
    const themeBtn = e.target.closest("[data-action='theme']");
    if (themeBtn) {
      const order = ["system", "light", "dark"];
      setTheme(order[(order.indexOf(currentTheme()) + 1) % order.length]);
      return;
    }
    const sideBtn = e.target.closest("[data-action='sidebar']");
    if (sideBtn) {
      if (mobile()) {
        root.setAttribute("data-sidebar", root.getAttribute("data-sidebar") === "open" ? "closed" : "open");
      } else {
        const collapsed = root.getAttribute("data-sidebar") === "collapsed";
        root.setAttribute("data-sidebar", collapsed ? "expanded" : "collapsed");
        localStorage.setItem("platen-sidebar", collapsed ? "expanded" : "collapsed");
      }
      return;
    }
    if (e.target.closest(".scrim")) root.setAttribute("data-sidebar", "closed");
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "b" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      document.querySelector("[data-action='sidebar']")?.click();
    }
    if (e.key === "Escape" && root.getAttribute("data-sidebar") === "open") root.setAttribute("data-sidebar", "closed");
  });

  setTheme(currentTheme());

  // Small behaviours declared in the templates with data attributes, so the
  // Content-Security-Policy can forbid inline scripts and event handlers.
  document.addEventListener("change", (e) => {
    const el = e.target;
    if (el.matches("select[data-autosubmit]")) el.form.submit();
    else if (el.matches("select[data-navigate]")) {
      window.location = el.dataset.navigate + encodeURIComponent(el.value);
    } else if (el.matches("input[data-reveals]")) {
      const target = document.getElementById(el.dataset.reveals);
      if (target) target.hidden = !el.checked;
    }
  });
  document.addEventListener("submit", (e) => {
    const form = e.target;
    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
      e.preventDefault();
      return;
    }
    form.querySelectorAll("[data-busy]").forEach((b) => b.setAttribute("aria-busy", "true"));
  });
  document.addEventListener("click", (e) => {
    if (e.target.closest("a[data-back]") && window.history.length > 1) {
      e.preventDefault();
      window.history.back();
    }
  });

  // Scan pages: drag a page onto another to move it there.
  let dragged = null;
  document.addEventListener("dragstart", (e) => {
    const page = e.target.closest?.("[data-sortable] [data-page]");
    if (!page) return;
    dragged = page;
    page.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", page.dataset.page);
  });
  document.addEventListener("dragover", (e) => {
    const over = dragged && e.target.closest("[data-sortable] [data-page]");
    if (!over || over === dragged || over.parentElement !== dragged.parentElement) return;
    e.preventDefault();
    const list = [...over.parentElement.children];
    over.parentElement.insertBefore(dragged, list.indexOf(dragged) < list.indexOf(over) ? over.nextSibling : over);
  });
  document.addEventListener("dragend", async () => {
    if (!dragged) return;
    const container = dragged.closest("[data-sortable]");
    dragged.classList.remove("dragging");
    dragged = null;
    const body = new URLSearchParams();
    container.querySelectorAll("[data-page]").forEach((p) => body.append("page", p.dataset.page));
    const response = await fetch(container.dataset.sortable, { method: "POST", body, credentials: "same-origin" });
    const target = document.querySelector(container.dataset.sortableTarget);
    if (response.ok && target) {
      target.outerHTML = await response.text();
      const fresh = document.querySelector(container.dataset.sortableTarget);
      if (fresh && window.htmx) window.htmx.process(fresh);
    }
  });

  // Crop tool: drag a rectangle over the preview; the form gets fractions of the page.
  document.querySelectorAll("[data-cropper]").forEach((cropper) => {
    const form = cropper.closest("form");
    const box = cropper.querySelector(".crop-box");
    const img = cropper.querySelector("img");
    const field = (name) => form.querySelector(`input[name="${name}"]`);
    const clamp = (v) => Math.min(Math.max(v, 0), 1);
    let start = null;

    function show() {
      const l = +field("left").value, t = +field("top").value, r = +field("right").value, b = +field("bottom").value;
      const full = l <= 0 && t <= 0 && r >= 1 && b >= 1;
      box.hidden = full;
      cropper.classList.toggle("has-crop", !full);
      Object.assign(box.style, { left: `${l * 100}%`, top: `${t * 100}%`, width: `${(r - l) * 100}%`, height: `${(b - t) * 100}%` });
    }
    function point(e) {
      const rect = img.getBoundingClientRect();
      return [clamp((e.clientX - rect.left) / rect.width), clamp((e.clientY - rect.top) / rect.height)];
    }
    cropper.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      cropper.setPointerCapture(e.pointerId);
      start = point(e);
    });
    cropper.addEventListener("pointermove", (e) => {
      if (!start) return;
      const [x, y] = point(e);
      field("left").value = Math.min(start[0], x).toFixed(4);
      field("right").value = Math.max(start[0], x).toFixed(4);
      field("top").value = Math.min(start[1], y).toFixed(4);
      field("bottom").value = Math.max(start[1], y).toFixed(4);
      show();
    });
    const stop = () => { start = null; };
    cropper.addEventListener("pointerup", stop);
    cropper.addEventListener("pointercancel", stop);
    if (img.complete) show(); else img.addEventListener("load", show);
  });
})();
