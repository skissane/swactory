# Deployment

The controller is a web server that keeps the queue of jobs, and one machine runs it, in Docker.
Any number of workers run the jobs, on that machine or on others, and call the controller over HTTP.
Workers run on their machines directly, not in Docker.
These steps are for Linux with systemd.

## The controller

You need [Docker](https://docs.docker.com/engine/install/) with its Compose plugin, and Python 3.12 or later.
Clone the repository as yourself, not as root, and run the installer from it:

```sh
git clone https://github.com/skissane/swactory
cd swactory
sudo ./install/install.py
```

It pulls the image that CI built from the commit that's checked out, so CI must have finished with that commit.
To build the image on this machine instead, add `--build`, which needs the buildx plugin.
It then starts the `swactory` systemd service, and prints the password of the `admin` user, once.
Change that password after you log in.

| Path | Holds |
| --- | --- |
| `/etc/opt/swactory/swactory.env` | The settings, which later runs keep |
| `/opt/swactory/compose.yaml` | What Docker runs, which each run replaces |
| `/var/opt/swactory/db` | The database, its backups and the secret key |
| `/usr/local/sbin/swactory-upgrade` | The command that upgrades it |

These options change a setting, and a later run keeps it until you give the option again:

- `--github-client-id=ID` lets staff [sign the controller in to GitHub](#github) on its GitHub page, so that it can check that repositories exist.
- `--github-token=TOKEN` gives it a token for that instead, as the [README](../README.md#how-it-works) describes.
- `--public-hosts=HOSTS` names the hosts that [an HTTPS proxy](#https) serves it at.
- `--cf-access-team=DOMAIN` and `--cf-access-aud=AUD` log people in [through Cloudflare Access](#cloudflare-tunnel-and-access), and `--admin-email=EMAIL` gives the `admin` user the address that it logs in with.
  `--cf-worker-aud=AUD` lets workers call with their service tokens alone.

To change the port, edit `SWACTORY_WEB_PORT` in the settings and run `sudo systemctl restart swactory`.

To check that it's all working, run `sudo ./install/install.py --check`.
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
sudo ./install/install.py --public-hosts=swactory.example.com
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
sudo ./install/install.py --public-hosts=swactory.example.com \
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
   Access applies the most specific path's application, so the service tokens reach only the workers' API, and people can't reach it at all, which no page needs.
   If [netrecon](https://github.com/skissane/netrecon) publishes swactory, it can set up such a path, with one token name per worker under **Service tokens** ([skissane/netrecon#296](https://github.com/skissane/netrecon/issues/296)).
   `netrecon-cf apply` writes each token's client ID and secret to `local/cloudflare/service-tokens/NAME.env` in netrecon's checkout.
2. Tell the controller that application's AUD tag, by running `install.py` again:

   ```sh
   sudo ./install/install.py --cf-worker-aud=WORKER_AUD
   ```

3. Give the worker its service token's client ID, on its page in the admin, or with:

   ```sh
   sudo docker exec swactory-web-1 python manage.py worker_token my-worker --cf-client-id=0123456789abcdef.access
   ```

4. Add the service token to the worker's `~/.config/swactory/worker.env`, and run `systemctl --user restart swactory-worker`:

   ```sh
   SWACTORY_CF_ACCESS_CLIENT_ID=0123456789abcdef.access
   SWACTORY_CF_ACCESS_CLIENT_SECRET=the-client-secret
   ```

   `install_worker.py` writes these itself if you leave the worker's token empty.

The worker sends the service token with each call, and Access lets it through with a signed JWT that names the token's client ID.
The controller checks that JWT against the team's keys and the workers' AUD, and treats the call as the worker with that client ID.
A worker that also has its own token sends that instead, and the controller checks only it, so a wrong token is refused whatever service token comes with it.
Revoking a worker's service token in Cloudflare cuts that worker off, as does clearing its client ID.

Without `--cf-worker-aud`, the controller ignores service tokens, and each worker needs its own token, as well as a service token that a Service Auth policy on the hostname's own application lets in.
That service token gets past Access to the whole hostname, where the pages still need a login, and `/api/worker/` a worker's token.
Either way, a service token's client secret, like the worker's token, is kept from repoutils and its agents.
A Bypass policy for `/api/worker/` would open that path to the internet, with only workers' tokens to protect it.
Access sends no token for a bypassed request either, so a tunnel that checks them refuses it.
A worker that doesn't go through Cloudflare, such as one on the controller's own machine that uses `http://127.0.0.1:8387`, needs its own token instead.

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
5. Run `sudo ./install/install.py --github-client-id=ID`.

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
On its machine, install uv, [`gh`](https://cli.github.com/) and repoutils, and log in to GitHub:

```sh
uv tool install repoutils
gh auth login
```

Choose where its agents run:

- `--isolate` runs them in microVMs, which can't read your files or your GitHub token.
  It needs access to `/dev/kvm`, which many distributions give to the `kvm` group.
- `--on-host` runs them on the machine itself, with your credentials.
  Use it only for code and issues that you trust.

Then sign in to each agent that you'll use.
A worker has no terminal, so an agent that isn't signed in fails its jobs.

- **With `--isolate`**, run a harmless job once from a terminal, and follow the instructions it prints.
  Codex and Claude Code each have a login of their own for this, apart from the machine's.
  For Antigravity, run `repoutils agy-sandbox` instead.

  ```sh
  repoutils plan-issue https://github.com/owner/repo/issues/7 --harness claude --isolate --dry-run
  ```

- **With `--on-host`**, sign in as usual, such as with `claude auth login`.
  Claude Code's sandbox also needs `bubblewrap` and `socat` on Linux.

On the controller, make a token for the worker, which it prints once:

```sh
sudo docker exec swactory-web-1 python manage.py worker_token my-worker
```

Behind Cloudflare Access, you can [give it a service token](#cloudflare-tunnel-and-access) instead.

Back on the worker's machine, clone the repository and install the service, which asks for the controller's URL and the token, or, if you leave the token empty, the service token's client ID and secret:

```sh
git clone https://github.com/skissane/swactory ~/swactory
~/swactory/install/install_worker.py
sudo loginctl enable-linger "$USER"
```

The last command keeps the worker running while you're logged out.
The Workers page shows it as connected within a few seconds.

Its settings are in `~/.config/swactory/worker.env`, where `SWACTORY_WORKER_OPTIONS` starts as `--isolate`.
Change that to `--on-host`, or add `--jobs 2` to run two jobs at once, and then run `systemctl --user restart swactory-worker`.
With `--isolate`, jobs that use Claude Code or Codex still take turns.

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

Upgrade the controller first:

```sh
sudo swactory-upgrade
```

This pulls `main` as the checkout's owner, and then runs the new `install/install.py`.
It refuses if the checkout has changes or is on another branch.
It passes any other options, such as `--build`, to `install.py`.
If nothing has changed, it leaves the controller running.

You can also start an upgrade by touching `/var/opt/swactory/upgrade/request`.
Its result is in `status.json` in that directory, and its output in `upgrade.log`.

Upgrade each worker next, once it has no jobs, as this restarts it:

```sh
git -C ~/swactory pull
~/swactory/install/install_worker.py
uv tool upgrade repoutils
```

### Rolling back

If the upgrade changed the database, first stop the controller and restore the copy.
This loses whatever happened since the upgrade:

```sh
sudo systemctl stop swactory
sudo sh -c 'cd /var/opt/swactory/db && rm -f swactory.sqlite3-wal swactory.sqlite3-shm && cp backups/pre-migrate-<time>-<commit>.sqlite3 swactory.sqlite3'
```

Then run the earlier image, which `sudo docker image ls ghcr.io/skissane/swactory` lists:

```sh
sudo ./install/install.py --image=ghcr.io/skissane/swactory:sha-<commit>
```

The installer keeps the three newest images, and pulls an older one if you name it.
The commit in a backup's name is the one that was being upgraded to.

## Uninstalling

`sudo ./install/install.py --uninstall` removes the controller but keeps its settings and database.
`--purge` deletes those too.
`./install/install_worker.py --uninstall` does the same for a worker, and its `--purge` deletes the worker's settings.

## When something goes wrong

- `journalctl CONTAINER_NAME=swactory-web-1` has the controller's log, and `journalctl --user -u swactory-worker` has a worker's.
- `journalctl CONTAINER_NAME=swactory-migrate-1` has the log of the last upgrade of the database.
- **Bad Request (400)** means that `--public-hosts` lacks the name in the browser's address bar.
- **CSRF verification failed** usually means that the proxy doesn't set `X-Forwarded-Proto`.
- **Cloudflare Access didn't let this worker through**, in a worker's log, means that its service token is missing or wrong, or that no Service Auth policy lets it in.
- **The controller doesn't accept this worker's service token** means that no worker has its client ID, or that `--cf-worker-aud` isn't that of the application for `/api/worker/`.
  The controller's log has a line that starts with `cf-access:` and says which.
- **A job that stays queued** needs a connected worker, and its repository in a portfolio.
- **A lost job** means that its worker stopped reporting.
  Check GitHub before you submit it again, as `implement-issue` may already have opened its pull request.
