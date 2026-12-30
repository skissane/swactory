// Shows times in the browser's time zone, and keeps a log scrolled to its end.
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
