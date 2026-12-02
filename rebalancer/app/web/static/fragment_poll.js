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
      const next = template.content.firstElementChild;
      if (!next) throw new Error("Fragment response was empty");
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

  document
    .querySelectorAll('[data-poll-url][data-checking="true"]')
    .forEach((current) => window.setTimeout(() => poll(current), 1000));
})();
