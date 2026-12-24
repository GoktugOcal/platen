"""Server-rendered UI (Jinja2 + HTMX)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import __version__
from ..auth import COOKIE_NAME, set_session_cookie
from ..devices import PAPER_SIZES, media_label, source_kind, source_label
from ..icons import icon
from ..imaging import OUTPUT_FORMATS, QUALITY_LEVELS
from ..models import ACTIVE_STATUSES, DeliveryStatus, JobKind, JobStatus, Role, User
from ..services import (
    COLOR_OPTIONS,
    DUPLEX_OPTIONS,
    ORIENTATION_OPTIONS,
    PREVIEW_PAGES,
    QUALITY_OPTIONS,
    SCALING_OPTIONS,
    DeliveryRequest,
    OutputRequest,
    PaperlessRequest,
    PrintOptions,
    ServiceError,
    Services,
)
from ..users import UserError

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).resolve().parent.parent / "templates")


def _localtime(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _shorttime(value: datetime | None) -> str:
    """Compact timestamp for tables: '23 Nov 19:27' (year added when not this year)."""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    local = value.astimezone()
    fmt = "%-d %b %H:%M" if local.year == datetime.now().year else "%-d %b %Y %H:%M"
    return local.strftime(fmt)


def _filesize(value: int | None) -> str:
    if value is None:
        return ""
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""


templates.env.filters["localtime"] = _localtime
templates.env.filters["filesize"] = _filesize
templates.env.filters["shorttime"] = _shorttime
templates.env.globals.update(
    icon=icon, app_version=__version__,
    DUPLEX_OPTIONS=DUPLEX_OPTIONS, COLOR_OPTIONS=COLOR_OPTIONS, JobStatus=JobStatus,
    ACTIVE_STATUSES=ACTIVE_STATUSES, DeliveryStatus=DeliveryStatus,
    PAPER_SIZES=PAPER_SIZES, OUTPUT_FORMATS=OUTPUT_FORMATS, QUALITY_LEVELS=QUALITY_LEVELS,
    source_kind=source_kind, source_label=source_label, media_label=media_label,
    ORIENTATION_OPTIONS=ORIENTATION_OPTIONS, SCALING_OPTIONS=SCALING_OPTIONS,
    QUALITY_OPTIONS=QUALITY_OPTIONS,
)


def svc(request: Request) -> Services:
    return request.app.state.services


def current_user(request: Request) -> User:
    return request.state.user


def require_admin(request: Request) -> User:
    user = current_user(request)
    if not user.is_admin:
        raise ServiceError("Only admins can do this", 403)
    return user


def render(request: Request, name: str, status_code: int = 200, **context) -> HTMLResponse:
    settings = request.app.state.settings
    context.setdefault("user", getattr(request.state, "user", None))
    context.setdefault("features", {
        "email": settings.email_enabled, "paperless": settings.paperless_enabled,
        "office": settings.office_enabled,
    })
    context.setdefault("hold_hours", settings.hold_hours)
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def render_error(request: Request, message: str, status_code: int) -> HTMLResponse:
    return render(request, "error.html", status_code=status_code, message=message)


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# --- print -----------------------------------------------------------------

@router.get("/")
async def index():
    return redirect("/print")


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _print_values(form) -> dict:
    """The print settings in a submitted (or HTMX-included) form, for re-rendering."""
    return {
        "copies": _int(form.get("copies"), 1), "page_range": str(form.get("page_range", "")),
        "duplex": str(form.get("duplex", "one-sided")),
        "color_mode": str(form.get("color_mode", "")), "media": str(form.get("media", "")),
        "orientation": str(form.get("orientation", "")),
        "scaling": str(form.get("scaling", "")), "number_up": _int(form.get("number_up"), 1),
        "quality": str(form.get("quality", "")), "hold": bool(form.get("hold")),
    }


def _values_from(opts: PrintOptions) -> dict:
    return {"copies": opts.copies, "page_range": opts.page_range, "duplex": opts.duplex,
            "color_mode": opts.color_mode, "media": opts.media,
            "orientation": opts.orientation, "scaling": opts.scaling,
            "number_up": opts.number_up, "quality": opts.quality, "hold": opts.hold}


def _options(values: dict) -> PrintOptions:
    return PrintOptions(**values)


async def _printer_and_caps(s: Services, printers, selected: str | None):
    printer = next((p for p in printers if p.name == selected), printers[0] if printers else None)
    return printer, (await s.printer_caps(printer.name) if printer else None)


async def _print_page(request: Request, status_code: int = 200, selected: str | None = None,
                      values: dict | None = None, error: str | None = None) -> HTMLResponse:
    s, user = svc(request), current_user(request)
    printers = await s.list_printers(user)
    printer, caps = await _printer_and_caps(s, printers, selected)
    return render(request, "print.html", status_code=status_code,
                  quota=s.quota_status(user), printers=printers, printer=printer, caps=caps,
                  values=values or _values_from(PrintOptions()),
                  presets=s.list_print_presets(user), held=s.held_jobs(user),
                  previews=s.print_previews(user),
                  recent=s.list_jobs(user, kind=JobKind.PRINT, limit=5),
                  accept=",".join(s.accepted_upload_types), error=error)


@router.get("/print")
async def print_page(request: Request, printer: str | None = None, preset: int | None = None):
    values = None
    if preset is not None:
        p = svc(request).get_print_preset(preset, current_user(request))
        values = _values_from(PrintOptions.from_preset(p))
        printer = printer or p.printer or None
    return await _print_page(request, selected=printer, values=values)


@router.post("/print")
async def print_submit(request: Request):
    form = await request.form()
    values = _print_values(form)
    printer = str(form.get("printer", ""))
    preset_name = str(form.get("preset_name", "")) if form.get("save_preset") else None
    try:
        job = await svc(request).create_print_job(
            current_user(request), form.getlist("file"), printer, _options(values),
            preview=form.get("action") == "preview", preset_name=preset_name,
            share_preset=bool(form.get("share_preset")))
    except ServiceError as exc:
        return await _print_page(request, exc.status_code, printer, values, exc.message)
    if job.status == JobStatus.OPEN:
        return redirect(f"/print/{job.id}")
    return redirect(f"/jobs/{job.id}")


@router.get("/print/options")
async def print_options_fragment(request: Request, printer: str = ""):
    """The settings that depend on the printer, re-drawn when another one is picked."""
    s, user = svc(request), current_user(request)
    info = await s.get_printer(printer, user)
    return render(request, "_print_options.html", caps=await s.printer_caps(info.name),
                  values=_print_values(request.query_params))


@router.post("/print/presets/{preset_id}/delete")
async def print_preset_delete(request: Request, preset_id: int):
    svc(request).delete_print_preset(preset_id, current_user(request))
    return redirect("/print")


async def _preview_page(request: Request, job_id: str, status_code: int = 200,
                        values: dict | None = None, selected: str | None = None,
                        error: str | None = None) -> HTMLResponse:
    s, user = svc(request), current_user(request)
    job = s.open_print(job_id, user)
    try:
        job = await s.prepare_print(job)
    except ServiceError as exc:
        error = error or exc.message
    printers = await s.list_printers(user)
    printer, caps = await _printer_and_caps(s, printers, selected or job.device)
    kind = s.print_file_type(job)
    return render(request, "print_preview.html", status_code=status_code, job=job,
                  printers=printers, printer=printer, caps=caps,
                  values=values or _values_from(PrintOptions.from_job(job)),
                  previewable=kind in ("pdf", "jpeg", "png"), file_kind=kind, error=error,
                  shown=min(job.document_pages or 1, PREVIEW_PAGES))


@router.get("/print/{job_id}")
async def print_preview(request: Request, job_id: str):
    job = svc(request).get_job(job_id, current_user(request))
    if job.kind != JobKind.PRINT or job.status != JobStatus.OPEN:
        return redirect(f"/jobs/{job_id}")
    return await _preview_page(request, job_id)


@router.get("/print/{job_id}/pages/{page}")
async def print_page_thumb(request: Request, job_id: str, page: int):
    path = await svc(request).print_page_preview(job_id, current_user(request), page)
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=3600"})


@router.post("/print/{job_id}/submit")
async def print_preview_submit(request: Request, job_id: str):
    form = await request.form()
    values = _print_values(form)
    printer = str(form.get("printer", ""))
    preset_name = str(form.get("preset_name", "")) if form.get("save_preset") else None
    try:
        await svc(request).submit_preview(job_id, current_user(request), printer,
                                          _options(values), preset_name,
                                          bool(form.get("share_preset")))
    except ServiceError as exc:
        if exc.status_code == 409:
            raise
        return await _preview_page(request, job_id, exc.status_code, values, printer,
                                   exc.message)
    return redirect(f"/jobs/{job_id}")


@router.post("/print/{job_id}/discard")
async def print_preview_discard(request: Request, job_id: str):
    s, user = svc(request), current_user(request)
    s.open_print(job_id, user)
    await s.cancel_job(job_id, user)
    return redirect("/print")


# --- scan ------------------------------------------------------------------

@router.get("/scan")
async def scan_page(request: Request, device: str | None = None, refresh: bool = False):
    s, user = svc(request), current_user(request)
    scanners = await s.list_scanners(refresh=refresh)
    selected = next((x for x in scanners if x.id == device), scanners[0] if scanners else None)
    caps, error = None, None
    if selected:
        try:
            caps = await s.scanner_caps(selected.id)
        except ServiceError as exc:
            error = exc.message
    return render(request, "scan.html", scanners=scanners, selected=selected, caps=caps,
                  error=error, sessions=s.open_sessions(user), presets=s.list_presets(user))


@router.post("/scan")
async def scan_start(request: Request, device: str = Form(...), dpi: int = Form(...),
                     mode: str = Form(...), source: str = Form(""),
                     paper_size: str = Form("")):
    job = await svc(request).create_scan_session(current_user(request), device, dpi, mode,
                                                 source or None, paper_size or None)
    return redirect(f"/scan/{job.id}")


@router.post("/scan/presets/{preset_id}/start")
async def scan_preset_start(request: Request, preset_id: int, device: str = Form("")):
    job = await svc(request).start_from_preset(current_user(request), preset_id,
                                               device or None)
    return redirect(f"/scan/{job.id}")


@router.post("/scan/presets/{preset_id}/delete")
async def scan_preset_delete(request: Request, preset_id: int):
    svc(request).delete_preset(preset_id, current_user(request))
    return redirect("/scan")


def _finish_defaults(s: Services, job, user: User) -> dict:
    """Finish-form values: from the session's preset, else the plain defaults."""
    values = {"format": "pdf", "quality": None, "skip_blank": False,
              "email": False, "email_to": user.email, "paperless": False}
    preset = s.db.get_preset(job.preset_id) if job.preset_id else None
    if preset is not None:
        values.update(format=preset.output_format, quality=preset.quality,
                      skip_blank=preset.skip_blank, email=bool(preset.email),
                      email_to=preset.email or user.email, paperless=bool(preset.paperless))
    return values


def _session_page(request: Request, job_id: str, status_code: int = 200,
                  error: str | None = None) -> HTMLResponse:
    s, user = svc(request), current_user(request)
    job = s.get_job(job_id, user)
    return render(request, "scan_session.html", status_code=status_code, job=job,
                  pages=s.db.list_pages(job_id), error=error,
                  finish=_finish_defaults(s, job, user),
                  preset=s.db.get_preset(job.preset_id) if job.preset_id else None,
                  paperless_ready=bool(user.paperless_token
                                       or request.app.state.settings.paperless_token))


@router.get("/scan/{job_id}")
async def scan_session(request: Request, job_id: str):
    job = svc(request).get_job(job_id, current_user(request))
    if job.kind != JobKind.SCAN:
        raise ServiceError("Not a scan job", 404)
    if job.status != JobStatus.OPEN:
        return redirect(f"/jobs/{job_id}")
    return _session_page(request, job_id)


async def _pages_fragment(request: Request, job_id: str, action) -> HTMLResponse:
    s, user = svc(request), current_user(request)
    error = None
    try:
        result = action()
        if asyncio.iscoroutine(result):
            await result
    except ServiceError as exc:
        error = exc.message
    return render(request, "_scan_pages.html", job=s.get_job(job_id, user),
                  pages=s.db.list_pages(job_id), error=error)


@router.post("/scan/{job_id}/pages")
async def scan_add_page(request: Request, job_id: str):
    user = current_user(request)
    return await _pages_fragment(request, job_id,
                                 lambda: svc(request).scan_page(job_id, user))


@router.post("/scan/{job_id}/feeder")
async def scan_feeder(request: Request, job_id: str):
    user = current_user(request)
    return await _pages_fragment(request, job_id,
                                 lambda: svc(request).scan_feeder(job_id, user))


@router.post("/scan/{job_id}/pages/order")
async def scan_order_pages(request: Request, job_id: str):
    form = await request.form()
    ids = [str(v) for v in form.getlist("page")]
    user = current_user(request)
    return await _pages_fragment(request, job_id,
                                 lambda: svc(request).reorder_pages(job_id, user, ids))


@router.post("/scan/{job_id}/pages/{page_id}/rescan")
async def scan_rescan_page(request: Request, job_id: str, page_id: str):
    user = current_user(request)
    return await _pages_fragment(
        request, job_id, lambda: svc(request).scan_page(job_id, user, replace_page_id=page_id)
    )


@router.post("/scan/{job_id}/pages/{page_id}/delete")
async def scan_delete_page(request: Request, job_id: str, page_id: str):
    user = current_user(request)
    return await _pages_fragment(request, job_id,
                                 lambda: svc(request).delete_page(job_id, page_id, user))


@router.post("/scan/{job_id}/pages/{page_id}/rotate")
async def scan_rotate_page(request: Request, job_id: str, page_id: str,
                           degrees: int = Form(90)):
    user = current_user(request)
    return await _pages_fragment(
        request, job_id, lambda: svc(request).rotate_page(job_id, page_id, user, degrees))


@router.post("/scan/{job_id}/pages/{page_id}/move")
async def scan_move_page(request: Request, job_id: str, page_id: str, offset: int = Form(...)):
    user = current_user(request)
    return await _pages_fragment(
        request, job_id, lambda: svc(request).move_page(job_id, page_id, user, offset))


@router.get("/scan/{job_id}/pages/{page_id}/thumb")
async def scan_thumb(request: Request, job_id: str, page_id: str):
    path = svc(request).page_thumb(job_id, page_id, current_user(request))
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=3600"})


@router.get("/scan/{job_id}/pages/{page_id}/preview")
async def scan_preview(request: Request, job_id: str, page_id: str):
    path = await svc(request).page_preview(job_id, page_id, current_user(request))
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=3600"})


def _crop_page(request: Request, job_id: str, page_id: str, status_code: int = 200,
               error: str | None = None) -> HTMLResponse:
    s, user = svc(request), current_user(request)
    job = s.open_scan(job_id, user)
    pages = s.db.list_pages(job_id)
    page = next((p for p in pages if p.id == page_id), None)
    if page is None:
        raise ServiceError("Page not found", 404)
    return render(request, "scan_crop.html", status_code=status_code, job=job, page=page,
                  number=pages.index(page) + 1, crop=page.crop_box or (0, 0, 1, 1),
                  error=error)


@router.get("/scan/{job_id}/pages/{page_id}/crop")
async def scan_crop_form(request: Request, job_id: str, page_id: str):
    return _crop_page(request, job_id, page_id)


@router.post("/scan/{job_id}/pages/{page_id}/crop")
async def scan_crop(request: Request, job_id: str, page_id: str):
    form = await request.form()
    action = form.get("action", "apply")
    s, user = svc(request), current_user(request)
    try:
        if action == "auto":
            await s.crop_page(job_id, page_id, user, auto=True)
            return redirect(f"/scan/{job_id}/pages/{page_id}/crop")
        if action == "reset":
            await s.crop_page(job_id, page_id, user, None)
        else:
            try:
                box = tuple(float(form.get(k, "")) for k in ("left", "top", "right", "bottom"))
            except ValueError:
                raise ServiceError("Draw the area to keep on the page first") from None
            full = box == (0.0, 0.0, 1.0, 1.0)
            await s.crop_page(job_id, page_id, user, None if full else box)
    except ServiceError as exc:
        return _crop_page(request, job_id, page_id, exc.status_code, exc.message)
    return redirect(f"/scan/{job_id}")


@router.get("/scan/{job_id}/paperless-fields")
async def scan_paperless_fields(request: Request, job_id: str):
    """Lazy-loaded so a slow Paperless never delays the scan page."""
    s, user = svc(request), current_user(request)
    job = s.get_job(job_id, user)
    try:
        meta, error = await s.paperless_metadata(user), None
    except ServiceError as exc:
        meta, error = None, exc.message
    chosen = {}
    preset = s.db.get_preset(job.preset_id) if job.preset_id else None
    if preset is not None and preset.paperless:
        chosen = json.loads(preset.paperless)
    return render(request, "_paperless_fields.html", meta=meta, error=error, chosen=chosen)


def _int_or_none(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


@router.post("/scan/{job_id}/finish")
async def scan_finish(request: Request, job_id: str):
    form = await request.form()
    req = DeliveryRequest()
    if form.get("deliver_email"):
        req.email = str(form.get("email", "")).strip()
        if not req.email:
            return _session_page(request, job_id, 400, "Enter an email address")
    if form.get("deliver_paperless"):
        req.paperless = PaperlessRequest(
            title=str(form.get("pl_title", "")),
            tags=[t for t in (_int_or_none(v) for v in form.getlist("pl_tags")) if t],
            correspondent=_int_or_none(form.get("pl_correspondent")),
            document_type=_int_or_none(form.get("pl_document_type")),
        )
    output = OutputRequest(format=str(form.get("format", "pdf")),
                           quality=_int_or_none(form.get("quality")),
                           skip_blank=bool(form.get("skip_blank")))
    preset_name = str(form.get("preset_name", "")) if form.get("save_preset") else None
    try:
        await svc(request).finish_scan(job_id, current_user(request), req, output,
                                       preset_name, bool(form.get("share_preset")))
    except ServiceError as exc:
        return _session_page(request, job_id, exc.status_code, exc.message)
    return redirect(f"/jobs/{job_id}")


@router.post("/scan/{job_id}/discard")
async def scan_discard(request: Request, job_id: str):
    await svc(request).cancel_job(job_id, current_user(request))
    return redirect("/scan")


# --- jobs ------------------------------------------------------------------

@router.get("/jobs")
async def jobs_page(request: Request, kind: str = "", status: str = ""):
    jobs = svc(request).list_jobs(current_user(request), kind or None, status or None)
    query = urlencode({k: v for k, v in {"kind": kind, "status": status}.items() if v})
    polling = any(j.status in ACTIVE_STATUSES and j.status not in (JobStatus.OPEN, JobStatus.HELD)
                  for j in jobs)
    return render(request, "jobs.html", jobs=jobs, kind=kind, status=status, query=query,
                  polling=polling, statuses=[s.value for s in JobStatus])


@router.get("/jobs/{job_id}")
async def job_page(request: Request, job_id: str):
    s, user = svc(request), current_user(request)
    job = s.get_job(job_id, user)
    if job.kind == JobKind.PRINT and job.status == JobStatus.OPEN:
        return redirect(f"/print/{job_id}")
    deliveries = s.list_deliveries(job_id, user)
    has_file = (not job.files_purged and bool(job.file_path)
                and Path(job.file_path).is_file())
    previewable = (has_file and job.kind == JobKind.PRINT
                   and s.print_file_type(job) in ("pdf", "jpeg", "png"))
    return render(request, "job.html", job=job, deliveries=deliveries, has_file=has_file,
                  previewable=previewable, thumbs=min(job.document_pages or 1, 6))


@router.post("/jobs/{job_id}/cancel")
async def job_cancel(request: Request, job_id: str, next: str = Form("")):
    await svc(request).cancel_job(job_id, current_user(request))
    return redirect(_safe_next(next) if next else f"/jobs/{job_id}")


@router.post("/jobs/{job_id}/release")
async def job_release(request: Request, job_id: str, next: str = Form("")):
    await svc(request).release_job(job_id, current_user(request))
    return redirect(_safe_next(next) if next else f"/jobs/{job_id}")


@router.post("/jobs/{job_id}/reprint")
async def job_reprint(request: Request, job_id: str):
    job = await svc(request).reprint_job(job_id, current_user(request), preview=True)
    return redirect(f"/print/{job.id}")


@router.post("/jobs/{job_id}/deliveries/{delivery_id}/retry")
async def delivery_retry(request: Request, job_id: str, delivery_id: str):
    await svc(request).retry_delivery(job_id, delivery_id, current_user(request))
    return redirect(f"/jobs/{job_id}")


@router.get("/jobs/{job_id}/file")
async def job_file(request: Request, job_id: str):
    job, path = svc(request).job_file(job_id, current_user(request))
    return FileResponse(path, filename=job.filename or path.name)


# --- devices ---------------------------------------------------------------

@router.get("/devices")
async def devices_page(request: Request):
    s = svc(request)
    printers, scanners = await asyncio.gather(s.list_printers(), s.list_scanners())
    return render(request, "devices.html", printers=printers, scanners=scanners,
                  messages=s.device_messages, supplies=s.latest_supplies(),
                  origin=s.device_origin, scanner_source=s.scanner_source,
                  last_discovery=s.last_discovery,
                  discovery_enabled=s.settings.discover_printers or s.settings.scanner_discovery,
                  discovery_interval=s.settings.discovery_interval)


# --- statistics ------------------------------------------------------------

@router.get("/stats")
async def stats_page(request: Request, range: str = "30d", user: str = ""):
    from ..stats import RANGE_LABELS

    s, viewer = svc(request), current_user(request)
    st = s.stats(viewer, range, user or None)
    days = max((st.end - st.start).days + 1, 30)
    chart_data = {
        "unit": st.unit,
        "series": st.series,
        "supplies": s.supply_history(days) if not user else [],
    }
    usernames = [u.username for u in s.db.list_users()] if viewer.is_admin else []
    quota_rows = []
    if viewer.is_admin and not user:
        quota_rows = [(u, s.quota_status(u)) for u in s.db.list_users() if u.quota_pages > 0]
    return render(request, "stats.html", st=st, range_key=st.range_key,
                  range_labels=RANGE_LABELS, selected_user=user, usernames=usernames,
                  chart_data=chart_data, quota_rows=quota_rows,
                  my_quota=s.quota_status(viewer))


@router.post("/devices/refresh")
async def devices_refresh(request: Request):
    require_admin(request)
    s = svc(request)
    await s.sync_devices()
    await s.list_scanners(refresh=True)
    return redirect("/devices")


# --- login, logout, first-run setup ----------------------------------------

def _safe_next(target: str | None) -> str:
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return "/"


@router.get("/login")
async def login_page(request: Request, next: str = "/"):
    return render(request, "login.html", next=_safe_next(next), error=None, username="")


@router.post("/login")
async def login_submit(request: Request, username: str = Form(""), password: str = Form(""),
                       next: str = Form("/")):
    state = request.app.state
    keys = (f"ip:{request.client.host if request.client else '?'}",
            f"user:{username.strip().lower()}")
    delay = state.login_throttle.delay(*keys)
    if delay:
        await asyncio.sleep(delay)
    user = await asyncio.to_thread(state.users.authenticate, username, password)
    if user is None:
        state.login_throttle.failed(*keys)
        await asyncio.sleep(0.5)
        return render(request, "login.html", status_code=401, next=_safe_next(next),
                      error="Wrong username or password", username=username)
    state.login_throttle.succeeded(*keys)
    response = redirect(_safe_next(next))
    set_session_cookie(response, request, state.sessions, user)
    return response


@router.post("/logout")
async def logout():
    response = redirect("/login")
    response.delete_cookie(COOKIE_NAME)
    return response


@router.get("/setup")
async def setup_page(request: Request):
    return render(request, "setup.html", error=None, form={})


@router.post("/setup")
async def setup_submit(request: Request, username: str = Form(""), password: str = Form(""),
                       password2: str = Form(""), email: str = Form("")):
    users = request.app.state.users
    form = {"username": username, "email": email}
    if not users.needs_setup:
        return redirect("/login")
    try:
        if password != password2:
            raise UserError("The passwords do not match")
        user = await asyncio.to_thread(users.create, username, password, Role.ADMIN, email)
    except UserError as exc:
        return render(request, "setup.html", status_code=exc.status_code, error=exc.message,
                      form=form)
    response = redirect("/")
    set_session_cookie(response, request, request.app.state.sessions, user)
    return response
