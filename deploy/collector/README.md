# Central collector (Docker)

One container that receives rows from every machine running Bifrost and shows
a read-only usage summary. Two databases live in the `/data` volume:

| file | holds | read by the summary page |
|---|---|---|
| `ops.db` | usage: patches, health, sessions, heimdall counts, an audit of who pushed what, which machine sent which project | yes |
| `vor.db` | training data: interactions, outcomes (code, prompts, responses) | only `COUNT(*)` per project |
| `tokens.json` | sha256 of each token and its role | no |

No HTTP route ever returns a row of either database. The only route that
deletes is `POST /forget` (below), and only for a project the calling machine
sent itself.

## Install (any host with Docker and Tailscale)

```sh
git clone <this repo> && cd MCP-Bifrost
deploy/collector/install.sh --configure-this-host   # this host also sends its data
# or, to print the two tokens instead of writing them here:
deploy/collector/install.sh [--bind IP] [--port 8797] [--machine NAME]
```

`install.sh` is the only install path. It needs only `docker`: it builds the
image (from a base image pinned by digest, see the Dockerfile), creates a named
volume (`bifrost-collector-data`, owned by the container user, so no `sudo`),
creates a machine token and a viewer token on first run, starts the container
hardened (non-root, read-only, no capabilities) on the Tailscale address, and
waits for `/healthz`. The container always listens on 8797; `--port` chooses
the host port. Re-running it upgrades in place and keeps the data and tokens.

The collector refuses to start until at least one token is registered, and
every request needs one; there is no token-less or shared-token mode.

Each other machine that should send data:

```sh
docker exec bifrost-collector mcp-bifrost-collector add-machine <name> --store /data   # on the collector host
printf '%s' '<that token>' | vor central http://<tailscale-ip>:8797     # on the client
```

then, in each project whose training data should go to the centre, run
`vor on` (consent names the destination; `vor` alone shows when it has
changed). No MCP restart is needed: the sync thread picks up the new
destination within one `sync_interval`.

Clients accept `http://` only for loopback, Tailscale addresses
(100.64.0.0/10) and `*.ts.net` hosts; any other URL must be `https://`. They
never follow a redirect.

Tokens (the container must be running for `exec`):

```sh
docker exec bifrost-collector mcp-bifrost-collector add-machine <name> --store /data   # may POST /ingest and /forget
docker exec bifrost-collector mcp-bifrost-collector add-viewer <name> --store /data    # may read the summary
docker exec bifrost-collector mcp-bifrost-collector list-machines --store /data        # also: list-viewers
docker exec bifrost-collector mcp-bifrost-collector revoke-machine <name> --store /data  # or revoke-viewer
```

A token is printed once and only its hash is stored. A viewer token cannot
ingest; a machine token cannot read the summary. `tokens.json` is re-read on
every request, so adding or revoking takes effect at once.

## On each client machine

`vor central` writes this for you. By hand:

```sh
mkdir -p ~/.config/bifrost
printf '%s' '<machine token>' > ~/.config/bifrost/central.token
printf '%s' '<viewer token>'  > ~/.config/bifrost/central-viewer.token   # only where the summary is read
chmod 600 ~/.config/bifrost/central.token ~/.config/bifrost/central-viewer.token
```

`~/.config/bifrost/config.toml`:

```toml
[vor]
store = "central"

[central]
url = "http://<tailscale-ip>:8797"
```

## The summary page

Open `http://<tailscale-ip>:8797/` in a browser; it prompts for a password. Use
any username and the **viewer token** as the password. `GET /summary` returns
the same data as JSON (`Authorization: Bearer <viewer token>` or Basic).
`/healthz` needs no credentials and returns no data.

The page shows **usage only**: calls, outcomes, tokens, machines, entities,
Heimdall counts, a 30-day bar row, and how many training rows each project has
(a count). It never shows code, prompts or responses; those are never read by
the summary. `model` is null for every entity because the model name is only
stored in `vor.db`.

## Backup, export, delete

```sh
docker exec bifrost-collector mcp-bifrost-collector backup /data/backup-$(date +%F) --store /data
docker exec -it bifrost-collector mcp-bifrost-collector delete-project <project> --store /data
```

`backup` copies both databases and `tokens.json` (hashes) with SQLite's backup
API, so it is consistent while the collector runs; it refuses to write into a
non-empty directory. Copy the backup off the host to keep it elsewhere.

`delete-project` removes every row of a project from both databases,
including the outcome events of its interactions. It first prints the counts
per table and asks `[y/N]` (needs `-it`); without a terminal it refuses unless
`--yes` is given.

A user can do the same for their own project with `vor forget` on the client
(`POST /forget {"project": ...}` with the machine token). The collector only
honours it for a project that machine has itself sent rows for (recorded in
`ops.db`'s `project_machines`), logs it, and answers with the counts. That
route cannot read anything and cannot touch another machine's project.

## Why no TLS

There is none in the process on purpose (stdlib only, no certificates to
manage). The container is published on the Tailscale address only, so traffic
travels inside WireGuard, which provides the confidentiality and integrity.
Do not publish the port on a public interface or put it behind a plain-HTTP
reverse proxy: bearer tokens and source code would cross the network in the
clear. The container is also hardened: non-root, read-only root filesystem,
all capabilities dropped, `no-new-privileges`.
