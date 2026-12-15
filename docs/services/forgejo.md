# Forgejo for Cove

Forgejo is Cove's self-hosted git forge — the single source of truth for the operator's code, PRs, issues, and CI webhooks. It runs as a core (non-profiled) Cove service, provisioned entirely by `cove up` from the bundled compose files.

## Quick Start

```shell
cove up            # provisions Forgejo along with the rest of the stack
```

The forge is accessible at `https://git.cove.local/` through Cove's nginx ingress. Registration is disabled (`FORGEJO__service__DISABLE_REGISTRATION: "true"`), sign-in is required to view anything (`REQUIRE_SIGNIN_VIEW`), and the admin identity is seeded from 1Password on first boot — there is no default `admin@example.com` account.

### Credential provisioning is cache-first

`compose/provision_forgejo.yml` reads the admin password through the Vault cache (`cove creds vault-get`) and calls `cove creds vault-put` only on a cache miss. `vault-put` always re-reads 1Password by contract (issue #93: a rotation must never be served a stale cache), so an unconditional put made every converge an interactive 1Password prompt, including `cove serve` running `cove up` on a reboot with 1Password locked. With a warm cache, `cove up` never touches 1Password for this credential; after an upstream rotation, re-sync explicitly with `cove creds vault-put <op-ref>`. A cache miss still syncs, and a 1Password read failure fails the converge loudly.

## Webhook delivery (`webhook.ALLOWED_HOST_LIST`)

Forgejo ships with an SSRF guard on webhook delivery: `webhook.ALLOWED_HOST_LIST`, whose upstream default is `external`. Under `external`, Forgejo refuses to deliver webhooks to any loopback or private-network (RFC1918) target — including `host.docker.internal` and the Docker bridge gateway.

That default breaks legitimate local receivers. Live `git.cove` logs showed deliveries blocked exactly this way:

```
webhook can only call allowed HTTP servers (check your webhook.ALLOWED_HOST_LIST setting)
```

Issue [#44](https://git.cove.local/cristos/cove/issues/44) tracks the fix: Cove overrides the setting explicitly instead of relying on the upstream default (IaC bias — the setting is declared in code, never hand-edited into a running container).

### Cove's default: `loopback`

`compose/docker-compose.yml` sets:

```yaml
FORGEJO__webhook__ALLOWED_HOST_LIST: ${FORGEJO_WEBHOOK_ALLOWED_HOST_LIST:-loopback}
```

`loopback` allows delivery to `127.0.0.0/8` and `::1` **as seen from the forgejo container** — the narrowest useful allowlist. It is a deliberate relaxation of the SSRF guard, acceptable because:

- **Single-tenant platform** — no untrusted users can register webhooks (registration is disabled, sign-in required).
- **HMAC-signed webhooks** — every webhook payload is signed with a per-hook secret; a receiver can verify authenticity.
- **Wildcard avoided** — `*` (allow-all) is explicitly not used; the tests in `cli/tests/test_forgejo.py` assert the default is never `*` and never empty.

### Adding a receiver host

When a webhook receiver lives outside the forgejo container's loopback (e.g. a service on the Docker bridge or a tailnet IP), widen the allowlist via the `.env` / group_vars variable:

```shell
FORGEJO_WEBHOOK_ALLOWED_HOST_LIST=loopback,<host-or-cidr>
```

Examples: `loopback,172.18.0.11`, `loopback,host.docker.internal`, `loopback,100.64.0.0/10`. The value follows Forgejo's `ALLOWED_HOST_LIST` syntax (comma-separated hosts/CIDRs; see the upstream Forgejo config cheat sheet).

Set it in `compose/group_vars/all.yml` (`forgejo_webhook_allowed_host_list`) so it renders into the compose `.env` on bringup.

### First-boot-only .env caveat

The compose `.env` is rendered **on first boot only** (`compose/bringup.yml`, "Render compose .env (first boot only)"). Changing `forgejo_webhook_allowed_host_list` in group_vars on an existing machine does **not** rewrite the existing `.env`.

On an existing deployment, changing `forgejo_webhook_allowed_host_list` in `compose/group_vars/all.yml` does not rewrite the persistent `.env`. Resource re-extraction preserves `.env` to protect operator overrides, so a promote will not carry this setting into an existing environment file. Do not delete `.env` to force a re-render; use the approved configuration recovery path for an existing installation. The compose-level `:-loopback` default still applies whenever the variable is absent from `.env`.

Image pins are the exception: `FORGEJO_IMAGE` (and every other image key) is re-synced from the wheel into `.env` on every converge, so a pin bump in `group_vars` does reach an existing host. Non-image settings such as the webhook allowlist remain first-boot-only. The full authoritative-versus-overridable list is in the [stack update runbook](../guides/stack-update-guide.md#how-an-image-pin-reaches-an-existing-host).

### Promote path (wheel is the source of truth)

`compose/` in this repo is **dev-time source**. The setting reaches running stacks only via the post-merge promote: sync compose resources into the wheel, build, and reinstall `cove`. After a reinstall, recreate the forgejo container so it picks up the new env:

```shell
cd ~/.config/cove/compose && docker compose up -d forgejo
```

Never hand-edit the deployed compose directory (`~/.config/cove/compose/`) — it is a runtime copy regenerated from the wheel.

Resource extraction replaces bundled Compose files and pins, but leaves the operator's `.env` and generated `nginx/default.conf` in place. The files keep their existing inodes, which protects nginx's bind mount until `cove up` re-renders nginx from the bundled template during bring-up. `.env` stays private; unsafe symlink or special-file paths stop extraction before pruning.

## SSH host identity

Forgejo writes its SSH host keys to `/data/ssh`, and the image's `sshd_config` pins `HostKey /data/ssh/ssh_host_*_key` there. The compose service binds that directory from the host:

```text
${FORGEJO_DATA_ROOT}/forgejo/ssh-host-keys -> /data/ssh
```

This is the same pattern as `/data/git` and `/data/gitea`, and it is what makes the forge's identity survive a container recreate. Before 2026-11-19 the bind was missing: `/data/ssh` sat on the container's anonymous `/data` volume, so every recreate generated a new host key and every client that had pinned the old fingerprint failed with `REMOTE HOST IDENTIFICATION HAS CHANGED` (that day's recreate at 00:17 changed the ED25519 fingerprint and blocked every git operation until `known_hosts` was updated). Client-side verification is unchanged; only the key's lifetime changed.

`forgejo/ssh/` is a different directory: it is bind-mounted at `/etc/ssh` and carries sshd's configuration, not the host keys. Do not confuse the two.

When migrating a host that predates this bind, copy the live keys onto the host **before** recreating the container, or the new bind starts empty and Forgejo generates a fresh identity:

```shell
mkdir -p ~/Documents/cove-data/forgejo/ssh-host-keys
chmod 700 ~/Documents/cove-data/forgejo/ssh-host-keys
docker cp cove-forgejo:/data/ssh/. ~/Documents/cove-data/forgejo/ssh-host-keys/
chmod 600 ~/Documents/cove-data/forgejo/ssh-host-keys/ssh_host_*_key
chmod 644 ~/Documents/cove-data/forgejo/ssh-host-keys/ssh_host_*_key.pub
```

Then confirm the fingerprint before and after the recreate; it must not change. The host directory is now the durable copy and belongs in the host backup alongside `gitea/` and `git/`.

## Backups

The Forgejo SQLite database lives on the OrbStack host-share mount on purpose: host-level backup (Time Machine, restic) can only capture what it can see on the host filesystem. Copying a live SQLite file, though, can capture a torn database that only fails at restore.

`cove backup` closes that gap without coordinating with the backup tool. It writes a consistent snapshot **into the data dir**, so the next host backup picks it up with everything else:

```shell
cove backup now                 # one snapshot, verified, then pruned
cove backup now --keep 14       # keep two weeks
cove backup list                # what is in the data dir
cove backup install             # daily launchd agent, default 03:15
cove backup install --hour 4 --minute 30
cove backup uninstall           # removes the agent, keeps the snapshots
```

- The snapshot is taken by `sqlite3 .backup` inside the container, against the live database, so SQLite itself handles the read under a writer.
- It is written as `gitea-<UTC timestamp>.db.part`, checked with `PRAGMA integrity_check`, and only then renamed to `gitea-<timestamp>.db`. A half-written file never appears in the backup set.
- Snapshots land in `~/Documents/cove-data/forgejo/gitea/snapshots/`, which is inside the data dir and therefore inside every host backup.
- Retention keeps the newest `--keep` files (default 7) and deletes older ones, oldest first.
- Repositories are ordinary files under the same data root and are already safe for a file-level backup; this command covers the database, which is the part a copy can tear.

The scheduled agent is a `StartCalendarInterval` job that runs `cove backup now` once a day. It is host state, installed on request, and removed by `cove backup uninstall`.

## Client address trust (`REVERSE_PROXY_TRUSTED_PROXIES`)

Forgejo only believes the `X-Forwarded-For` a proxy sends when the proxy's address is listed. The image's own default used to be a wildcard, and the live `app.ini` still carries `REVERSE_PROXY_TRUSTED_PROXIES = *` from the installer, which means any container on the bridge could claim any client address.

Cove overrides it in the compose environment (`FORGEJO__security__REVERSE_PROXY_TRUSTED_PROXIES`), because environment variables take precedence over `app.ini`:

- The project network declares a subnet (`172.28.0.0/24`) instead of taking a random one.
- `nginx` pins `172.28.0.10` on that network, so its address is the same on every start.
- Forgejo trusts exactly that address and nothing else.

Both values are overridable (`NGINX_IP`, `FORGEJO_TRUSTED_PROXY`) but must stay equal; a test asserts they do, that the address lives inside the declared subnet, and that the wildcard never returns. Changing the network is a stack-wide recreate: every container joins a new `cove_default` with the new subnet on the next converge.

### The address is reserved, not just declared

A declared subnet does not keep the address free. Docker's IPAM hands out the lowest free address on the network, so any container started while nginx is down takes `172.28.0.10`, and the next `cove up` fails with:

```
Container cove-nginx  Error response from daemon: failed to set up container networking: Address already in use
```

That is what happened on 2026-12-15: nginx had exited on a transient upstream error, `cove-forgejo-runner` was recreated onto the free address, and every converge for the next seven hours failed at the same task while all eleven other containers reported `Running`.

The declared `ip_range` (`172.28.0.128/25`) is what actually reserves it. Dynamic allocation is confined to the upper half of the subnet, so the addresses below `.128` are only reachable by a service that pins one; the bridge gateway moves to `.128`, the first address of the range. A pinned address inside the range would be handed out twice, so `test_forgejo_trusts_exactly_the_ingress_address` fails if one ever lands there. `bifrost-egress` carries the same reservation for the sink's `172.43.0.10`.

Consequence for recovery: `docker start cove-nginx` still fails while another container holds the address. Recreate the squatter (`docker compose up -d --force-recreate <service>`) to move it into the dynamic pool, then start nginx. Compose recreates the network itself when the `ipam` config changes, which is a stack-wide restart.
