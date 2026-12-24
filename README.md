# Platen

[![CI](https://github.com/GoktugOcal/platen/actions/workflows/ci.yml/badge.svg)](https://github.com/GoktugOcal/platen/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

A self-hosted print & scan manager. Platen adds a web UI, users, a job log, statistics and
document routing (email, Paperless-ngx) on top of **CUPS** and **SANE**, in one container
that runs comfortably on a Raspberry Pi. It does not ship its own printer drivers or
protocol code.

> **Status: v0.6.** Multiple users, printing (including Office documents) with preview,
> printer options, presets, reprint and hold-and-release, scanning from
> the glass or the document feeder with page tools, PDF or image output and presets,
> scan-to-email, Paperless-ngx upload, automatic printer and scanner discovery, a job
> log, a usage dashboard with toner history, and page quotas. See [CHANGELOG.md](CHANGELOG.md)
> and [ROADMAP.md](ROADMAP.md).

| Print | Scan | Statistics (dark theme) |
|---|---|---|
| ![Print page](docs/screenshots/print.png) | ![Scanning page by page](docs/screenshots/scan.png) | ![Statistics dashboard](docs/screenshots/stats-dark.png) |
| **Job log** | **Devices (dark theme)** | |
| ![Job log](docs/screenshots/jobs.png) | ![Devices](docs/screenshots/devices-dark.png) | |

## What it does

- **Print**: upload a PDF, JPEG, PNG, HEIC (iPhone photos) or plain-text file, or several
  PDFs and photos at once to print as one job. Choose the printer, copies, one- or
  two-sided, color, page range, and from what the printer reports: **paper size,
  orientation, scaling** (fit / actual size / fill), **pages per sheet** and **quality**.
  Platen counts pages itself, sends the job to CUPS, and follows it until it completes.
- **Preview** the pages before anything is printed, then print, change the settings, or
  discard. **Print again** from any finished job while its file is kept.
- **Hold and release**: tick *Hold until I release it* and the job waits in Platen until
  you press *Release* on your phone at the printer (cancelled after 24 hours). Secure
  printing without special hardware.
- **Print presets**: save the settings you use often ("Two-sided, 2 per sheet") and fill
  the form with one click. Admins can share presets.
- **Scan** from the glass page by page, or from the **document feeder** (one- or two-sided)
  until it is empty. Choose the paper size (A4, Letter, Legal, A5 or the whole glass).
  Before finishing you can **rotate, crop** (drag, or fit to the content), **reorder** (drag
  or arrows), rescan or delete pages; **blank pages** are detected and can be left out.
- **Save scans** as one PDF (lossless via `img2pdf` when pages are untouched), or as JPEG
  or PNG images (a ZIP for several pages), at original quality or as a smaller file.
- **Scan presets** remember the scanner settings, the file type and where to send it, e.g.
  "Letters → Paperless, 200 DPI gray". Save one when finishing a scan; admins can share
  presets with everyone.
- **Send scans** by email (SMTP, e.g. Gmail) and/or to **Paperless-ngx**, with title, tags,
  correspondent and document type chosen at scan time. Failed deliveries can be retried, and
  the file always stays downloadable. Paperless receives PDFs.
- **Office documents** (docx, xlsx, pptx, odt, …) print with the bundled LibreOffice in the
  optional `-office` image.
- **Users**: local accounts with admin and user roles. Users only see their own jobs.
  Admins can limit which printers each user may use. Each user gets a personal API token
  and their own Paperless token, so documents are owned by the right Paperless user.
- **Statistics**: a built-in dashboard (no Prometheus or Grafana needed). It shows pages
  printed and scanned over time, paper saved by two-sided printing, colour vs black and
  white, per printer and per user, the most common errors, and toner level history read
  directly from the printer. It's also available as JSON at `/api/stats`.
- **Page quotas**: an optional per-user page limit per week or month. Jobs over the limit
  are refused (or only flagged, if you choose), and users see what's left on the Print page.
- **Job log**: every print and scan is a job with user, device, pages, options, status,
  times and any error. The status updates live.
- **Devices**: printer state, duplex/color support, supply levels (when reported) and the
  scanners SANE can see.
- **Clean web UI** inspired by shadcn/ui: a collapsible left sidebar, light, dark and
  system themes, and mobile layout. It's plain server-rendered HTML with HTMX, no build step.
- **JSON API** for everything above (`/api/...`, docs at `/docs`).

## Quick start

```bash
curl -O https://raw.githubusercontent.com/GoktugOcal/platen/main/compose.yaml
docker compose up -d
```

Printers and scanners on the network are found automatically. To print Office documents,
use the `-office` image: `PLATEN_IMAGE=ghcr.io/goktugocal/platen:latest-office docker compose up -d`
(or put `PLATEN_IMAGE=...` in a `.env` file next to `compose.yaml`, together with any other
settings from [.env.example](.env.example)).

To build from source instead: clone the repository and run `docker compose up -d --build`
(add `PLATEN_OFFICE=true` to `.env` for Office support).

**Just looking?** Try it with simulated devices, nothing is printed:
```bash
curl -O https://raw.githubusercontent.com/GoktugOcal/platen/main/compose.demo.yaml
docker compose -f compose.demo.yaml up -d    # http://localhost:8632, admin / demo-password
```

Open `http://<host>:8631`. On first start you are asked to create the admin account,
unless `PLATEN_PASSWORD` is set, in which case an admin `admin` is created with that password.
Do this right away: until the first admin exists, anyone who can reach the port could create it.

Runs on `arm64` (tested on a Raspberry Pi with Ubuntu 24.04) and `amd64`; CI runs the
tests on both. Images on `ghcr.io/goktugocal/platen`: `latest` and `X.Y.Z` for releases,
`edge` for the `main` branch, each also as `-office` (adds LibreOffice, about 390 MB).

Upgrade with `docker compose pull && docker compose up -d`. Your data lives in the
`platen-data` volume and is migrated automatically.

## Configuration

All settings are environment variables (see `.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `PLATEN_PORT` | `8631` | Web UI port |
| `PLATEN_PASSWORD` | *(empty)* | Creates admin `admin` with this password if there are no users yet. Otherwise use `/setup` |
| `PLATEN_PRINTERS` | *(empty)* | Extra printers, comma-separated `Name=ipp://host/ipp/print` (or just the URI) |
| `PLATEN_DISCOVER_PRINTERS` | `true` | Find IPP Everywhere / AirPrint printers on the network |
| `PLATEN_SCANNERS` | *(empty)* | Extra scanners, comma-separated `Name=http://host:port/eSCL` (WSD URLs also work) |
| `PLATEN_SCANNER_DISCOVERY` | `true` | Find eSCL (AirScan) scanners on the network |
| `PLATEN_DISCOVERY_INTERVAL` | `10` | Minutes between discovery runs (0 = only at start and on "Search again") |
| `PLATEN_DISCOVERY_FORGET_HOURS` | `24` | Remove auto-discovered printers not seen for this long |
| `PLATEN_SANE_BACKENDS` | `airscan` | SANE backends to enable |
| `PLATEN_SMTP_HOST` / `_PORT` / `_SECURITY` | *(empty)* / `587` / `starttls` | SMTP server for scan-to-email (`ssl` for port 465) |
| `PLATEN_SMTP_USER` / `_PASSWORD` / `_FROM` | *(empty)* | SMTP login. FROM defaults to the user |
| `PLATEN_EMAIL_MAX_MB` | `18` | Largest PDF to email (18 MB is about 24 MB once encoded; Gmail's limit is 25 MB) |
| `PLATEN_PAPERLESS_URL` | *(empty)* | Paperless-ngx base URL; enables "Send to Paperless" |
| `PLATEN_PAPERLESS_TOKEN` | *(empty)* | Fallback token for users who have not set their own |
| `PLATEN_PAPERLESS_WAIT` | `120` | Seconds to wait for Paperless to finish consuming |
| `PLATEN_OFFICE` | `false` | Build-time: `true` bundles LibreOffice for Office documents |
| `PLATEN_LIBREOFFICE` | `soffice` | LibreOffice command; empty turns local conversion off |
| `PLATEN_OFFICE_TIMEOUT` | `180` | Seconds allowed per document conversion |
| `PLATEN_GOTENBERG_URL` | *(empty)* | Use an existing Gotenberg instead, e.g. `http://127.0.0.1:3100` |
| `PLATEN_QUOTA_MODE` | `block` | `block` refuses jobs over a user's quota; `warn` only shows usage |
| `PLATEN_SUPPLY_SAMPLE_MINUTES` | `360` | How often toner levels are recorded for the dashboard (0 = off) |
| `PLATEN_TRUSTED_PROXIES` | `127.0.0.1` | Proxies whose `X-Forwarded-*` headers are trusted (see Remote access) |
| `PLATEN_HOST` | `0.0.0.0` | Address to listen on; `127.0.0.1` when only a local proxy or tunnel should reach it |
| `PLATEN_DATABASE_URL` | SQLite in `/data` | e.g. `postgresql+psycopg://user:pw@host/db` |
| `PLATEN_RETENTION_DAYS` | `30` | Days before stored files (uploads, PDFs) are deleted. Job records stay |
| `PLATEN_HOLD_HOURS` | `24` | Held print jobs not released within this many hours are cancelled |
| `PLATEN_MAX_UPLOAD_MB` | `50` | Upload size limit |
| `PLATEN_RATE_LIMIT_PER_MINUTE` | `600` | Requests per minute per user (per IP before login); 0 = off |
| `PLATEN_HEAVY_RATE_LIMIT_PER_MINUTE` | `30` | Uploads, scans, retries and device searches per minute per user; 0 = off |
| `PLATEN_TRUSTED_ORIGINS` | *(empty)* | Extra browser origins allowed to submit forms (rarely needed, see Security) |
| `PLATEN_SECRET_KEY` | *(generated)* | Cookie signing key. Generated into `/data/secret_key` if unset |
| `CUPS_SERVER` | *(bundled)* | Use an external CUPS (e.g. `localhost:631`) instead of the bundled one |
| `TZ` | `UTC` | Timezone for timestamps in the UI |

To find your printer's IPP path and scanner URL, run `avahi-browse -rt _ipp._tcp` and
`avahi-browse -rt _uscan._tcp` on the host and look at the `rp=` and `rs=` TXT records.
They are usually `ipp/print` and `eSCL`.

## Users and access

- **Roles**: *admin* (everything, user management, device refresh) and *user* (print, scan,
  own jobs only). There is always at least one active admin.
- **Passwords** are hashed with scrypt. Changing a password or disabling a user logs them out
  everywhere. Repeated failed logins are slowed down.
- **API tokens**: create one on the Account page and use `Authorization: Bearer <token>`.
- There is no external identity provider (OIDC) on purpose: Platen stays light enough for a
  Raspberry Pi. Tailscale identity headers may come later.

## Security

- **Cross-site requests are blocked.** A form or API write coming from another website is
  refused, so a malicious page can't print, cancel jobs or log you in/out through your
  browser. Platen checks the browser's `Sec-Fetch-Site` header (and `Origin` for older
  browsers) instead of hidden form tokens. Scripts and `curl` with an API token are not
  affected. If an old browser behind a proxy that rewrites the `Host` header gets
  "Cross-site request blocked", add your public address to `PLATEN_TRUSTED_ORIGINS`
  (e.g. `https://print.example.com`).
- **Strict Content-Security-Policy**: pages only run Platen's own scripts (no inline code)
  and cannot be embedded in other sites. Plus `nosniff`, `Referrer-Policy: same-origin` and
  a restrictive `Permissions-Policy`.
- **Rate limits** per user (or per IP before login), and oversized uploads are refused from
  the `Content-Length` header before anything is read. Limits are in memory, so they reset on
  restart.
- HSTS is left to your HTTPS proxy.

## Quotas

An admin sets a quota per user (Users → Edit): pages per week or per month, where 0 means
unlimited. Printed pages count × copies, including jobs still in progress, so a burst of
jobs can't go over the limit. In `block` mode a job that would go over is refused with a
message saying how many pages are left. Plain-text files only report their page count
after printing, so they count afterwards.

## Remote access

Platen deliberately ships no remote-access component. Use whatever you already run; Platen
only needs to see the right client address and scheme. Bind it to localhost when
everything comes in through a local proxy or tunnel (`PLATEN_HOST=127.0.0.1`), and list
the proxy in `PLATEN_TRUSTED_PROXIES` if it isn't on the same machine. With HTTPS in
front, the login cookie is automatically marked `Secure`.

Serve Platen on its own hostname or port; a sub-path such as `/platen/` is not supported.
Allow uploads up to `PLATEN_MAX_UPLOAD_MB` (default 50 MB) in your proxy.

**Tailscale** (on the host):
```bash
tailscale serve --bg --https=8443 http://127.0.0.1:8631
# -> https://<machine>.<tailnet>.ts.net:8443
```

**Caddy**:
```
print.example.com {
    reverse_proxy 127.0.0.1:8631
}
```

**nginx**:
```nginx
location / {
    proxy_pass http://127.0.0.1:8631;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    client_max_body_size 50m;
}
```

**Cloudflare Tunnel**: point an ingress rule at `http://localhost:8631`. Consider putting
Cloudflare Access in front, because Platen's login is then the only thing guarding it on
the public internet.

**WireGuard / other VPNs**: nothing to configure. Open `http://<lan-ip>:8631` while
connected.

Whatever you choose, finish `/setup` (create the admin) **before** exposing Platen.

## Scan-to-email with Gmail

1. Turn on 2-step verification for the Google account, then create an app password at
   <https://myaccount.google.com/apppasswords>.
2. In `.env`: `PLATEN_SMTP_HOST=smtp.gmail.com`, `PLATEN_SMTP_USER=you@gmail.com`,
   `PLATEN_SMTP_PASSWORD=<app password>`.
3. Run `docker compose up -d`. Users set their default address on the Account page.

## Paperless-ngx

Set `PLATEN_PAPERLESS_URL`. Each user pastes their Paperless API token (Paperless → profile →
API Auth Token) on the Platen Account page, so uploads belong to them. Documents go through
the REST API (`/api/documents/post_document/`), not the consume folder. Platen waits for
Paperless to finish and links to the new document, and reports duplicates and other failures
on the job page.

## Office documents (optional)

```bash
echo 'PLATEN_OFFICE=true' >> .env
docker compose up -d --build
```

This bundles a headless LibreOffice in the Platen image (about 390 MB more; prebuilt as
`ghcr.io/goktugocal/platen:<version>-office`). Nothing extra runs in the background:
Platen starts LibreOffice only while converting a file, one file at a time, so memory is
only used during a conversion. Common Microsoft fonts are replaced by metric-compatible
ones (Liberation, Carlito, Caladea), so layouts stay the same.

If you already run [Gotenberg](https://gotenberg.dev), set `PLATEN_GOTENBERG_URL` instead
and use the standard image.

## How it is built

One container runs:

- **cupsd**, listening only on `/run/cups/cups.sock`. It has no TCP port, so it does not
  clash with a CUPS on the host. Printers are added as driverless queues
  (`lpadmin -m everywhere`).
- **SANE** with **sane-airscan** (eSCL/WSD), so most network MFPs work without vendor drivers.
- **FastAPI** app with Jinja2 + HTMX pages, SQLite in `/data` (Postgres optional), and an
  in-process job runner. Each job runs a list of steps (`app/jobs/steps.py`): print is
  *convert → count pages → submit → wait*, scan is *build output → deliveries*. New features
  are added as new steps.

### Device discovery

Platen finds printers (`_ipp`/`_ipps`) and eSCL scanners (`_uscan`/`_uscans`) itself with
multicast DNS. It uses python-zeroconf directly instead of going through avahi over D-Bus,
so it also works under Docker's default AppArmor profile on Ubuntu. Each device found is
set up with its fixed address (`ipp://IP:631/ipp/print`, `http://IP:8080/eSCL`), so
printing and scanning don't depend on mDNS afterwards. Discovery runs at start, every
`PLATEN_DISCOVERY_INTERVAL` minutes, and when an admin presses **Search again** on the
Devices page. If a printer's address changes, its queue follows it.

Manual entries (`PLATEN_PRINTERS` / `PLATEN_SCANNERS`) are always set up as well. A
discovered device on the same host as a manual entry is skipped, so nothing appears twice.

Limits:
- **Driverless devices only:** printers that support IPP Everywhere / AirPrint / Mopria
  (most printers sold since about 2015) and eSCL / AirScan scanners. Printers that need a
  vendor driver, or that only accept raw jobs on port 9100 or LPD, are not supported.
- **Same network segment:** mDNS doesn't cross routers or VLANs. Use an mDNS reflector, or
  add the device by address. The container needs `network_mode: host` (mDNS doesn't
  cross Docker's bridge network either).
- **IPv4 only:** devices are reached by their IPv4 address.
- **Scanners announced only by WS-Discovery (WSD) aren't found;** add them with a WSD
  URL in `PLATEN_SCANNERS`.
- **USB devices aren't discovered** (see below).

### USB devices

Not needed for network printers and scanners. For USB, pass the device in
(`devices: ["/dev/bus/usb:/dev/bus/usb"]`) and add the vendor SANE backend to
`PLATEN_SANE_BACKENDS`. A detailed, least-privilege USB guide is still to come.

## API

Interactive docs are at `/docs`. Authenticate with `Authorization: Bearer <api token>`
(create a token on the Account page).

```bash
H="Authorization: Bearer plt_..."
# print
curl -H "$H" -F file=@doc.pdf -F printer=HP_LaserJet_MFP_M234dw -F duplex=two-sided-long-edge \
     http://localhost:8631/api/print
# scan two pages and download the PDF
JOB=$(curl -s -H "$H" -H 'content-type: application/json' \
      -d '{"scanner":"airscan:e0:HP LaserJet MFP M234dw","dpi":200}' \
      http://localhost:8631/api/scan | jq -r .id)
curl -H "$H" -X POST http://localhost:8631/api/scan/$JOB/pages
curl -H "$H" -X POST http://localhost:8631/api/scan/$JOB/pages
# finish; optionally deliver: {"email": "...", "paperless": {"title": "...", "tags": [1]}}
curl -H "$H" -H 'content-type: application/json' -d '{"email":"me@example.com"}' \
     http://localhost:8631/api/scan/$JOB/finish
curl -H "$H" -o scan.pdf http://localhost:8631/api/jobs/$JOB/file
```

More scanning calls:

| Call | What it does |
|---|---|
| `POST /api/scan` with `source`, `paper_size` | Use the feeder (`"ADF"`, `"ADF Duplex"`, as listed by `/api/scanners/capabilities`) and a paper size (`a4`, `letter`, `legal`, `a5`) |
| `POST /api/scan` with `{"preset": 3}` | Start with a saved preset's settings |
| `POST /api/scan/{id}/feeder` | Scan everything in the feeder; returns the new pages |
| `POST /api/scan/{id}/pages/{page}/rotate` | `{"degrees": 90}` turns clockwise, `-90` turns left |
| `POST /api/scan/{id}/pages/{page}/crop` | `{"left": 0, "top": 0, "right": 0.5, "bottom": 0.5}` as fractions of the page, `{"auto": true}` fits the content, `{}` removes the crop |
| `PUT /api/scan/{id}/pages` | `{"pages": [ids in the new order]}` |
| `POST /api/scan/{id}/finish` | Also takes `format` (`pdf`, `jpeg`, `png`), `quality` (`null`, `60`, `40`), `skip_blank`, `save_preset` (a name) and `share_preset` |
| `GET /api/presets`, `DELETE /api/presets/{id}` | List and delete presets |

More printing calls:

| Call | What it does |
|---|---|
| `GET /api/printers/{name}/capabilities` | Paper sizes (and which are loaded), qualities, pages per sheet, color, duplex |
| `POST /api/print` with `media`, `orientation`, `scaling`, `number_up`, `quality` | e.g. `media=iso_a5_148x210mm`, `orientation=landscape`, `scaling=fit` (`fill`, `none`), `number_up=2`, `quality=draft` |
| `POST /api/print` with several `file` fields | PDFs and photos printed as one job, in the order given |
| `POST /api/print` with `hold=true` | Wait for release; then `POST /api/jobs/{id}/release` |
| `POST /api/print` with `preset=3` | Use a print preset (fields you give override it); `save_preset=Name` saves one |
| `POST /api/jobs/{id}/reprint` | Print a finished job again; optional `{"printer": "...", "copies": 2, "hold": true}` |
| `GET /api/print/{id}/pages/{n}` | JPEG preview of page *n* |
| `GET /api/print/presets`, `DELETE /api/print/presets/{id}` | List and delete print presets |

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/pytest                                   # uses fake printer/scanner backends
PLATEN_BACKEND=fake PLATEN_DATA_DIR=./data PLATEN_PASSWORD=dev-password \
  .venv/bin/uvicorn app.main:create_app --factory --reload --port 8631   # UI without hardware
docker build --target test .                       # run the tests inside the image
# against Postgres:
PLATEN_TEST_DATABASE_URL=postgresql+psycopg://user:pw@localhost/platen_test .venv/bin/pytest
```

## Roadmap

See [ROADMAP.md](ROADMAP.md). In short:
- **v0.4:** polish and ship (new UI, discovery, CI and images, security hardening)
- **v0.5:** scanning depth (feeder, page tools, formats, presets)
- **v0.6:** printing depth (preview, options, presets, hold and release)
- **v0.7:** native print queue (AirPrint / Mopria) with per-user accounting
- **v0.8:** integrations and alerts (SMB / WebDAV, webhooks, Home Assistant)
- **v0.9:** accounting and admin (groups, costs, CSV, audit log, two-factor login)
- **v1.0:** stable (backup, USB, optional driver image, docs)

## License

Copyright 2026 Göktuğ Öcal. Licensed under the [Apache License 2.0](LICENSE).
Bundled third-party files are listed in [NOTICE](NOTICE).
