// The host keeps working while this page cannot reach the controller.
(() => {
  "use strict";
  const { status, health, expected, commit } = document.getElementById("upgrade").dataset;
  const state = document.getElementById("state");
  const elapsed = document.getElementById("elapsed");
  const log = document.getElementById("upgrade-log");
  let started = Date.now() - Number(elapsed.textContent) * 1000;
  let restarting = false;
  log.scrollTop = log.scrollHeight;

  setInterval(() => {
    const seconds = Math.floor((Date.now() - started) / 1000);
    elapsed.textContent = seconds;
    document.getElementById("slow").hidden = seconds < Number(expected);
  }, 1000);

  async function read(url) {
    const response = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(5000) });
    if (response.redirected || response.status === 403) location.reload();
    if (!response.ok) throw new Error(response.status);
    return response.json();
  }

  async function poll() {
    try {
      const controller = restarting ? await read(health) : null;
      if (controller && controller.status !== "ok") throw new Error("Starting");
      const run = await read(status);
      // The service may still be checking the installation after healthz succeeds.
      if (run.state === "ok" && run.to_sha && run.to_sha !== (controller?.commit ?? run.running_sha)) {
        throw new Error("Waiting for the installed commit");
      }
      if (!["requested", "running"].includes(run.state)) {
        location.reload();
        return;
      }
      // An old container may answer briefly. Keep checking health, but still surface a failed run.
      restarting = controller?.commit === commit;
      state.textContent = run.state === "requested" ? "Waiting for the host" : "Running";
      if (run.elapsed_seconds !== null) started = Date.now() - run.elapsed_seconds * 1000;
      const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
      if (log.textContent !== run.log) log.textContent = run.log;
      if (follow) log.scrollTop = log.scrollHeight;
      document.getElementById("truncated").hidden = !run.log_truncated;
    } catch {
      restarting = true;
      state.textContent = "Waiting for the controller to restart…";
    }
    setTimeout(poll, 2000);
  }

  setTimeout(poll, 2000);
})();
