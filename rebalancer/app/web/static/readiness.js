(() => {
  const initial = document.querySelector("#readiness-status");
  if (!initial || initial.dataset.checking !== "true") return;

  const poll = async (current) => {
    try {
      const response = await fetch("/readiness", { credentials: "same-origin" });
      if (response.redirected && new URL(response.url).pathname === "/login") {
        window.location.assign("/login");
        return;
      }
      if (!response.ok) throw new Error("Readiness refresh failed");
      const template = document.createElement("template");
      template.innerHTML = (await response.text()).trim();
      const next = template.content.firstElementChild;
      if (!next) throw new Error("Readiness response was empty");
      current.dataset.checking = next.dataset.checking;
      current.setAttribute("aria-busy", next.getAttribute("aria-busy"));
      current.replaceChildren(...next.childNodes);
      if (current.dataset.checking === "true") {
        window.setTimeout(() => poll(current), 1000);
      }
    } catch (_error) {
      window.setTimeout(() => poll(current), 2000);
    }
  };

  window.setTimeout(() => poll(initial), 1000);
})();
