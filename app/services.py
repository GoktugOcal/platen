"""Business logic shared by the HTML UI and the JSON API.

Every operation on jobs takes the acting ``User``: regular users only see and
change their own jobs, admins see everything.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from starlette.datastructures import UploadFile

from . import imaging, quotas
from .config import Settings
from .convert import ConversionError, convert_office
from .db import Database
from .delivery import PaperlessClient, PaperlessError
from .devices import (
    PAPER_SIZES,
    PrinterBackend,
    PrinterError,
    PrinterInfo,
    PrintCaps,
    ScannerBackend,
    ScannerCaps,
    ScannerError,
    ScannerInfo,
    ScanOptions,
    media_size_mm,
    source_kind,
)
from .devices.printers import name_from_uri, queue_name
from .jobs import JobRunner, deliver
from .models import (
    FINAL_STATUSES,
    Delivery,
    DeliveryKind,
    DeliveryStatus,
    Job,
    JobKind,
    JobStatus,
    PrintPreset,
    ScanPage,
    ScanPreset,
    User,
    new_id,
    utcnow,
)
from .models import SupplySample
from .pdf import (
    ALL_OFFICE_EXTENSIONS,
    EXTENSIONS,
    IMAGE_TYPES,
    count_pages,
    detect_office,
    detect_type,
    heic_supported,
    heic_to_jpeg,
    is_valid_page_range,
    merge_to_pdf,
    render_page,
)
from .users import UserError, validate_email

log = logging.getLogger(__name__)

EXTENSION_TYPES = {".pdf": "pdf", ".jpg": "jpeg", ".png": "png", ".txt": "text",
                   ".heic": "heic"}

DUPLEX_OPTIONS = {
    "one-sided": "One-sided",
    "two-sided-long-edge": "Two-sided (long edge)",
    "two-sided-short-edge": "Two-sided (short edge)",
}
COLOR_OPTIONS = {"": "Printer default", "color": "Color", "monochrome": "Black & white"}
ORIENTATION_OPTIONS = {"": "Automatic", "portrait": "Portrait", "landscape": "Landscape"}
SCALING_OPTIONS = {"": "Automatic", "fit": "Fit to page", "none": "Actual size",
                   "fill": "Fill the page"}
QUALITY_OPTIONS = {"draft": "Draft", "normal": "Normal", "high": "High"}
MAX_PRINT_FILES = 20
PREVIEW_PAGES = 60                    # thumbnails shown on the preview page
SCANNER_CACHE_SECONDS = 300
PRINTER_CAPS_CACHE_SECONDS = 300
PAPERLESS_CACHE_SECONDS = 300


class ServiceError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass
class PaperlessRequest:
    title: str = ""
    tags: list[int] = field(default_factory=list)
    correspondent: int | None = None
    document_type: int | None = None


@dataclass
class DeliveryRequest:
    email: str | None = None
    paperless: PaperlessRequest | None = None


@dataclass
class PrintOptions:
    copies: int = 1
    duplex: str = "one-sided"
    color_mode: str = ""
    page_range: str = ""
    media: str = ""                   # PWG name; "" = printer default
    orientation: str = ""
    scaling: str = ""
    number_up: int = 1
    quality: str = ""
    hold: bool = False                # wait until the user releases the job

    @classmethod
    def from_job(cls, job: Job) -> "PrintOptions":
        return cls(copies=job.copies, duplex=job.duplex or "one-sided",
                   color_mode=job.color_mode or "", page_range=job.page_range or "",
                   media=job.media or "", orientation=job.orientation or "",
                   scaling=job.scaling or "", number_up=job.number_up or 1,
                   quality=job.print_quality or "")

    @classmethod
    def from_preset(cls, preset: "PrintPreset") -> "PrintOptions":
        return cls(copies=preset.copies, duplex=preset.duplex or "one-sided",
                   color_mode=preset.color_mode or "", media=preset.media or "",
                   orientation=preset.orientation or "", scaling=preset.scaling or "",
                   number_up=preset.number_up or 1, quality=preset.print_quality or "",
                   hold=preset.hold)


@dataclass
class OutputRequest:
    format: str = "pdf"               # pdf | jpeg | png
    quality: int | None = None        # None = keep the scanned JPEGs as they are
    skip_blank: bool = False


def _crop_text(crop) -> str | None:
    return ",".join(f"{v:.4f}" for v in crop) if crop else None


def _page_image(page: ScanPage) -> imaging.PageImage:
    return imaging.PageImage(Path(page.path), page.rotation, page.crop_box)


class Services:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        printers: PrinterBackend,
        scanners: ScannerBackend,
        runner: JobRunner,
        discoverer=None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.printers = printers
        self.scanners = scanners
        self.runner = runner
        self._scanner_cache: tuple[float, list[ScannerInfo]] | None = None
        self._caps_cache: dict[str, ScannerCaps] = {}
        self._print_caps_cache: dict[str, tuple[float, PrintCaps]] = {}
        self._prepare_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._paperless_cache: dict[str, tuple[float, dict]] = {}
        self.device_messages: list[str] = []
        self.discoverer = discoverer
        self.device_origin: dict[str, str] = {}      # CUPS queue -> manual | discovered
        self.scanner_origin: dict[str, str] = {}     # airscan device name -> manual | discovered
        self._last_seen: dict[str, float] = {}
        self._scanners_seen: dict[str, tuple[str, str, float]] = {}  # label -> (uri, host, seen)
        self.last_discovery: dict | None = None

    # --- devices ------------------------------------------------------------

    async def list_printers(self, user: User | None = None) -> list[PrinterInfo]:
        """All printers, or only those ``user`` may print to."""
        try:
            printers = await asyncio.to_thread(self.printers.list_printers)
        except Exception as exc:  # noqa: BLE001 - CUPS down should not break pages
            log.warning("could not list printers: %s", exc)
            return []
        if user is not None:
            printers = [p for p in printers if user.may_use_printer(p.name)]
        return printers

    async def get_printer(self, name: str, user: User) -> PrinterInfo:
        if not user.may_use_printer(name):
            raise ServiceError("You are not allowed to use this printer", 403)
        for printer in await self.list_printers():
            if printer.name == name:
                return printer
        raise ServiceError(f"Unknown printer: {name}", 404)

    async def sync_devices(self) -> list[str]:
        """Set up printers and scanners from PLATEN_* settings plus network discovery.

        Manual entries always win; a discovered device on the same host is skipped.
        Discovered printers that stay unseen for ``discovery_forget_hours`` are removed.
        """
        from .container_setup import scanner_entries, write_airscan_conf
        from .discovery import DiscoveryResult, discover

        st = self.settings
        messages: list[str] = []
        found = DiscoveryResult()
        if self.discoverer is not None and (st.discover_printers or st.scanner_discovery):
            found = await asyncio.to_thread(discover, self.discoverer, st.discovery_timeout)

        # --- printers
        wanted: list[tuple[str, str, str, str]] = []   # (queue, uri, label, origin)
        manual_hosts: set[str] = set()
        for name, uri in st.printer_entries():
            label = name or name_from_uri(uri)
            wanted.append((queue_name(label), uri, label, "manual"))
            manual_hosts.add(urlparse(uri).hostname or uri)
        if st.discover_printers:
            for f in found.printers:
                if f.host in manual_hosts:
                    continue
                wanted.append((queue_name(f.label), f.uri, f.label, "discovered"))
        now = time.monotonic()
        for queue, uri, label, origin in wanted:
            try:
                await asyncio.to_thread(self.printers.ensure_queue, queue, uri, label)
            except PrinterError as exc:
                log.warning("%s", exc)
                messages.append(str(exc))
                continue
            self.device_origin[queue] = origin
            if origin == "discovered":
                self._last_seen[queue] = now
        forget = st.discovery_forget_hours * 3600
        for queue, seen in list(self._last_seen.items()):
            if now - seen > forget and self.device_origin.get(queue) == "discovered":
                try:
                    await asyncio.to_thread(self.printers.remove_queue, queue)
                    messages.append(f"Removed {queue}: not seen on the network for "
                                    f"{st.discovery_forget_hours} hours.")
                except PrinterError as exc:
                    log.warning("%s", exc)
                self._last_seen.pop(queue, None)
                self.device_origin.pop(queue, None)

        # --- scanners (sane-airscan reads its config on every scan, so rewriting is enough)
        entries = scanner_entries(st.scanners)
        manual_scan_hosts = {urlparse(url).hostname for _, url in entries}
        origins = {name: "manual" for name, _ in entries}
        if st.scanner_discovery:
            # Remember scanners across runs: one lost mDNS answer must not drop a scanner.
            for f in found.scanners:
                self._scanners_seen[f.label] = (f.uri, f.host, now)
            for label, (uri, host, seen) in sorted(self._scanners_seen.items()):
                if now - seen > forget:
                    del self._scanners_seen[label]
                    continue
                if host in manual_scan_hosts or label in origins:
                    continue
                entries.append((label, uri))
                origins[label] = "discovered"
        self.scanner_origin = origins
        if st.sane_config_dir.is_dir():
            try:
                if await asyncio.to_thread(write_airscan_conf, st.sane_config_dir, entries):
                    self._scanner_cache = None
                    self._caps_cache.clear()
            except OSError as exc:
                messages.append(f"Could not update the scanner config: {exc}")

        if not wanted and not await asyncio.to_thread(self.printers.list_printers):
            messages.append("No printers found. Make sure the printer supports IPP Everywhere "
                            "/ AirPrint and is on the same network, or set PLATEN_PRINTERS.")
        self.last_discovery = {"printers": len(found.printers), "scanners": len(found.scanners),
                               "at": utcnow()}
        self.device_messages = messages
        return messages

    def scanner_source(self, device_id: str) -> str:
        """'manual' / 'discovered' for airscan devices (id: airscan:<n>:<name>)."""
        name = device_id.split(":", 2)[2] if device_id.count(":") >= 2 else device_id
        return self.scanner_origin.get(name, "")

    async def list_scanners(self, refresh: bool = False) -> list[ScannerInfo]:
        cached = self._scanner_cache
        if not refresh and cached and time.monotonic() - cached[0] < SCANNER_CACHE_SECONDS:
            return cached[1]
        try:
            scanners = await asyncio.to_thread(self.scanners.list_scanners)
        except ScannerError as exc:
            log.warning("could not list scanners: %s", exc)
            scanners = []
        self._scanner_cache = (time.monotonic(), scanners)
        if refresh:
            self._caps_cache.clear()
        return scanners

    async def get_scanner(self, device: str) -> ScannerInfo:
        for scanner in await self.list_scanners():
            if scanner.id == device:
                return scanner
        raise ServiceError(f"Unknown scanner: {device}", 404)

    async def scanner_caps(self, device: str) -> ScannerCaps:
        if device not in self._caps_cache:
            lock = self.runner.device_lock(device)
            async with lock:
                try:
                    caps = await asyncio.to_thread(self.scanners.capabilities, device)
                except ScannerError as exc:
                    raise ServiceError(f"Scanner not reachable: {exc}", 502) from exc
            self._caps_cache[device] = caps
        return self._caps_cache[device]

    # --- jobs ---------------------------------------------------------------

    def list_jobs(self, user: User, kind: str | None = None, status: str | None = None,
                  limit: int = 200) -> list[Job]:
        owner = None if user.is_admin else user.username
        return self.db.list_jobs(kind, status, limit, user=owner)

    def get_job(self, job_id: str, user: User) -> Job:
        job = self.db.get_job(job_id)
        # Hide other users' jobs completely (404, not 403).
        if job is None or not (user.is_admin or job.user == user.username):
            raise ServiceError("Job not found", 404)
        return job

    def job_dir(self, job_id: str) -> Path:
        return self.settings.jobs_dir / job_id

    def job_file(self, job_id: str, user: User) -> tuple[Job, Path]:
        job = self.get_job(job_id, user)
        if not job.file_path or job.files_purged:
            raise ServiceError("No file is stored for this job", 404)
        path = Path(job.file_path)
        if not path.is_file():
            raise ServiceError("The file is no longer available", 404)
        return job, path

    async def cancel_job(self, job_id: str, user: User) -> Job:
        job = self.get_job(job_id, user)
        if job.status in FINAL_STATUSES:
            raise ServiceError(f"Job is already {job.status}", 409)
        was_open = job.status == JobStatus.OPEN
        job = self.db.update_job(job_id, status=JobStatus.CANCELLED, finished_at=utcnow())
        if job.cups_job_id:
            # Stop the printer now rather than at the runner's next poll (which also
            # cancels, harmlessly, as a fallback).
            await asyncio.to_thread(self.printers.cancel, job.cups_job_id)
        if job.kind == JobKind.SCAN or was_open:
            self._purge(job)  # an unfinished scan or a discarded print preview
        return job

    def _purge(self, job: Job) -> None:
        shutil.rmtree(self.job_dir(job.id), ignore_errors=True)
        self.db.update_job(job.id, files_purged=True)

    def cleanup(self) -> int:
        """Delete stored files of old jobs, abandon stale scan sessions and print
        previews, and cancel held prints nobody released."""
        now = utcnow()
        for job in self.db.stale_scan_sessions(now - timedelta(days=1)):
            what = "scan session" if job.kind == JobKind.SCAN else "print preview"
            self.db.update_job(job.id, status=JobStatus.CANCELLED, finished_at=now,
                               error=f"{what} abandoned")
        hours = self.settings.hold_hours
        for job in self.db.expired_holds(now - timedelta(hours=hours)):
            self.db.update_job(job.id, status=JobStatus.CANCELLED, finished_at=now,
                               error=f"not released within {hours} hours")
        purged = 0
        for job in self.db.jobs_to_purge(now - timedelta(days=self.settings.retention_days)):
            self._purge(job)
            purged += 1
        return purged

    # --- printing -----------------------------------------------------------

    @property
    def accepted_upload_types(self) -> list[str]:
        types = [".pdf", ".jpg", ".jpeg", ".png", ".txt"]
        if heic_supported():
            types += [".heic", ".heif"]
        if self.settings.office_enabled:
            types += ALL_OFFICE_EXTENSIONS
        return types

    async def printer_caps(self, name: str) -> PrintCaps:
        """Paper sizes, qualities, ... of a printer (cached for a few minutes)."""
        cached = self._print_caps_cache.get(name)
        if cached and time.monotonic() - cached[0] < PRINTER_CAPS_CACHE_SECONDS:
            return cached[1]
        try:
            caps = await asyncio.to_thread(self.printers.capabilities, name)
        except PrinterError as exc:
            # Still printable with the printer's defaults; do not cache the failure.
            log.warning("could not read the options of %s: %s", name, exc)
            info = next((p for p in await self.list_printers() if p.name == name), None)
            return PrintCaps(color=bool(info and info.color), duplex=bool(info and info.duplex))
        self._print_caps_cache[name] = (time.monotonic(), caps)
        return caps

    def _check_options(self, opts: PrintOptions, caps: PrintCaps) -> PrintOptions:
        opts.page_range = (opts.page_range or "").strip()
        if not 1 <= opts.copies <= 99:
            raise ServiceError("Copies must be between 1 and 99")
        if opts.duplex not in DUPLEX_OPTIONS:
            raise ServiceError("Invalid duplex option")
        if opts.duplex != "one-sided" and not caps.duplex:
            raise ServiceError("This printer cannot print on both sides")
        if opts.color_mode not in COLOR_OPTIONS:
            raise ServiceError("Invalid color mode")
        if opts.color_mode == "color" and not caps.color:
            raise ServiceError("This printer prints in black and white only")
        if opts.page_range and not is_valid_page_range(opts.page_range):
            raise ServiceError("Page range must look like 1-3,5")
        if opts.media and opts.media not in caps.media:
            raise ServiceError("This printer does not offer that paper size")
        if opts.orientation not in ORIENTATION_OPTIONS:
            raise ServiceError("Invalid orientation")
        if opts.scaling not in SCALING_OPTIONS:
            raise ServiceError("Invalid scaling")
        if opts.number_up not in caps.number_up:
            raise ServiceError("This printer cannot print that many pages per sheet")
        if opts.quality and opts.quality not in caps.qualities:
            raise ServiceError("This printer does not offer that print quality")
        return opts

    @staticmethod
    def _option_fields(opts: PrintOptions) -> dict:
        return dict(
            copies=opts.copies, duplex=opts.duplex, color_mode=opts.color_mode or None,
            page_range=opts.page_range or None, media=opts.media or None,
            orientation=opts.orientation or None, scaling=opts.scaling or None,
            number_up=opts.number_up, print_quality=opts.quality or None,
        )

    def _queue_print(self, job: Job, hold: bool) -> Job:
        """Send a prepared print job to the printer, or hold it for release."""
        if hold:
            return self.db.update_job(job.id, status=JobStatus.HELD, held_at=utcnow())
        job = self.db.update_job(job.id, status=JobStatus.QUEUED, held_at=None)
        self.runner.submit(job.id)
        return job

    async def create_print_job(
        self,
        user: User,
        uploads: UploadFile | list[UploadFile] | None,
        printer: str,
        options: PrintOptions | None = None,
        preview: bool = False,
        preset_name: str | None = None,
        share_preset: bool = False,
    ) -> Job:
        """Print uploaded files. Several PDFs and photos become one PDF. ``preview``
        keeps the job open on the preview page instead of printing it."""
        opts = options or PrintOptions()
        info = await self.get_printer(printer, user)
        try:
            quotas.check(self.db, user, 1, self.settings.quota_mode)
        except quotas.QuotaExceeded as exc:
            raise ServiceError(str(exc), 403) from exc
        caps = await self.printer_caps(info.name)
        self._check_options(opts, caps)
        if isinstance(uploads, UploadFile) or uploads is None:
            uploads = [uploads] if uploads is not None else []
        uploads = [u for u in uploads if u is not None and u.filename]
        if not uploads:
            raise ServiceError("Choose a file to print")
        if len(uploads) > MAX_PRINT_FILES:
            raise ServiceError(f"Print up to {MAX_PRINT_FILES} files at once")
        if preset_name is not None:
            self._check_preset_name(user, preset_name, share_preset, PrintPreset)

        job_id = new_id()
        job_dir = self.job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        page_mm = media_size_mm(opts.media or caps.media_default) or PAPER_SIZES["a4"][1:]
        try:
            path, size, filename = await self._store_uploads(uploads, job_dir, page_mm)
        except ServiceError:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise

        job = self.db.add_job(Job(
            id=job_id, kind=JobKind.PRINT, status=JobStatus.OPEN, user=user.username,
            device=info.name, device_label=info.label, filename=filename,
            file_path=str(path), file_size=size, document_pages=await self._count(path),
            **self._option_fields(opts),
        ))
        if preset_name is not None:
            self.create_print_preset(user, preset_name, info.name, opts, share_preset)
        if preview:
            return job
        return self._queue_print(job, opts.hold)

    async def _store_uploads(self, uploads: list[UploadFile], job_dir: Path,
                             page_mm: tuple[float, float]) -> tuple[Path, int, str]:
        """Store the upload(s); returns (file to print, total size, display name)."""
        budget = [self.settings.max_upload_mb * 1024 * 1024]
        first_name = Path(uploads[0].filename or "").name[:200]
        if len(uploads) == 1:
            path, size = await self._store_upload(uploads[0], job_dir, budget)
            if path.suffix == ".heic":
                jpeg = path.with_suffix(".jpg")
                await asyncio.to_thread(self._heic_to_jpeg, path, jpeg)
                path.unlink(missing_ok=True)
                path = jpeg
            return path, size, first_name
        parts, total = [], 0
        for index, upload in enumerate(uploads, start=1):
            path, size = await self._store_upload(upload, job_dir, budget, f"part-{index:02d}")
            kind = EXTENSION_TYPES.get(path.suffix)
            if kind not in ("pdf", *IMAGE_TYPES):
                raise ServiceError("Several files at once can only be PDFs and photos. Print "
                                   f"{Path(upload.filename).name} on its own.", 415)
            parts.append((path, kind))
            total += size
        out = job_dir / "input.pdf"
        try:
            await asyncio.to_thread(merge_to_pdf, parts, out, page_mm)
        except Exception as exc:  # noqa: BLE001 - a broken file is the user's error
            log.info("could not merge print files: %s", exc)
            raise ServiceError(f"Could not combine the files: {exc}", 415) from exc
        for path, _ in parts:
            for leftover in job_dir.glob(path.stem + ".*"):
                leftover.unlink(missing_ok=True)
        return out, total, f"{first_name} + {len(uploads) - 1} more"[:200]

    @staticmethod
    async def _count(path: Path) -> int | None:
        """Pages of a stored PDF or photo (None for Office and text files, or a PDF
        pypdf cannot read; CUPS then decides)."""
        kind = EXTENSION_TYPES.get(path.suffix)
        if kind not in ("pdf", *IMAGE_TYPES):
            return None
        try:
            return await asyncio.to_thread(count_pages, path, kind)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _heic_to_jpeg(src: Path, dst: Path) -> None:
        try:
            heic_to_jpeg(src, dst)
        except Exception as exc:  # noqa: BLE001
            raise ServiceError(f"Could not read the HEIC photo: {exc}", 415) from exc

    async def _store_upload(self, upload: UploadFile, job_dir: Path,
                            budget: list[int] | None = None,
                            stem: str = "input") -> tuple[Path, int]:
        """Store one upload; ``budget`` is the bytes left for all files of the job."""
        if budget is None:
            budget = [self.settings.max_upload_mb * 1024 * 1024]
        tmp = job_dir / f"{stem}.part"
        size = 0
        head = b""
        with tmp.open("wb") as fh:
            while chunk := await upload.read(1024 * 1024):
                if not head:
                    head = chunk[:4096]
                size += len(chunk)
                if size > budget[0]:
                    raise ServiceError(
                        f"Files are larger than {self.settings.max_upload_mb} MB", 413
                    )
                fh.write(chunk)
        budget[0] -= size
        if size == 0:
            raise ServiceError(f"{Path(upload.filename or 'The file').name} is empty")

        office_ext = detect_office(head, upload.filename or "")
        if office_ext:
            if not self.settings.office_enabled:
                raise ServiceError(
                    "Office documents need the Platen office image. Export to PDF and "
                    "upload that, or ask the admin to switch images.", 415)
            path = job_dir / f"{stem}{office_ext}"
        else:
            file_type = detect_type(head)
            if file_type == "heic" and not heic_supported():
                raise ServiceError("HEIC photos are not supported by this Platen build", 415)
            if file_type is None:
                allowed = ", ".join(self.accepted_upload_types)
                raise ServiceError(f"Unsupported file type. Allowed: {allowed}", 415)
            path = job_dir / f"{stem}{EXTENSIONS[file_type]}"
        tmp.replace(path)
        return path, size

    # --- print preview, hold and release, reprint ---------------------------

    def open_print(self, job_id: str, user: User) -> Job:
        job = self.get_job(job_id, user)
        if job.kind != JobKind.PRINT or job.status != JobStatus.OPEN:
            raise ServiceError("This print job is no longer waiting in the preview", 409)
        return job

    @staticmethod
    def print_file_type(job: Job) -> str | None:
        """pdf / jpeg / png / text, or None for a not yet converted Office file."""
        return EXTENSION_TYPES.get(Path(job.file_path or "").suffix)

    async def prepare_print(self, job: Job) -> Job:
        """Convert an Office file and count the pages, so the preview can show them."""
        async with self._prepare_locks[job.id]:
            job = self.db.get_job(job.id)
            src = Path(job.file_path)
            if self.print_file_type(job) is None:
                out = self.job_dir(job.id) / "converted.pdf"
                try:
                    await asyncio.to_thread(convert_office, self.settings, src, out,
                                            self.runner.transports.get("gotenberg"))
                except ConversionError as exc:
                    raise ServiceError(str(exc), 502) from exc
                job = self.db.update_job(job.id, file_path=str(out))
            if job.document_pages is None:
                kind = self.print_file_type(job)
                try:
                    total = await asyncio.to_thread(count_pages, Path(job.file_path), kind)
                except Exception as exc:  # noqa: BLE001 - damaged PDF
                    raise ServiceError(f"Cannot read the document: {exc}", 415) from exc
                if total:
                    job = self.db.update_job(job.id, document_pages=total)
            return job

    async def print_page_preview(self, job_id: str, user: User, page: int) -> Path:
        job = self.get_job(job_id, user)
        if job.kind != JobKind.PRINT or not job.file_path or job.files_purged:
            raise ServiceError("No preview for this job", 404)
        kind = self.print_file_type(job)
        if kind not in ("pdf", *IMAGE_TYPES):
            raise ServiceError("No preview for this file type", 404)
        if not 1 <= page <= (job.document_pages or 1):
            raise ServiceError("No such page", 404)
        out = self.job_dir(job.id) / "preview" / f"page-{page}.jpg"
        if not out.is_file():
            out.parent.mkdir(exist_ok=True)
            try:
                await asyncio.to_thread(render_page, Path(job.file_path), kind, page, out)
            except ValueError as exc:
                raise ServiceError(str(exc), 500) from exc
        return out

    async def submit_preview(self, job_id: str, user: User, printer: str,
                             options: PrintOptions, preset_name: str | None = None,
                             share_preset: bool = False) -> Job:
        """Print (or hold) a job from the preview page with the chosen settings."""
        job = self.open_print(job_id, user)
        info = await self.get_printer(printer, user)
        self._check_options(options, await self.printer_caps(info.name))
        if preset_name is not None:
            self.create_print_preset(user, preset_name, info.name, options, share_preset)
        job = self.db.update_job(job.id, device=info.name, device_label=info.label,
                                 **self._option_fields(options))
        return self._queue_print(job, options.hold)

    async def release_job(self, job_id: str, user: User) -> Job:
        job = self.get_job(job_id, user)
        if job.status != JobStatus.HELD:
            raise ServiceError("This job is not waiting for release", 409)
        owner = self.db.get_user_by_name(job.user) or user
        if not owner.may_use_printer(job.device):
            raise ServiceError("You may no longer print to this printer", 403)
        return self._queue_print(job, hold=False)

    async def reprint_job(self, job_id: str, user: User, printer: str | None = None,
                          options: PrintOptions | None = None, preview: bool = False) -> Job:
        """Print a finished job again from its stored file: as it was, or with
        other settings (``preview`` opens the preview page first)."""
        old, src = self.job_file(job_id, user)
        if old.kind != JobKind.PRINT:
            raise ServiceError("Only print jobs can be printed again")
        if old.status not in FINAL_STATUSES:
            raise ServiceError(f"This job is still {old.status}", 409)
        info = await self.get_printer(printer or old.device, user)
        try:
            quotas.check(self.db, user, 1, self.settings.quota_mode)
        except quotas.QuotaExceeded as exc:
            raise ServiceError(str(exc), 403) from exc
        opts = options or PrintOptions.from_job(old)
        self._check_options(opts, await self.printer_caps(info.name))
        job_id = new_id()
        job_dir = self.job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        dst = job_dir / src.name
        await asyncio.to_thread(shutil.copyfile, src, dst)
        job = self.db.add_job(Job(
            id=job_id, kind=JobKind.PRINT, status=JobStatus.OPEN, user=user.username,
            device=info.name, device_label=info.label, filename=old.filename,
            file_path=str(dst), file_size=dst.stat().st_size,
            document_pages=old.document_pages, reprint_of=old.id,
            **self._option_fields(opts),
        ))
        if preview:
            return job
        return self._queue_print(job, opts.hold)

    def held_jobs(self, user: User) -> list[Job]:
        return [j for j in self.db.list_jobs(JobKind.PRINT, JobStatus.HELD, 50,
                                             user=user.username)]

    def print_previews(self, user: User) -> list[Job]:
        return self.db.list_jobs(JobKind.PRINT, JobStatus.OPEN, 20, user=user.username)

    # --- print presets ------------------------------------------------------

    def list_print_presets(self, user: User) -> list[PrintPreset]:
        return self.db.list_presets(user.username, PrintPreset)

    def get_print_preset(self, preset_id: int, user: User) -> PrintPreset:
        preset = self.db.get_preset(preset_id, PrintPreset)
        if preset is None or not (preset.shared or preset.owner == user.username):
            raise ServiceError("Preset not found", 404)
        return preset

    def _check_preset_name(self, user: User, name: str, shared: bool, model) -> str:
        name = name.strip()
        if not name or len(name) > 60:
            raise ServiceError("Give the preset a name of up to 60 characters")
        if shared and not user.is_admin:
            raise ServiceError("Only admins can share presets", 403)
        owner = "" if shared else user.username
        if any(p.name.lower() == name.lower() and p.owner == owner
               for p in self.db.list_presets(user.username, model)):
            raise ServiceError(f"There is already a preset called {name}", 409)
        return name

    def create_print_preset(self, user: User, name: str, printer: str, opts: PrintOptions,
                            shared: bool = False) -> PrintPreset:
        name = self._check_preset_name(user, name, shared, PrintPreset)
        return self.db.add_preset(PrintPreset(
            owner="" if shared else user.username, name=name, printer=printer,
            copies=opts.copies, duplex=opts.duplex, color_mode=opts.color_mode or None,
            media=opts.media or None, orientation=opts.orientation or None,
            scaling=opts.scaling or None, number_up=opts.number_up,
            print_quality=opts.quality or None, hold=opts.hold,
        ))

    def delete_print_preset(self, preset_id: int, user: User) -> None:
        preset = self.get_print_preset(preset_id, user)
        if preset.shared and not user.is_admin:
            raise ServiceError("Only admins can delete shared presets", 403)
        self.db.delete_preset(preset.id, PrintPreset)

    # --- scanning -----------------------------------------------------------

    async def create_scan_session(self, user: User, device: str, dpi: int, mode: str,
                                  source: str | None = None, paper_size: str | None = None,
                                  preset_id: int | None = None) -> Job:
        scanner = await self.get_scanner(device)
        caps = await self.scanner_caps(device)
        if caps.resolutions and dpi not in caps.resolutions:
            raise ServiceError(f"Resolution {dpi} DPI is not supported by this scanner")
        if caps.modes and mode not in caps.modes:
            raise ServiceError(f"Mode {mode} is not supported by this scanner")
        source = source or caps.default_source()
        if source and caps.sources and source not in caps.sources:
            raise ServiceError(f"Source {source} is not available on this scanner")
        if paper_size and paper_size not in caps.paper_sizes():
            label = PAPER_SIZES[paper_size][0] if paper_size in PAPER_SIZES else paper_size
            raise ServiceError(f"Paper size {label} does not fit this scanner")
        job = self.db.add_job(Job(
            kind=JobKind.SCAN, status=JobStatus.OPEN, user=user.username, device=scanner.id,
            device_label=scanner.label, dpi=dpi, color_mode=mode, scan_source=source,
            paper_size=paper_size or None, preset_id=preset_id, started_at=utcnow(),
        ))
        self.job_dir(job.id).mkdir(parents=True, exist_ok=True)
        return job

    async def start_from_preset(self, user: User, preset_id: int,
                                device: str | None = None) -> Job:
        """Open a scan session with a preset's settings. Settings the scanner cannot do
        fall back to its defaults, so a preset survives a scanner change."""
        preset = self.get_preset(preset_id, user)
        scanners = await self.list_scanners()
        if not scanners:
            raise ServiceError("No scanners found", 404)
        ids = [x.id for x in scanners]
        chosen = next((d for d in (preset.device, device) if d and d in ids), ids[0])
        caps = await self.scanner_caps(chosen)
        dpi = preset.dpi if preset.dpi in caps.resolutions else caps.default_resolution()
        mode = preset.color_mode if preset.color_mode in caps.modes else caps.default_mode()
        source = preset.scan_source if preset.scan_source in caps.sources else None
        paper = preset.paper_size if preset.paper_size in caps.paper_sizes() else None
        return await self.create_scan_session(user, chosen, dpi, mode, source, paper,
                                              preset_id=preset.id)

    def open_scan(self, job_id: str, user: User) -> Job:
        job = self.get_job(job_id, user)
        if job.kind != JobKind.SCAN:
            raise ServiceError("Not a scan job", 400)
        if job.status != JobStatus.OPEN:
            raise ServiceError(f"Scan session is {job.status}", 409)
        return job

    def open_sessions(self, user: User) -> list[Job]:
        return self.db.list_jobs(JobKind.SCAN, JobStatus.OPEN, 10, user=user.username)

    async def _scan_options(self, job: Job) -> ScanOptions:
        width = height = None
        if job.paper_size:
            caps = await self.scanner_caps(job.device)
            width, height = caps.area(job.paper_size)
        return ScanOptions(job.dpi, job.color_mode, job.scan_source, width, height)

    async def _store_page(self, job: Job, image: Path, replace: ScanPage | None = None
                          ) -> ScanPage:
        """Thumbnail and blank check for a freshly scanned image, then save the page."""
        page_key = image.stem.removeprefix("page-")
        thumb = image.with_name(f"thumb-{page_key}.jpg")
        await asyncio.to_thread(imaging.thumbnail, imaging.PageImage(image), thumb)
        blank = await asyncio.to_thread(imaging.is_blank, image, job.dpi)
        if replace is not None:
            self._remove_page_files(replace)
            return self.db.update_page(replace.id, path=str(image), thumb_path=str(thumb),
                                       blank=blank, rotation=0, crop=None,
                                       created_at=utcnow())
        return self.db.add_page(job.id, str(image), str(thumb), blank=blank)

    @staticmethod
    def _remove_page_files(page: ScanPage) -> None:
        Path(page.path).unlink(missing_ok=True)
        Path(page.thumb_path).unlink(missing_ok=True)
        for preview in Path(page.path).parent.glob(f"preview-{page.id}-*.jpg"):
            preview.unlink(missing_ok=True)

    def _device_lock(self, job: Job) -> asyncio.Lock:
        lock = self.runner.device_lock(job.device)
        if lock.locked():
            raise ServiceError("The scanner is busy. Try again when the current scan finishes.",
                               409)
        return lock

    async def scan_page(self, job_id: str, user: User,
                        replace_page_id: str | None = None) -> ScanPage:
        """Scan one page (one sheet from a one-sided feeder)."""
        job = self.open_scan(job_id, user)
        if source_kind(job.scan_source) == "duplex":
            raise ServiceError("Two-sided scans read the whole feeder; use Scan from feeder",
                               409)
        old = None
        if replace_page_id:
            old = self.db.get_page(job_id, replace_page_id)
            if old is None:
                raise ServiceError("Page not found", 404)
        lock = self._device_lock(job)
        job_dir = self.job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        image = job_dir / f"page-{new_id()}.jpg"
        options = await self._scan_options(job)
        async with lock:
            try:
                await asyncio.to_thread(self.scanners.scan, job.device, options, image)
            except ScannerError as exc:
                raise ServiceError(f"Scan failed: {exc}", 502) from exc
        return await self._store_page(job, image, old)

    async def scan_feeder(self, job_id: str, user: User) -> list[ScanPage]:
        """Scan every sheet in the document feeder (one page on a flatbed)."""
        job = self.open_scan(job_id, user)
        if source_kind(job.scan_source) == "flatbed":
            return [await self.scan_page(job_id, user)]
        lock = self._device_lock(job)
        batch_dir = self.job_dir(job_id) / f"batch-{new_id()}"
        options = await self._scan_options(job)
        try:
            async with lock:
                try:
                    images = await asyncio.to_thread(self.scanners.scan_batch, job.device,
                                                     options, batch_dir)
                except ScannerError as exc:
                    raise ServiceError(f"Scan failed: {exc}", 502) from exc
            pages = []
            for image in images:
                target = self.job_dir(job_id) / f"page-{new_id()}.jpg"
                image.replace(target)
                pages.append(await self._store_page(job, target))
            return pages
        finally:
            shutil.rmtree(batch_dir, ignore_errors=True)

    def delete_page(self, job_id: str, page_id: str, user: User) -> None:
        self.open_scan(job_id, user)
        page = self._page(job_id, page_id)
        self._remove_page_files(page)
        self.db.delete_page(page.id)

    def _page(self, job_id: str, page_id: str) -> ScanPage:
        page = self.db.get_page(job_id, page_id)
        if page is None:
            raise ServiceError("Page not found", 404)
        return page

    async def _rethumb(self, page: ScanPage) -> None:
        await asyncio.to_thread(imaging.thumbnail, _page_image(page), Path(page.thumb_path))

    async def rotate_page(self, job_id: str, page_id: str, user: User,
                          degrees: int = 90) -> ScanPage:
        """Turn a page clockwise by ``degrees`` (a multiple of 90; negative turns left)."""
        self.open_scan(job_id, user)
        if degrees % 90:
            raise ServiceError("Pages rotate in steps of 90 degrees")
        page = self._page(job_id, page_id)
        crop = imaging.rotate_crop(page.crop_box, degrees % 360)
        page = self.db.update_page(page.id, rotation=(page.rotation + degrees) % 360,
                                   crop=_crop_text(crop))
        await self._rethumb(page)
        return page

    async def crop_page(self, job_id: str, page_id: str, user: User,
                        crop: imaging.Crop | None = None, auto: bool = False) -> ScanPage:
        """Set the crop box (fractions of the rotated page), fit it to the content
        (``auto``), or remove it (``crop`` None)."""
        job = self.open_scan(job_id, user)
        page = self._page(job_id, page_id)
        if auto:
            crop = await asyncio.to_thread(imaging.content_box, _page_image(page), job.dpi)
            if crop is None:
                raise ServiceError("Nothing to crop to: the page looks empty")
        elif crop is not None and not imaging.valid_crop(crop):
            raise ServiceError("The crop area is outside the page or too small")
        page = self.db.update_page(page.id, crop=_crop_text(crop))
        await self._rethumb(page)
        return page

    def move_page(self, job_id: str, page_id: str, user: User, offset: int) -> None:
        self.open_scan(job_id, user)
        ids = [p.id for p in self.db.list_pages(job_id)]
        if page_id not in ids:
            raise ServiceError("Page not found", 404)
        i = ids.index(page_id)
        j = min(max(i + offset, 0), len(ids) - 1)
        ids.insert(j, ids.pop(i))
        self.db.reorder_pages(job_id, ids)

    def reorder_pages(self, job_id: str, user: User, page_ids: list[str]) -> None:
        self.open_scan(job_id, user)
        try:
            self.db.reorder_pages(job_id, page_ids)
        except ValueError as exc:
            raise ServiceError("The new order must list every page exactly once") from exc

    def page_thumb(self, job_id: str, page_id: str, user: User) -> Path:
        self.get_job(job_id, user)
        page = self.db.get_page(job_id, page_id)
        if page is None or not Path(page.thumb_path).is_file():
            raise ServiceError("Page not found", 404)
        return Path(page.thumb_path)

    async def page_preview(self, job_id: str, page_id: str, user: User) -> Path:
        """A larger, rotated but uncropped view of the page for the crop tool."""
        self.open_scan(job_id, user)
        page = self._page(job_id, page_id)
        preview = Path(page.path).with_name(f"preview-{page.id}-{page.rotation}.jpg")
        if not preview.is_file():
            await asyncio.to_thread(imaging.thumbnail, _page_image(page), preview, 1000, False)
        return preview

    async def finish_scan(self, job_id: str, user: User,
                          deliveries: DeliveryRequest | None = None,
                          output: OutputRequest | None = None,
                          save_preset: str | None = None, share_preset: bool = False) -> Job:
        job = self.open_scan(job_id, user)
        output = output or OutputRequest()
        deliveries = deliveries or DeliveryRequest()
        pages = self.db.list_pages(job_id)
        if not pages:
            raise ServiceError("Scan at least one page first", 409)
        if output.format not in imaging.OUTPUT_FORMATS:
            raise ServiceError(f"Unknown output format {output.format}")
        if output.quality not in imaging.QUALITY_LEVELS:
            raise ServiceError("Quality must be one of: original, 60, 40")
        if output.skip_blank and all(p.blank for p in pages):
            raise ServiceError("Every page is blank. Turn off Skip blank pages to keep them.",
                               409)
        if deliveries.paperless is not None and output.format != "pdf":
            raise ServiceError("Paperless needs a PDF. Choose PDF as the output format.")
        rows = self._delivery_rows(job_id, user, deliveries)
        if save_preset is not None:
            self.create_preset(user, save_preset, job, output, deliveries, share_preset)
        for row in rows:
            self.db.add_delivery(row)
        job = self.db.update_job(job_id, status=JobStatus.QUEUED, output_format=output.format,
                                 quality=output.quality, skip_blank=output.skip_blank)
        self.runner.submit(job.id)
        return job

    # --- scan presets -------------------------------------------------------

    def list_presets(self, user: User) -> list[ScanPreset]:
        return self.db.list_presets(user.username)

    def get_preset(self, preset_id: int, user: User) -> ScanPreset:
        preset = self.db.get_preset(preset_id)
        if preset is None or not (preset.shared or preset.owner == user.username):
            raise ServiceError("Preset not found", 404)
        return preset

    def create_preset(self, user: User, name: str, job: Job, output: OutputRequest,
                      deliveries: DeliveryRequest, shared: bool = False) -> ScanPreset:
        name = self._check_preset_name(user, name, shared, ScanPreset)
        owner = "" if shared else user.username
        paperless = ""
        if deliveries.paperless is not None:
            p = deliveries.paperless
            paperless = json.dumps({"title": p.title, "tags": p.tags,
                                    "correspondent": p.correspondent,
                                    "document_type": p.document_type})
        return self.db.add_preset(ScanPreset(
            owner=owner, name=name, device=job.device, dpi=job.dpi, color_mode=job.color_mode,
            scan_source=job.scan_source, paper_size=job.paper_size,
            output_format=output.format, quality=output.quality,
            skip_blank=output.skip_blank, email=deliveries.email or "", paperless=paperless,
        ))

    def delete_preset(self, preset_id: int, user: User) -> None:
        preset = self.get_preset(preset_id, user)
        if preset.shared and not user.is_admin:
            raise ServiceError("Only admins can delete shared presets", 403)
        self.db.delete_preset(preset.id)

    # --- statistics and supplies --------------------------------------------

    def stats(self, viewer: User, range_key: str, user_filter: str | None = None):
        """Dashboard statistics. Regular users only ever see their own numbers."""
        from . import stats

        key, start, end = stats.resolve_range(range_key)
        owner = user_filter if viewer.is_admin else viewer.username
        jobs = self.db.jobs_between(start.astimezone(timezone.utc),
                                    end.astimezone(timezone.utc), owner or None)
        return stats.compute(jobs, key, start, end)

    def supply_history(self, days: int = 90) -> list[dict]:
        from . import stats

        return stats.supply_history(self.db.supply_samples_since(utcnow() - timedelta(days=days)))

    def latest_supplies(self) -> dict[str, list[SupplySample]]:
        out: dict[str, list[SupplySample]] = {}
        for sample in self.db.latest_supply_samples():
            out.setdefault(sample.printer, []).append(sample)
        return out

    async def sample_supplies(self) -> int:
        """Record the current toner/ink level of every printer."""
        rows = []
        for printer in await self.list_printers():
            try:
                markers = await asyncio.to_thread(self.printers.supply_levels, printer.name)
            except Exception as exc:  # noqa: BLE001 - a missing printer is not fatal
                log.info("supply levels for %s unavailable: %s", printer.name, exc)
                continue
            rows += [SupplySample(printer=printer.name, marker=m.name, color=m.color,
                                  level=m.level) for m in markers]
        await asyncio.to_thread(self.db.add_supply_samples, rows)
        return len(rows)

    def quota_status(self, user: User) -> quotas.QuotaStatus:
        return quotas.status(self.db, user)

    # --- deliveries ---------------------------------------------------------

    def _delivery_rows(self, job_id: str, user: User, req: DeliveryRequest) -> list[Delivery]:
        rows = []
        if req.email:
            if not self.settings.email_enabled:
                raise ServiceError("Email is not configured on this server")
            try:
                address = validate_email(req.email)
            except UserError as exc:
                raise ServiceError(exc.message) from exc
            rows.append(Delivery(job_id=job_id, kind=DeliveryKind.EMAIL, target=address))
        if req.paperless is not None:
            if not self.settings.paperless_enabled:
                raise ServiceError("Paperless is not configured on this server")
            if not (user.paperless_token or self.settings.paperless_token):
                raise ServiceError("Add your Paperless API token on the Account page first")
            p = req.paperless
            options = {"title": p.title.strip()[:128], "tags": p.tags,
                       "correspondent": p.correspondent, "document_type": p.document_type}
            rows.append(Delivery(job_id=job_id, kind=DeliveryKind.PAPERLESS,
                                 target=self.settings.paperless_url,
                                 options=json.dumps(options)))
        return rows

    def list_deliveries(self, job_id: str, user: User) -> list[Delivery]:
        self.get_job(job_id, user)
        return self.db.list_deliveries(job_id)

    async def retry_delivery(self, job_id: str, delivery_id: str, user: User) -> Delivery:
        job = self.get_job(job_id, user)
        delivery = self.db.get_delivery(delivery_id)
        if delivery is None or delivery.job_id != job_id:
            raise ServiceError("Delivery not found", 404)
        if delivery.status != DeliveryStatus.FAILED:
            raise ServiceError(f"Delivery is {delivery.status}, only failed ones can be retried",
                               409)
        if job.status != JobStatus.DONE:
            raise ServiceError("The scan has not finished", 409)
        delivery = self.db.update_delivery(delivery_id, status=DeliveryStatus.PENDING,
                                           error=None)
        self.runner.spawn(deliver(self.runner.context(job_id), delivery_id),
                          name=f"delivery-{delivery_id}")
        return delivery

    async def paperless_metadata(self, user: User) -> dict:
        """Tags, correspondents and document types for the scan form (cached)."""
        if not self.settings.paperless_enabled:
            raise ServiceError("Paperless is not configured on this server", 404)
        token = user.paperless_token or self.settings.paperless_token
        if not token:
            raise ServiceError("Add your Paperless API token on the Account page first", 400)
        cached = self._paperless_cache.get(token)
        if cached and time.monotonic() - cached[0] < PAPERLESS_CACHE_SECONDS:
            return cached[1]

        def fetch() -> dict:
            with PaperlessClient(self.settings.paperless_url, token,
                                 transport=self.runner.transports.get("paperless")) as client:
                return client.metadata()

        try:
            data = await asyncio.to_thread(fetch)
        except PaperlessError as exc:
            raise ServiceError(str(exc), 502) from exc
        self._paperless_cache[token] = (time.monotonic(), data)
        return data
