// Shows times in the browser's time zone, keeps a log scrolled to its end, and loads dashboard disclosures.
(() => {
  "use strict";

  const day = { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" };
  const second = { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" };
  const formats = {
    day: new Intl.DateTimeFormat(undefined, day),
    second: new Intl.DateTimeFormat(undefined, second),
  };

  function showLocalTimes(root) {
    for (const time of root.querySelectorAll("time[data-format]")) {
      time.textContent = formats[time.dataset.format].format(new Date(time.dateTime));
      time.title = time.dateTime;
      time.removeAttribute("data-format");
    }
  }

  const log = document.getElementById("log");
  let isAtEnd = true;

  function follow() {
    if (log && isAtEnd) {
      log.scrollTop = log.scrollHeight;
    }
  }

  // Someone who scrolls up is reading, so leave the log where it is until they scroll back down.
  log?.addEventListener("scroll", () => {
    isAtEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
  });

  document.addEventListener("htmx:afterSettle", () => {
    showLocalTimes(document);
    follow();
  });

  showLocalTimes(document);
  follow();

  // A dashboard disclosure loads its items when it's first opened, and again if that load failed.
  // toggle doesn't bubble, so it's caught on its way down.
  document.addEventListener(
    "toggle",
    (event) => {
      const details = event.target;
      if (details instanceof HTMLDetailsElement && details.open && details.dataset.openItems === "unloaded") {
        htmx.trigger(details, "open-items");
      }
    },
    true,
  );

  function isDisclosure(element) {
    return element instanceof HTMLDetailsElement && Boolean(element.dataset.openItems);
  }

  document.addEventListener("htmx:beforeRequest", (event) => {
    if (isDisclosure(event.detail.elt)) {
      event.detail.elt.dataset.openItems = "loading";
    }
  });

  document.addEventListener("htmx:afterRequest", (event) => {
    const details = event.detail.elt;
    if (!isDisclosure(details)) {
      return;
    }
    details.dataset.openItems = event.detail.successful ? "loaded" : "unloaded";
    const pages = details.querySelector(".item-pages");
    pages?.querySelector(".load-error")?.remove();
    if (!event.detail.successful) {
      const message = document.createElement("p");
      message.setAttribute("role", "alert");
      message.className = "repo-error load-error";
      message.textContent = "Couldn't load the items. Close and reopen this to try again.";
      pages?.prepend(message);
    }
  });

  const source = document.getElementById("id_repoutils_source");
  const ref = document.getElementById("id_repoutils_ref");
  if (source && ref && ref.parentElement) {
    const row = ref.parentElement;
    function toggleRef() {
      const needsRef = source.value === "version" || source.value === "git";
      row.hidden = !needsRef && !ref.value && !row.querySelector(".errorlist");
    }
    source.addEventListener("change", toggleRef);
    toggleRef();
  }
})();
