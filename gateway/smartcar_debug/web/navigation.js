// Hash routes also work under a gateway mounted at a non-root path.
const ROUTES = ["live", "logs", "flash", "records", "drive"];

export function createNavigation({readTab, saveTab, activate}) {
  const byId = id => document.getElementById(id);
  const controls = document.querySelectorAll("button[data-page]");
  const panels = ROUTES.map(byId);
  const nav = byId("pages");
  const setup = byId("setup");
  const network = byId("network");
  let current;

  const requested = () => {
    const hash = location.hash.slice(1);
    if (ROUTES.includes(hash)) return hash;
    if (ROUTES.includes(history.state?.workbenchPage)) return history.state.workbenchPage;
    // A new tab should never restore a command screen from a previous session.
    const saved = readTab("page");
    return saved !== "drive" && ROUTES.includes(saved) ? saved : "live";
  };

  function open(name, {fromUrl = false} = {}) {
    if (!ROUTES.includes(name) || name === current) return;
    const previous = current;
    current = name;
    if (!fromUrl) {
      const url = new URL(location.href);
      url.hash = name;
      history.pushState({workbenchPage: name}, "", url);
    } else if (!previous && !location.hash) {
      history.replaceState({...history.state, workbenchPage: name}, "", location.href);
    }
    if (previous) for (const modal of document.querySelectorAll("dialog[open]")) modal.close();
    if (name !== "drive") saveTab("page", name);
    document.body.dataset.page = name;
    for (const panel of panels) panel.hidden = panel.id !== name;
    byId("notes").hidden = name !== "live";
    byId("scheme-bar").hidden = name !== "live" && name !== "logs";
    for (const control of nav.querySelectorAll("[data-page]")) {
      if (control.dataset.page === name) control.setAttribute("aria-current", "page");
      else control.removeAttribute("aria-current");
    }
    activate(name, previous);
    if (previous) {
      window.scrollTo(0, 0);
      if (name === "drive") byId("drive-heading").focus({preventScroll: true});
      else if (previous === "drive") byId("open-drive").focus({preventScroll: true});
    }
  }

  for (const control of controls) control.addEventListener("click", () => open(control.dataset.page));
  const restore = () => open(requested(), {fromUrl: true});
  window.addEventListener("popstate", restore);
  window.addEventListener("hashchange", restore);
  for (const [drawer, other] of [[setup, network], [network, setup]]) {
    drawer.addEventListener("toggle", () => {
      if (drawer.open) other.open = false;
    });
  }
  function jump(id) {
    const target = byId(id);
    target.scrollIntoView({block: "start"});
    target.focus({preventScroll: true});
  }
  byId("jump-watch").onclick = byId("jump-from-list").onclick = () => jump("current-watch-title");
  byId("jump-symbols").onclick = () => jump("query");
  for (const [buttonId, contentId, label] of [
    ["fold-groups", "group-list", "分组"], ["fold-logs", "log-preview", "预览"],
  ]) {
    const button = byId(buttonId), content = byId(contentId);
    function fold(hidden) {
      content.hidden = hidden;
      button.setAttribute("aria-expanded", String(!hidden));
      button.textContent = (hidden ? "展开" : "收起") + label;
      saveTab(buttonId, hidden);
    }
    fold(readTab(buttonId) === true);
    button.onclick = () => fold(!content.hidden);
  }
  function dismissActions(exception, restoreFocus = false) {
    for (const details of document.querySelectorAll(".more-actions[open]")) {
      if (details === exception) continue;
      details.open = false;
      if (restoreFocus) details.querySelector("summary").focus();
    }
  }
  document.addEventListener("click", event => {
    const details = event.target.closest(".more-actions");
    dismissActions(event.target.closest("button") ? null : details);
  }, true);
  document.addEventListener("focusin", event => dismissActions(event.target.closest(".more-actions")));
  document.addEventListener("keydown", event => {
    if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.metaKey ||
        event.altKey || document.querySelector("dialog[open]") || current === "drive") return;
    if (event.key === "Escape") {
      if (document.querySelector(".more-actions[open]")) {
        dismissActions(null, true);
        return;
      }
      for (const drawer of [setup, network]) {
        if (!drawer.open) continue;
        drawer.open = false;
        drawer.querySelector("summary").focus();
      }
    }
    if (event.key !== "/" || current !== "live" ||
        event.target.closest("input, select, textarea, [contenteditable]")) return;
    event.preventDefault();
    jump("query");
    byId("query").select();
  });
  return {open, start: restore};
}
