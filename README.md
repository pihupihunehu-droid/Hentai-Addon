# H-Hentai

A standalone [Hiotaku](https://hiotaku.app) addon for **Hentai Haven**, written in Python with
`aiohttp` and the [`hhaven`](https://github.com/Haniversity/hhaven) API wrapper.

This is **not** part of Hiotakuv2 and does not touch the MovieBox deployment. It is a separate
service with its own manifest, IDs, proxy and token.

## What it serves

| Resource | Route |
| --- | --- |
| Manifest | `/hentai.json` (aliases: `/hhentai.json`, `/manifest.json`, `/hentai/manifest.json`) |
| Catalog | `/hentai/catalog/series/{catalog}.json` |
| Search | `/hentai/catalog/series/{catalog}/search=<query>&skip=<n>.json` (or `?search=<query>&skip=<n>`) |
| Meta + episodes | `/hentai/meta/series/hh-<post>.json` |
| Streams | `/hentai/stream/series/hh-<post>-e<chapter>.json` |
| Subtitles | `/hentai/subtitles/series/hh-<post>-e<chapter>.json` |
| Install page | `/` or `/hentai` |
| Health | `/healthz` |

Catalogs: `latest`, `trending`, `uncensored`, `tentacle`, `incest`, `yuri`, `ecchi`, `all`.

IDs are stable and declared in the manifest:

- title: `hh-<post_ID>`
- episode: `hh-<post_ID>-e<chapter_ID>`

Every title is exposed as a Hiotaku `series`. Episode lists come from the upstream
`post_episodes` payload.

## Install

Start the service (see below), then open:

```text
https://<your-host>/
```

and tap **Install in Hiotaku**, or add this manifest URL manually:

```text
https://<your-host>/hentai.json
```

The page also shows the copyable `hiotaku://addon/install?url=...` deep link.

## Run locally

```bash
cd H-Hentai
./run.sh
```

`run.sh` creates `.venv`, installs `requirements.txt` (pinned to the `hhaven` commit used during
development) and starts the server on `0.0.0.0:8080`.

Or manually:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m hentai_addon
```

The first start obtains a Hentai Haven JWT (roughly 0.5–2 s over IPv4). The token is kept in `.hh_token`
and reused across restarts. The server opens its port only after this warm-up so the first
catalog request is already fast.

## Configuration

Copy `.env.example` to `.env` (or export the variables yourself):

| Variable | Default | Meaning |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | Bind address |
| `PORT` | `8080` | Bind port |
| `FORCE_IPV4` | `1` | Force IPv4 egress (see token note below) |
| `HHAVEN_TOKEN` | — | Reuse an existing JWT instead of fetching one |
| `HHAVEN_TOKEN_FILE` | `./.hh_token` | Token persistence path |
| `PUBLIC_ORIGIN` | request host | Scheme + host used in proxy/install links |
| `API_TIMEOUT` | `15` | Per-attempt upstream timeout; the hedged request is capped by `API_DEADLINE` |
| `API_DEADLINE` | `15` | Hard per-request budget (attempt + token refresh + retry). Generous on purpose: the upstream stalls often, and a slow successful response beats a fast `502` |
| `MEDIA_TIMEOUT` | `30` | Upstream playlist/media timeout (seconds) |
| `PROXY_TTL` | `43200` | Opaque proxy token lifetime (seconds) |
| `LOG_LEVEL` | `INFO` | Python log level |

### Why a token is required

The upstream API is protected by a Cloudflare "warden" JWT. `hhaven` normally opens a new
`aiohttp` session for every call, which costs a TLS handshake and occasionally returns 403.
`H-Hentai` subclasses the wrapper and replaces only the transport with one pooled
`aiohttp.ClientSession`, reusing the JWT and refreshing it once on `401/403/502`.

**No API response is cached.** Only the authentication token is reused, because obtaining it
takes 0.5–2 s over IPv4. Catalogs, meta, search, streams and subtitles are fetched live on every
request. With the pooled session, measured upstream calls are typically 0.4–2.5 s once a title
has been requested at least once, and the addon holds a generous 15 s budget (`API_DEADLINE`)
for the frequent upstream stalls — no response cache involved.

`hentai/{id}` is a per-title endpoint: the *first* request for a title that the upstream has
never served can take 2.7–7 s while upstream generates it, and even previously seen titles
occasionally stall for several seconds (measured past 3 s repeatedly, e.g. on Render). The
addon hedges the request and waits up to the 15 s deadline, so titles come back properly on
the first open instead of failing fast; only a genuine upstream outage beyond 15 s returns
`502` (or an empty catalog/stream/subtitle list).

To keep cold titles rare in practice, the addon also *warms* titles it has just listed: after a
catalog response (and at startup for the newest titles) it completes the upstream generation for
those titles in the background and discards the payload. Nothing is cached or served from the
warm-up — every user-facing request still fetches live upstream within the deadline above.

> The warden token is bound to the requesting IP. `H-Hentai` therefore obtains and uses the
> token over IPv4 by default (`FORCE_IPV4=1`); on this machine an AAAA lookup alone took ~5 s,
> while IPv4 calls stay around 0.3–0.9 s. If you run on an IPv6-only host, set
> `FORCE_IPV4=0` and let the token bind to the IPv6 address. If you run multiple replicas
> behind different egress IPs, give each replica its own token (or a sticky egress IP), or set
> `HHAVEN_TOKEN` explicitly per replica.

## Streams and subtitles

- `stream` returns a proxied HLS URL plus a direct HLS entry with the required
  `User-Agent`/`Referer` headers.
- The proxy rewrites master/variant playlists, passes `Range` requests through, and serves the
  upstream fMP4 segments (which are named `.jpg` and labelled `image/jpeg`) as `video/mp4`.
- `subtitles` parses the real `#EXT-X-MEDIA:TYPE=SUBTITLES` renditions from the episode's master
  playlist. When upstream has no subtitle tracks the response is `{"subtitles": []}`.
- If upstream has no stream or no episodes, the addon returns empty arrays — it never invents
  URLs.

## Deploy on Render

A `render.yaml` Blueprint is included. In the [Render dashboard](https://dashboard.render.com):

1. **New +** → **Blueprint** → connect this GitHub repo (`Hentai-Addon`).
2. Render reads `render.yaml`, creates the `h-hentai` web service (Python, free plan,
   Singapore), runs `pip install -r requirements.txt`, and starts `python -m hentai_addon`.
3. When it is live, the addon URL is `https://h-hentai.onrender.com/hentai.json`
   (the install page is the same host at `/`). Add that manifest URL in Hiotaku.

Notes:

- Render injects `PORT`; the app binds `0.0.0.0:$PORT` automatically. `/healthz` is the
  health check. The port opens only after the startup token warm-up (~1–3 s typical).
- The upstream warden JWT is bound to the egress IP. Render egress IPs can change on
  redeploy/restart; the app re-obtains the token at startup (`HHAVEN_TOKEN_FILE=/tmp/.hh_token`)
  and auto-refreshes once on `401/403`, so no secret needs to be stored in Render. The first
  request after a cold start may return a fast `502` while that happens — retrying works.
- Free-plan services spin down when idle; the first request after spin-down includes the
  platform wake-up time on top of the addon's own upstream wait.
- Alternatively create a Web Service manually: runtime **Python**, build
  `pip install -r requirements.txt`, start `python -m hentai_addon` (see `Procfile`),
  and set the env vars from `render.yaml`.

## Docker

```bash
docker build -t h-hentai .
docker run --rm -p 8080:8080 -v hh_token:/data h-hentai
```

`docker-compose.yml` is included:

```bash
docker compose up -d --build
```

The container stores its token in the `hh_token` volume (`/data/.hh_token`). Set
`PUBLIC_ORIGIN` when the container sits behind a reverse proxy or tunnel.

## Reverse proxy

Any HTTP proxy works. Forward `X-Forwarded-Proto` and `X-Forwarded-Host` (or set
`PUBLIC_ORIGIN`) so generated stream/subtitle URLs use the public `https://` origin:

```nginx
location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Host $host;
    proxy_buffering off;
    proxy_request_buffering off;
}
```

`proxy_buffering off` keeps range requests and HLS segments streaming smoothly.

## Smoke test

With the server running:

```bash
.venv/bin/python scripts/smoke_test.py http://127.0.0.1:8080
```

It checks the manifest, every API resource, both extras orders, playlist rewriting, an fMP4 init
segment with a `Range` request, and a real VTT subtitle, and fails if any API response exceeds
the 15 s upstream budget.

## Disclaimer

This addon only exposes metadata and media URLs returned by the public Hentai Haven API. It does
not host or scrape content. Adult material — 18+ only. Use it only where such content is legal.
