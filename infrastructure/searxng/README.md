# SearXNG for Sudarshan research

`skills/os_search/search.js` and `verify_installation.py` use a local SearXNG
instance at `SEARXNG_URL` (default `http://127.0.0.1:8080`). SearXNG is
optional; the standalone engine does not need it.

| Mode | Use it when | Rate limiter | Files |
|---|---|---|---|
| Native | One local user, no Docker | Off | `native/settings.yml` |
| Docker Compose | Docker Engine with Compose v2 is available | On; loopback and Docker bridge clients pass | `docker-compose.yml`, `searxng/settings.yml`, `searxng/limiter.toml` |

Both modes listen on the loopback interface only. Do not expose either one
publicly without a reverse proxy, authentication, monitoring, and an update
process.

`python install.py --agent-root PATH --with-searxng` checks these files and
prints the start commands with the installed paths. The installer never starts
SearXNG.

## Native mode (no Docker)

You need git and Python 3.10 or newer (SearXNG's minimum) on Linux or macOS.
On Windows, run these steps inside WSL.

Install SearXNG into its own virtual environment:

```sh
git clone https://github.com/searxng/searxng.git "$HOME/searxng-src"
python3 -m venv "$HOME/searxng-venv"
"$HOME/searxng-venv/bin/python" -m pip install -U pip setuptools wheel
"$HOME/searxng-venv/bin/python" -m pip install -r "$HOME/searxng-src/requirements.txt"
cd "$HOME/searxng-src"
"$HOME/searxng-venv/bin/python" -m pip install --use-pep517 --no-build-isolation -e .
```

SearXNG's `setup.py` imports SearXNG itself, so `requirements.txt` has to be
installed before the editable install.

Start it with the bundled settings:

```sh
export SEARXNG_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export SEARXNG_SETTINGS_PATH=/path/to/sudarshan/infrastructure/searxng/native/settings.yml
"$HOME/searxng-venv/bin/python" -m searx.webapp
```

`native/settings.yml`:

- binds `127.0.0.1:8080`;
- turns the limiter off, because the limiter needs Valkey and would cap JSON
  searches at 4 per hour for this single local user;
- enables the `json` output format that `search.js` requests;
- keeps SearXNG's default engines;
- holds the placeholder secret `ultrasecretkey`, so SearXNG refuses to start
  until `SEARXNG_SECRET` replaces it.

Check it from another terminal:

```sh
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS 'http://127.0.0.1:8080/search?q=sudarshan&format=json' | head -c 300
node skills/os_search/search.js "python asyncio tutorial"
```

If port 8080 is taken, start with `SEARXNG_PORT=8888` and point the clients at
it with `export SEARXNG_URL=http://127.0.0.1:8888`.

At startup SearXNG logs errors for a few default engines. Wikipedia, Wikidata,
and OpenStreetMap need a contact address; set
`SEARXNG_CONTACT_URL=mailto:you@example.com` to enable them. Search engines can
also refuse requests ("access denied", CAPTCHA). `search.js` reports those
engines as unresponsive and exits with code 3 when a search returns nothing
because of them.

## Docker Compose mode

```sh
cd infrastructure/searxng
export SEARXNG_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
docker compose up -d
curl -fsS http://127.0.0.1:8080/healthz
```

How the stack is laid out:

- `searxng` joins two networks: `egress`, a normal bridge network for outbound
  searches and the published port, and `backend`, an internal network it shares
  with Valkey.
- `valkey` joins only `backend`, so it has no route outside the host.
- The port is published as `127.0.0.1:8080:8080`.
- `./searxng/` is mounted read-only at `/etc/searxng`. `settings.yml` turns the
  limiter on, and `limiter.toml` in the same directory passes loopback and
  private bridge ranges. Those are the only addresses that can reach a port
  published on 127.0.0.1, so local agents are not held to the default of 4 JSON
  requests per hour.
- `SEARXNG_SECRET` is required; Compose refuses to start without it.
- Both images are pinned to version tags.

## Pointing Sudarshan at the instance

- `SEARXNG_URL` sets the base URL for `search.js` and `verify_installation.py`.
  Credentials in the URL (`http://user:pass@host:port`) are sent as HTTP Basic
  authentication and are never printed.
- `node skills/os_search/search.js --workspace W --record-search "query"` also
  counts the search in workspace `W` through `taskmanager.py --record-search`.
