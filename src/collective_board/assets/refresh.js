(() => {
  const target = document.querySelector("[data-refresh]");
  if (!target) return;
  async function refresh() {
    try {
      const response = await fetch(target.dataset.refresh, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const active = document.activeElement && document.activeElement.id;
      const scroll = window.scrollY;
      const next = document.createElement("template");
      next.innerHTML = await response.text();
      // Leave the hero attached so polling never restarts its sonar animation.
      const hero = target.querySelector(".hero");
      const nextHero = next.content.querySelector(".hero");
      if (hero && nextHero && hero.querySelector(".beacon").className === nextHero.querySelector(".beacon").className) {
        hero.querySelector("div").replaceWith(nextHero.querySelector("div"));
        nextHero.remove();
        for (const child of [...target.children]) {
          if (child !== hero) child.remove();
        }
        target.append(next.content);
      } else {
        target.replaceChildren(next.content);
      }
      delete target.dataset.error;
      delete document.body.dataset.linkError;
      document.querySelector("[data-link-label]").textContent = "LOCAL LINK";
      if (active) document.getElementById(active)?.focus();
      window.scrollTo(0, scroll);
      document.querySelector("[data-refreshed]").textContent = new Date().toLocaleTimeString();
    } catch (error) {
      target.dataset.error = String(error);
      document.body.dataset.linkError = "true";
      document.querySelector("[data-link-label]").textContent = "LINK INTERRUPTED";
    }
    setTimeout(refresh, 2000);
  }
  setTimeout(refresh, 2000);
})();
