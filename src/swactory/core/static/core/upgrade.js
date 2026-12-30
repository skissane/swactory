// Follows an upgrade while the controller restarts, until the host reports its outcome.
(() => {
  "use strict";
  const { status, health, expected } = document.getElementById("upgrade").dataset;
  const state = document.getElementById("state");
  const elapsed = document.getElementById("elapsed");
  const log = document.getElementById("upgrade-log");
  let started = Date.now() - Number(elapsed.textContent) * 1000;
  log.scrollTop = log.scrollHeight;

  setInterval(() => {
    const seconds = Math.floor((Date.now() - started) / 1000);
    elapsed.textContent = seconds;
    document.getElementById("slow").hidden = seconds < Number(expected);
  }, 1000);

  function sameCommit(left, right) {
    return Boolean(left && right) && (left.startsWith(right) || right.startsWith(left));
  }

  // The upgrade's status, or null while the controller can't answer.
  async function readStatus() {
    try {
      const response = await fetch(status, { cache: "no-store", signal: AbortSignal.timeout(5000) });
      // A login page, from an expired session or Cloudflare Access.
      if (response.redirected || response.status === 401 || response.status === 403) {
        location.reload();
        return null;
      }
      return response.ok ? await response.json() : null;
    } catch {
      return null;
    }
  }

  // The commit /healthz/ reports, or "" while it fails, as it does until the new controller has migrated.
  async function healthyCommit() {
    try {
      const response = await fetch(health, { cache: "no-store", signal: AbortSignal.timeout(5000) });
      const data = response.ok ? await response.json() : null;
      return data?.status === "ok" && typeof data.commit === "string" ? data.commit : "";
    } catch {
      return "";
    }
  }

  async function poll() {
    // Polled whether or not /healthz/ succeeds, so a failure always shows.
    const run = await readStatus();
    if (!run) {
      state.textContent = "Waiting for the controller to restart…";
    } else if (run.state === "requested" || run.state === "running") {
      state.textContent = run.state === "requested" ? "Waiting for the host" : "Running";
      if (run.elapsed_seconds !== null) started = Date.now() - run.elapsed_seconds * 1000;
      const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
      if (log.textContent !== run.log) log.textContent = run.log;
      if (follow) log.scrollTop = log.scrollHeight;
      document.getElementById("truncated").hidden = !run.log_truncated;
    } else if (run.state === "ok" && run.to_sha && !sameCommit(await healthyCommit(), run.to_sha)) {
      // An old container may still answer until the new one is healthy.
      state.textContent = "Waiting for the new controller to start…";
    } else {
      location.reload();
      return;
    }
    setTimeout(poll, 2000);
  }

  setTimeout(poll, 2000);
})();
