(() => {
  const poll = async (current) => {
    try {
      const response = await fetch(current.dataset.pollUrl, { credentials: "same-origin" });
      if (response.redirected && new URL(response.url).pathname === "/login") {
        window.location.assign("/login");
        return;
      }
      if (!response.ok) throw new Error("Fragment refresh failed");
      const template = document.createElement("template");
      template.innerHTML = (await response.text()).trim();
      if (!current.isConnected) return;
      const next = template.content.firstElementChild;
      if (!next || next.id !== current.id) throw new Error("Fragment response did not match the page");
      const updates = Array.from(template.content.children, (fragment) => {
        const target = document.getElementById(fragment.id);
        if (!target) throw new Error("Fragment target was not found");
        return { target, fragment };
      });
      const focused = document.activeElement;
      const restoreFocus = focused?.id && updates.some(({ target }) => target.contains(focused));
      for (const { target, fragment } of updates) {
        target.replaceChildren(...fragment.childNodes);
      }
      current.dataset.checking = next.dataset.checking;
      current.setAttribute("aria-busy", next.getAttribute("aria-busy"));
      if (restoreFocus && !focused.isConnected && document.activeElement === document.body) {
        document.getElementById(focused.id)?.focus({ preventScroll: true });
      }
      if (current.dataset.checking === "true") {
        window.setTimeout(() => poll(current), 1000);
      }
    } catch (_error) {
      window.setTimeout(() => poll(current), 2000);
    }
  };

  document
    .querySelectorAll('[data-poll-url][data-checking="true"]')
    .forEach((current) => window.setTimeout(() => poll(current), 1000));
})();
