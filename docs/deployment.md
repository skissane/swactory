# Deployment

The controller is a web server that keeps the queue of jobs, and one machine runs it, in Docker.
Any number of workers run the jobs, on that machine or on others, and call the controller over HTTP.
Workers run on their machines directly, not in Docker.
The controller needs Linux with systemd, and a worker Linux with systemd or macOS.
Neither runs from a checkout of the repository, so that an edit to a checkout never changes what runs.

## The controller

You need [Docker](https://docs.docker.com/engine/install/) with its Compose plugin, and Python 3.12 or later.
Clone the repository as yourself, not as root, and run the installer from it once:

```sh
git clone https://github.com/skissane/swactory /tmp/swactory
sudo /tmp/swactory/install/install.py
rm -rf /tmp/swactory
```

It pulls the image that CI built from the commit that's checked out, so CI must have finished with that commit.
To build the image on this machine instead, add `--build`, which needs the buildx plugin.
The installer copies the image's own installer and Compose file out to a release in `/opt/swactory/releases`, and runs that copy.
That starts the `swactory` systemd service, and prints the password of the `admin` user, once.
Change that password after you log in.
After that, nothing uses the checkout, so you can delete it.

| Path | Holds |
| --- | --- |
| `/etc/opt/swactory/swactory.env` | The settings, which later runs keep |
| `/opt/swactory/compose.yaml` | What Docker runs, which each run replaces |
| `/opt/swactory/releases/<commit>` | The installer and Compose file of each commit installed, which only root can change |
| `/opt/swactory/current` | A link to the release that's installed |
| `/var/opt/swactory/db` | The database, its backups and the secret key |
| `/usr/local/sbin/swactory-upgrade` | The command that upgrades it |

The commands below run the installer from `/opt/swactory/current/install/install.py`.

These options change a setting, and a later run keeps it until you give the option again:

- `--github-client-id=ID` lets staff [sign the controller in to GitHub](#github) on its GitHub page, so that it can check that repositories exist.
- `--github-token=TOKEN` gives it a token for that instead, as the [README](../README.md#how-it-works) describes.
- `--public-hosts=HOSTS` names the hosts that [an HTTPS proxy](#https) serves it at.
- `--cf-access-team=DOMAIN` and `--cf-access-aud=AUD` log people in [through Cloudflare Access](#cloudflare-tunnel-and-access), and `--admin-email=EMAIL` gives the `admin` user the address that it logs in with.
  `--cf-worker-aud=AUD` lets workers call with their service tokens alone.
  `--cf-api-aud=AUD` and `--cf-api-client-ids=IDS` let service tokens [read the REST API](#the-rest-api-through-access).

To change the port, edit `SWACTORY_WEB_PORT` in the settings and run `sudo systemctl restart swactory`.

To check that it's all working, run `sudo /opt/swactory/current/install/install.py --check`.
`--dry-run` shows the settings that an install would write, without changing anything.

Management commands run in the container.
For example, this changes the password of `admin`:

```sh
sudo docker exec -it swactory-web-1 python manage.py changepassword admin
```

## Reaching it from other machines

The controller listens only on its own machine.
Never open it to a network over plain HTTP, which would show passwords and workers' tokens to that network.

### An SSH tunnel

This suits one person's browser, and needs no setup on the controller:

```sh
ssh -N -L 8387:127.0.0.1:8387 controller.example.com
```

While it runs, open <http://127.0.0.1:8387/>.
A worker can use a tunnel too, but only works while the tunnel is up.

### HTTPS

This suits workers on other machines.
Run a proxy on the controller's machine that has a certificate, passes on the `Host` header and sets `X-Forwarded-Proto` to `https`.
[Caddy](https://caddyserver.com/) does all three, with this as its `Caddyfile`:

```text
swactory.example.com {
    reverse_proxy 127.0.0.1:8387
}
```

Then tell the controller its name:

```sh
sudo /opt/swactory/current/install/install.py --public-hosts=swactory.example.com
```

Anyone who can log in can run agents on your repositories, so keep the site on a private network or behind another login where you can.
Workers must still get through any login that you put in front of `/api/worker/`.

### Cloudflare Tunnel and Access

A [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) needs no open port and no certificate on the controller's machine.
Give the tunnel a public hostname, such as `swactory.example.com`, whose service is `http://localhost:8387`, and tell the controller its name with `--public-hosts`, as above.

Put a Cloudflare Access application in front of that hostname, with a policy that allows only you.
Then swactory can log you in when Access has, so that you don't log in twice.
Give the installer your team domain, the application's AUD tag, which its Overview shows, and your email address:

```sh
sudo /opt/swactory/current/install/install.py --public-hosts=swactory.example.com \
    --cf-access-team=https://example.cloudflareaccess.com --cf-access-aud=AUD --admin-email=you@example.com
```

It logs in the active user whose email address is the one that you logged in to Access with, and never creates one.
`--admin-email` gives the `admin` user that address, which it otherwise lacks, and sets it again on each upgrade.
For any other user, set it on the admin's Users page.

Logging out of swactory logs you out of Access too, as Access would otherwise log you straight back in.
If you still see the login page, the controller's log has a line that starts with `cf-access:` and says why.

Workers can't log in to Access with a browser, so give each its own [service token](https://developers.cloudflare.com/cloudflare-one/identity/service-tokens/) instead.
The service token can then be all that a worker needs, as the controller knows the worker by the token's client ID:

1. Give `/api/worker/` an Access application of its own, such as for `swactory.example.com/api/worker`, with only a Service Auth policy, which includes each worker's service token.
   Access applies the most specific path's application, so the service tokens reach only the workers' API.
   People can't reach that API at all, and no page needs it.
   If [netrecon](https://github.com/skissane/netrecon) publishes swactory, it can set up such a path, with one token name per worker under **Service tokens** ([skissane/netrecon#296](https://github.com/skissane/netrecon/issues/296)).
   `netrecon-cf apply` writes each token's client ID and secret to `local/cloudflare/service-tokens/NAME.env` in netrecon's checkout.
2. Tell the controller that application's AUD tag, by running `install.py` again:

   ```sh
   sudo /opt/swactory/current/install/install.py --cf-worker-aud=WORKER_AUD
   ```

3. Give the worker its service token's client ID, on its page in the admin, or with:

   ```sh
   sudo docker exec swactory-web-1 python manage.py worker_token my-worker --cf-client-id=0123456789abcdef.access
   ```

4. Add the service token to the worker's `~/.config/swactory/worker.env`, and [restart it](#a-worker):

   ```sh
   SWACTORY_CF_ACCESS_CLIENT_ID=0123456789abcdef.access
   SWACTORY_CF_ACCESS_CLIENT_SECRET=the-client-secret
   ```

   `swactory worker-install` writes these itself if you leave the worker's token empty.

The worker sends the service token with each call, and Access lets it through with a signed JWT that names the token's client ID.
The controller checks that JWT against the team's keys and the workers' AUD, and treats the call as the worker with that client ID.
A worker that also has its own token sends that instead, and the controller checks only it.
So a wrong token is refused whatever service token comes with it.
Revoking a worker's service token in Cloudflare cuts that worker off, as does clearing its client ID.

Without `--cf-worker-aud`, the controller ignores service tokens, and each worker needs its own token, as well as a service token that a Service Auth policy on the hostname's own application lets in.
That service token gets past Access to the whole hostname, where the pages still need a login, and `/api/worker/` a worker's token.
Either way, a service token's client secret, like the worker's token, is kept from repoutils and its agents.
A Bypass policy for `/api/worker/` would open that path to the internet, with only workers' tokens to protect it.
Access sends no token for a bypassed request either, so a tunnel that checks them refuses it.
A worker that doesn't go through Cloudflare, such as one on the controller's own machine that uses `http://127.0.0.1:8387`, needs its own token instead.

### The REST API through Access

A script or service that runs elsewhere can read the REST API under `/api/v1/` through Access with a service token of its own, as netrecon's API clients do ([skissane/netrecon#303](https://github.com/skissane/netrecon/issues/303)):

1. Give `/api/v1/` an Access application of its own, such as for `swactory.example.com/api/v1`, with a Service Auth policy that includes the client's service token.
   Like the workers' application, it keeps that token to its own path, and its own AUD keeps the tokens of other applications out of the API.
   If netrecon publishes swactory, give that path its own token name under **Service tokens**, as for the workers.
   To read the API's docs at `/api/v1/docs` through Access too, add a policy that allows you.
2. Tell the controller the application's AUD tag and the client IDs of the service tokens that may read the API, comma-separated:

   ```sh
   sudo /opt/swactory/current/install/install.py --cf-api-aud=API_AUD --cf-api-client-ids=0123456789abcdef.access
   ```

3. Have the client send the service token with each request:

   ```sh
   curl -H "CF-Access-Client-Id: $CLIENT_ID" -H "CF-Access-Client-Secret: $CLIENT_SECRET" \
       https://swactory.example.com/api/v1/jobs?status=running
   ```

Access lets the request through with a signed JWT that names the token's client ID.
The controller checks that JWT against the team's keys and the API's AUD, and lets it read only when the client ID is one of those it was given.
A service token may only read, whatever it calls.
A worker's service token can't read the API, as its JWT is for the workers' application, and an API client's service token can't call the workers' API.
A request with an `Authorization` header, such as a worker's token, gets in only with a login.
To cut a client off, revoke its service token in Cloudflare, or leave its client ID out when you run `install.py` again.
If the API refuses a service token, the controller's log has a line that starts with `cf-access:` and says why.

## GitHub

The controller checks that a repository exists before adding it to a portfolio, which needs a GitHub token.
Rather than make one by hand, staff can sign it in on its GitHub page, with GitHub's [device flow](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps#device-flow).
That needs an OAuth App, which you register once:

1. On GitHub, go to **Settings**, **Developer settings**, **OAuth Apps**, and **New OAuth App**.
2. Give it a name, such as swactory, and a homepage URL, such as this repository's.
   GitHub insists on a redirect URI, which the device flow never uses, so give it the homepage URL too.
3. Tick **Enable Device Flow**, and untick **Expire user access tokens**, as the controller can't renew a token without a client secret.
4. Register it, and copy its client ID.
   It needs no client secret.
5. Run `sudo /opt/swactory/current/install/install.py --github-client-id=ID`.

Then, on the controller's GitHub page, choose **Sign in to GitHub**, open GitHub, and enter the code that the page shows.
GitHub asks you to allow the `repo` scope, which lets the controller read and write your repositories, as no smaller scope lets it see private ones.
It only reads.
To see repositories in an organization that restricts OAuth Apps, an owner must approve the app in the organization's **Third-party access** settings.
The controller keeps the token in its database.
**Sign out** forgets it, and removing the app from your **Authorized OAuth Apps** on GitHub revokes it.
A token from `--github-token` comes first, so there's nothing to sign in to while there is one.

The client ID isn't a secret, as a device flow needs none, but anyone who has it can ask GitHub's users to sign in to your app.
So `install.py --dry-run` doesn't show it.

## A worker

A worker runs as your own user, so that it has your `gh` login and your agents.
On Linux it's a systemd user service, and on macOS a launchd agent.
On its machine, install [uv](https://docs.astral.sh/uv/), `git` and [`gh`](https://cli.github.com/), and log in to GitHub:

```sh
gh auth login
```

Unless staff choose another version for a job, the worker runs its bundled repoutils, which swactory's `uv.lock` pins.
So a repoutils that you install yourself, such as with `uv tool`, doesn't change what the worker runs.

Choose where its agents run on the controller's Workers page (or in the admin):

- **Isolated** (the default) runs them in microVMs, which can't read your files or your GitHub token.
  On Linux it needs access to `/dev/kvm`, which many distributions give to the `kvm` group.
  On macOS it needs Apple silicon; an Intel Mac refuses isolated mode and reports why on the Workers page.
- **On host** runs them on the machine itself, with your credentials.
  Use it only for code and issues that you trust.

On the controller, make a token for the worker, which it prints once:

```sh
sudo docker exec swactory-web-1 python manage.py worker_token my-worker
```

Behind Cloudflare Access, you can [give it a service token](#cloudflare-tunnel-and-access) instead.

Back on the worker's machine, install the service, which asks for the controller's URL and the token, or, if you leave the token empty, the service token's client ID and secret:

```sh
uvx --from git+https://github.com/skissane/swactory@main swactory worker-install
```

That runs `main`'s `swactory worker-install` once, from uv's cache, which needs `git`.
uv looks up `main`'s head each time, so the cache never runs an old one.
It downloads `main`'s head from GitHub into a release in `~/.local/share/swactory-worker/releases`, installs the exact versions of `uv.lock` there, repoutils' too, with a Python of the release's own, and makes it read-only.
Then it runs the release's own `worker-install`, which points `~/.local/share/swactory-worker/current` at it and starts the worker from there.
It isn't one of your `uv tool` commands, so `uv tool upgrade --all` or `uv tool uninstall` leaves it alone.

On Linux, also run this, which keeps the worker running while you're logged out:

```sh
sudo loginctl enable-linger "$USER"
```

Without it, systemd stops the worker whenever your last login session ends, and starts it again when you next log in.
`worker-install` warns you if linger is off, and so does the Workers page, for as long as the worker reports that it is.

On macOS, a launchd agent runs only while you're logged in.

The Workers page shows the worker as connected within a few seconds.

Before you give it jobs, sign in to each agent that you'll use.
A worker has no terminal, so an agent that isn't signed in fails its jobs.

- **In isolated mode**, run a harmless job once from a terminal with the worker's own repoutils, and follow the instructions it prints.
  Codex and Claude Code each have a login of their own for this, apart from the machine's.
  For Antigravity, run `repoutils agy-sandbox` the same way instead.

  ```sh
  ~/.local/share/swactory-worker/current/.venv/bin/repoutils plan-issue https://github.com/owner/repo/issues/7 --harness claude --isolate --dry-run
  ```

- **In on-host mode**, sign in as usual, such as with `claude auth login`.
  Claude Code's sandbox also needs `bubblewrap` and `socat` on Linux.

Staff can change a worker's isolation and max jobs on the Workers page without restarting the worker.
Lowering max jobs lets running jobs finish, and changing isolation applies to jobs claimed afterwards.
The worker caches its last accepted settings in its own database so it keeps working if it restarts while the controller is down.
In isolated mode, jobs that use Claude Code or Codex still take turns.

Machine-specific settings such as the controller URL, tokens, `--directory`, `--repoutils` and `--repoutils-cache-dir` stay in `~/.config/swactory/worker.env`.
After changing `worker.env`, restart the worker:

```sh
systemctl --user restart swactory-worker                                   # Linux
launchctl kickstart -k "gui/$(id -u)/io.github.skissane.swactory-worker"   # macOS
```

Every worker needs `uv` on `PATH` and can run versions that staff select from PyPI or `sjktools/repoutils`.
For Latest main, the worker resolves the head of `main` when the job starts.
Before restarting upgraded workers, remove `--allow-repoutils-versions` from `SWACTORY_WORKER_OPTIONS` if present.

The worker caches environments for other versions in `repoutils` in its `--directory`, which is `~/.local/state/swactory-worker/repoutils` by default, and removes the oldest unused ones as it builds new ones.
A worker given `--repoutils-cache-dir` caches them there instead, which no other worker may use.

Stopping or restarting a worker stops its jobs, and the controller shows them as failed.

## Backups

`/var/opt/swactory/db` holds everything but the settings.
Before an upgrade changes the database's structure, it copies the database to `backups/pre-migrate-<time>-<commit>.sqlite3` there, and keeps the five newest copies.

To keep a copy on another machine, stop the controller while you copy that directory and the settings:

```sh
sudo systemctl stop swactory
sudo tar -czf swactory-backup.tar.gz /etc/opt/swactory /var/opt/swactory/db
sudo systemctl start swactory
```

The copy is secret, as it has the secret key and any GitHub token in it, including one that staff signed in with.
A worker needs no backup, as its own database holds only what it hasn't sent yet.

## Upgrades

Staff can upgrade the controller from **Upgrade** in the navigation bar.
Opening a staff page checks GitHub and the container registry if the last check is over an hour old.
Use **Check now** to refresh sooner, for example after CI publishes the image.
The page offers `main`'s head only when it's ahead of the running commit and its image is published.
Compare the linked commits and choose **Upgrade controller** to ask the host to install that commit, as `swactory-upgrade --target` would.

The web container mounts `/var/opt/swactory/upgrade` read-only at `/upgrade`, with only `request` mounted writable.
Writing that file triggers `swactory-upgrade.path`.
If the host hasn't picked up the request after 30 seconds, check `systemctl status swactory-upgrade.path`.
Leave the page open to follow the log and elapsed time.
During a restart the page keeps polling the upgrade's status, and once the host reports success, it waits for `/healthz/` to report the new commit.
It records completed runs in the upgrade history and uses recent successful durations to warn about slow upgrades.
For a failure or a long restart, check `journalctl -u swactory-upgrade.service`.
Workers keep running jobs during the restart and send their results when the controller returns.

You can also upgrade the controller from the command line:

```sh
sudo swactory-upgrade
```

This asks GitHub for `main`'s head, checks that CI has published its image, and installs that commit's release from the image.
`--target=<commit>` installs another commit instead.
It passes any other options, such as `--public-hosts`, to `install.py`, but not `--image` or `--build`.
If nothing has changed, it leaves the controller running.

You can also start an upgrade by touching `/var/opt/swactory/upgrade/request`.
Its result is in `status.json` in that directory, and its output in `upgrade.log`.

Staff can upgrade out-of-date workers to the controller's running commit from the **Workers** page, using **Upgrade** on one worker or **Upgrade all** for all of them.
When an upgrade is requested, the worker stops claiming new jobs, waits for any running jobs to finish, and runs `swactory worker-install --target <commit>` detached from its service so the restart doesn't interrupt it.
On Linux it runs in a transient `systemd-run --user --collect` unit, and on macOS in a session of its own, which launchd doesn't stop with the agent.
The Workers page shows the worker as upgrading until it reports the new commit.
If the upgrade fails, the previous release stays current, the worker reports the error from `upgrade.log` in its `--directory` on the Workers page, and it returns to claiming jobs.
An upgrade that takes longer than ten minutes isn't a failure while it's still running, so the worker keeps waiting for it rather than taking jobs that its restart would interrupt.
A worker says in each report whether it upgrades itself, which only one installed from a release that has this feature does.
The Workers page marks any other out-of-date worker **Upgrade by hand**, offers no **Upgrade** for it, and refuses one with an error, as it would never act on it.
**Upgrade all** passes over them.
Run `worker-install` on each such worker once, and from then on it upgrades from the page.
**Cancel** withdraws a pending upgrade, such as for a worker that's offline, but doesn't stop one that the worker has already started.

You can also upgrade a worker from the command line, once it has no jobs, as this restarts it:

```sh
~/.local/share/swactory-worker/current/.venv/bin/swactory worker-install
uv tool upgrade repoutils
```

It installs a release of `main`'s head as the first install did, and keeps the two releases before the current one.
On upgrade, `worker-install` removes any old `--isolate`, `--on-host` or `--jobs` flags from `worker.env` and hands their values to the controller on the worker's first report.
`--target=<commit>` installs another commit instead.

### From a checkout

A controller or worker installed before releases runs from its checkout, and upgrades the same way, once more:

- `sudo swactory-upgrade` pulls the checkout, whose installer then installs a release, and points the service and `swactory-upgrade` at it.
- `git -C ~/swactory pull && ~/swactory/install/install_worker.py` installs a release of the checkout's commit, which must be on GitHub, and points the service at it.

After that, nothing uses the checkout, so you can delete it.

### Rolling back

If the upgrade changed the database, first stop the controller and restore the copy.
This loses whatever happened since the upgrade:

```sh
sudo systemctl stop swactory
sudo sh -c 'cd /var/opt/swactory/db && rm -f swactory.sqlite3-wal swactory.sqlite3-shm && cp backups/pre-migrate-<time>-<commit>.sqlite3 swactory.sqlite3'
```

Then run the earlier image, which `sudo docker image ls ghcr.io/skissane/swactory` lists, with its own installer:

```sh
sudo swactory-upgrade --target=<commit>
```

The installer keeps the three newest images, with their releases, and pulls an older one if you name it.
An image from before releases has no installer, so it can't go back that far.
The commit in a backup's name is the one that was being upgraded to.

To roll a worker back, run `~/.local/share/swactory-worker/current/.venv/bin/swactory worker-install --target=<commit>`, which uses the release it kept, if it has.
A worker from before its settings moved to the controller won't start without `--isolate` or `--on-host` in `SWACTORY_WORKER_OPTIONS`, so add the one you want back to `worker.env`, with any `--jobs`, before you roll back that far.

## Uninstalling

`sudo /opt/swactory/current/install/install.py --uninstall` removes the controller, with its releases, but keeps its settings and database.
`--purge` deletes those too.
`~/.local/share/swactory-worker/current/.venv/bin/swactory worker-install --uninstall` does the same for a worker, and its `--purge` deletes the worker's settings.

## When something goes wrong

- `journalctl CONTAINER_NAME=swactory-web-1` has the controller's log.
  `journalctl --user -u swactory-worker` has a worker's on Linux, and `~/Library/Logs/swactory-worker.log` on macOS.
- `journalctl CONTAINER_NAME=swactory-migrate-1` has the log of the last upgrade of the database.
- **Bad Request (400)** means that `--public-hosts` lacks the name in the browser's address bar.
- **CSRF verification failed** usually means that the proxy doesn't set `X-Forwarded-Proto`.
- **Cloudflare Access didn't let this worker through**, in a worker's log, means that its service token is missing or wrong, or that no Service Auth policy lets it in.
- **The controller doesn't accept this worker's service token** means that no worker has its client ID, or that `--cf-worker-aud` isn't that of the application for `/api/worker/`.
  The controller's log has a line that starts with `cf-access:` and says which.
- **A job that stays queued** needs a connected worker, and its repository in a portfolio.
- **A lost job** means that its worker stopped reporting.
  Check GitHub before you submit it again, as `implement-issue` may already have opened its pull request.
