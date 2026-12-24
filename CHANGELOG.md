# Changelog

All notable changes to Platen. Versions follow [semantic versioning](https://semver.org);
before 1.0, minor versions may change configuration, and upgrades migrate data
automatically.

## [0.6.0] - 2026-12-24

Printing depth.

### Added
- **Printer options**: paper size (with the sizes loaded in a tray marked), orientation,
  scaling (fit to page, actual size, fill), pages per sheet and print quality. Paper sizes
  and qualities are read from the printer; options the printer lacks (two-sided, color)
  are not offered.
- **Preview**: see the pages before printing, change the settings or discard the file.
  Office documents are converted for the preview. Print jobs show their pages too.
- **Several files at once**: PDFs and photos are combined into one PDF, photos fitted to
  the chosen paper size.
- **HEIC photos** (iPhone and many Android phones) can be printed.
- **Print again** from a finished job while its file is kept.
- **Hold and release**: a held job waits in Platen until its owner releases it, for example
  from a phone at the printer. Held jobs not released within `PLATEN_HOLD_HOURS` (default
  24) are cancelled.
- **Print presets**, per user or shared by an admin.
- API: print options, several files, `hold`, `preset` and `save_preset` on `/api/print`;
  `/api/printers/{name}/capabilities`, `/api/jobs/{id}/release`, `/api/jobs/{id}/reprint`,
  page previews, and `/api/print/presets`.

### Changed
- A job's page count takes pages per sheet into account (quotas and statistics count
  printed sides).

## [0.5.0] - 2026-12-24

Scanning depth.

### Added
- **Document feeder**: choose the glass, the feeder or the two-sided feeder (from the
  scanner's own sources) and scan the whole stack in one go. Several batches can go into
  one scan.
- **Paper size**: A4, Letter, Legal, A5 or the whole scan area; only sizes that fit the
  scanner are offered.
- **Page tools**: rotate, crop (drag a box, or fit to the content), reorder (drag, or the
  arrows on each page) before finishing. Edits are applied once, when the file is made.
- **Blank pages** are detected when scanned, marked *Blank*, and can be left out.
- **Output formats**: PDF, JPEG or PNG (several images come as a ZIP), at original quality
  or as a smaller file. Email sends whichever file was made; Paperless takes PDFs.
- **Scan presets**: save the scanner settings, output and destinations when finishing a
  scan, start a scan from a preset with one click. Admins can share presets.
- API: `source`, `paper_size` and `preset` when starting a scan; `/feeder`, `/rotate`,
  `/crop`, page order, output options on finish, and `/api/presets`.

## [0.4.0] - 2026-12-24

Polish and ship: easy to install and to trust.

### Added
- **Published images** on `ghcr.io/goktugocal/platen` for `amd64` and `arm64`: `latest`,
  `X.Y.Z`, `X.Y`, and `edge` (main branch), each also as `-office`. CI runs the tests on
  both architectures.
- **Automatic discovery** of printers and scanners on the network with Platen's own mDNS
  client. It works under Docker's default AppArmor profile, so no avahi or D-Bus is needed.
  Found and manually configured devices are merged (manual entries win), searched again
  every 10 minutes, and forgotten after 24 hours offline.
- **Office documents printed with LibreOffice inside Platen** (the `-office` image, or build
  with `PLATEN_OFFICE=true`). LibreOffice only runs while a file is converted.
- **New interface** inspired by shadcn/ui: collapsible left sidebar (Ctrl+B), light, dark
  and system themes, Lucide icons.
- **Security hardening:**
  - cross-site requests are blocked (`Sec-Fetch-Site`, with `Origin` as fallback)
  - strict Content-Security-Policy with no inline scripts, plus other security headers
  - rate limits per user, or per IP before login
  - oversized uploads are refused before they are read
- `compose.demo.yaml` to try Platen with simulated devices, and screenshots in the README.
- `ROADMAP.md`.

### Changed
- `compose.yaml` uses the published image by default (`PLATEN_IMAGE` picks another one),
  and no longer mounts `/run/dbus`.
- Cancelling a print job now stops it in CUPS immediately.
- The "No printers found" warning only appears when Platen has no printer at all.

### Removed
- The Gotenberg sidecar in `compose.yaml` (`PLATEN_GOTENBERG_URL` still works for an
  existing Gotenberg). `PLATEN_GOTENBERG_TIMEOUT` is now `PLATEN_OFFICE_TIMEOUT`.
- Pico CSS.

### New settings
`PLATEN_IMAGE`, `PLATEN_OFFICE` (build), `PLATEN_LIBREOFFICE`, `PLATEN_OFFICE_TIMEOUT`,
`PLATEN_DISCOVERY_INTERVAL`, `PLATEN_RATE_LIMIT_PER_MINUTE`,
`PLATEN_HEAVY_RATE_LIMIT_PER_MINUTE`, `PLATEN_TRUSTED_ORIGINS`.

## [0.3.0] - 2026-11-23

### Added
- Statistics dashboard (`/stats`, `/api/stats`):
  - pages printed and scanned over time
  - paper saved by two-sided printing, colour vs black and white
  - per printer and per user, most common errors
  - dependency-free SVG charts with tooltips and table views
- Toner history, read directly from the printer over IPP every 6 hours.
- Per-user page quotas per week or month, in block or warn mode.
- Remote access through any proxy, tunnel or VPN: `PLATEN_TRUSTED_PROXIES` and README
  recipes for Tailscale, Caddy, nginx, Cloudflare Tunnel and WireGuard.
- Apache-2.0 license.

## [0.2.0] - 2026-11-23

### Added
- Local user accounts:
  - admin and user roles, per-user printer permissions
  - personal API tokens
  - login throttling, and a first-run `/setup` page
- Scan-to-email over SMTP (e.g. Gmail) and Paperless-ngx upload with per-user tokens. A
  failed delivery can be retried without failing the job.
- Office documents via an optional Gotenberg sidecar.
- Optional Postgres via `PLATEN_DATABASE_URL`; SQLite stays the default.

## [0.1.0] - 2026-11-23

### Added
- First version: one container with CUPS, SANE (sane-airscan) and a FastAPI + HTMX web
  interface.
- Upload-to-print, page-by-page scanning to PDF, a live job log and a JSON API.

[0.4.0]: https://github.com/GoktugOcal/platen/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/GoktugOcal/platen/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/GoktugOcal/platen/releases/tag/v0.2.0
