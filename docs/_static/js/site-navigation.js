(() => {
  const checkbox = document.getElementById("__navigation");
  const drawer = document.querySelector(".sidebar-drawer");
  const label = document.querySelector("label.nav-overlay-icon");
  if (!checkbox || !drawer || !label) return;

  const mobile = window.matchMedia("(width <= 63em)");
  const background = document.querySelectorAll(
    ".page > .main, .page > .mobile-header, .skip-to-content",
  );
  const button = document.createElement("button");
  drawer.id = "libvt-site-navigation";
  button.type = "button";
  button.className = label.className;
  button.setAttribute("aria-label", "Site navigation");
  button.setAttribute("aria-controls", drawer.id);
  button.append(...label.childNodes);
  label.replaceWith(button);

  function sync() {
    const wasOpen = button.getAttribute("aria-expanded") === "true";
    const open = mobile.matches && checkbox.checked;
    button.setAttribute("aria-expanded", String(open));
    drawer.inert = mobile.matches && !open;
    background.forEach((element) => { element.inert = open; });
    if (open) {
      drawer.setAttribute("role", "dialog");
      drawer.setAttribute("aria-modal", "true");
      drawer.setAttribute("aria-label", "Site navigation");
      if (!wasOpen) drawer.querySelector("a[href]")?.focus();
    } else {
      drawer.removeAttribute("role");
      drawer.removeAttribute("aria-modal");
      drawer.removeAttribute("aria-label");
      if (wasOpen && mobile.matches) button.focus();
    }
  }

  function close() {
    checkbox.checked = false;
    sync();
  }

  button.addEventListener("click", () => checkbox.click());
  checkbox.addEventListener("change", sync);
  mobile.addEventListener("change", close);
  document.addEventListener("gp-sphinx:navigated", close);
  window.addEventListener("hashchange", close);
  document.addEventListener("keydown", (event) => {
    if (event.defaultPrevented || !mobile.matches || !checkbox.checked) return;
    if (event.key === "Escape") {
      event.preventDefault();
      close();
    } else if (event.key === "Tab") {
      const controls = [...drawer.querySelectorAll("a[href], button, input, [tabindex]")]
        .filter((element) => element.tabIndex >= 0 &&
          !element.matches(":disabled") && element.getClientRects().length);
      const first = controls.at(0);
      const last = controls.at(-1);
      if (first && document.activeElement === (event.shiftKey ? first : last)) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
      }
    }
  });
  sync();
})();
