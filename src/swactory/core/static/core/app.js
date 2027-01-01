// Shows times in the browser's time zone, keeps a log scrolled to its end, and shows a dashboard repository's open PRs or issues.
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

  // A dashboard count of open PRs or issues shows its list in the row below it, and hides it when clicked again.
  // htmx loads the list; this only shows and hides the row, which also stops a request to hide it.
  function toggledRow(event) {
    const button = event.detail.elt;
    if (!(button instanceof HTMLButtonElement) || !button.classList.contains("count-toggle")) {
      return [null, null];
    }
    return [button, document.getElementById(button.getAttribute("aria-controls"))];
  }

  document.addEventListener("htmx:beforeRequest", (event) => {
    const [button, row] = toggledRow(event);
    if (!row) {
      return;
    }
    const wasOpen = button.getAttribute("aria-expanded") === "true";
    for (const toggle of document.querySelectorAll(".count-toggle")) {
      if (toggle.getAttribute("aria-controls") === row.id) {
        toggle.setAttribute("aria-expanded", "false");
      }
    }
    if (wasOpen) {
      event.preventDefault();
      row.hidden = true;
      return;
    }
    button.setAttribute("aria-expanded", "true");
    row.querySelector(".item-pages")?.replaceChildren();
    row.hidden = false;
  });

  document.addEventListener("htmx:afterRequest", (event) => {
    const [button, row] = toggledRow(event);
    if (!row || event.detail.successful) {
      return;
    }
    // Clicking the count again then retries rather than hiding the row.
    button.setAttribute("aria-expanded", "false");
    const message = document.createElement("p");
    message.setAttribute("role", "alert");
    message.className = "repo-error";
    message.textContent = "Couldn't load the items. Click the count again to try again.";
    row.querySelector(".item-pages")?.replaceChildren(message);
  });

  // A list that was cleared while its request was out, as when another count was clicked, no longer wants its answer.
  document.addEventListener("htmx:beforeSwap", (event) => {
    const source = event.detail.requestConfig?.elt;
    if (source instanceof Element && !source.isConnected) {
      event.detail.shouldSwap = false;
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
