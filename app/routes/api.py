"""JSON API. Same operations as the UI.

Authenticate with the session cookie or ``Authorization: Bearer <api token>``
(create a token on the Account page).
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import asdict

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..models import Delivery, Job, PrintPreset, Role, ScanPage, ScanPreset, User
from ..services import (
    DeliveryRequest,
    OutputRequest,
    PaperlessRequest,
    PrintOptions,
    ServiceError,
    Services,
)

router = APIRouter(prefix="/api", tags=["api"])


def _svc(request: Request) -> Services:
    return request.app.state.services


def _user(request: Request) -> User:
    return request.state.user


def _admin(request: Request) -> User:
    user = _user(request)
    if not user.is_admin:
        raise ServiceError("Only admins can do this", 403)
    return user


def job_out(job: Job) -> dict:
    data = job.model_dump(mode="json", exclude={"file_path"})
    data["has_file"] = bool(job.file_path) and not job.files_purged
    return data


def page_out(job_id: str, page: ScanPage) -> dict:
    return {
        "id": page.id,
        "position": page.position,
        "created_at": page.created_at.isoformat(),
        "rotation": page.rotation,
        "crop": list(page.crop_box) if page.crop_box else None,
        "blank": page.blank,
        "thumbnail_url": f"/scan/{job_id}/pages/{page.id}/thumb?v={page.version}",
    }


def preset_out(preset: ScanPreset) -> dict:
    data = preset.model_dump(mode="json", exclude={"paperless"})
    data["shared"] = preset.shared
    data["paperless"] = json.loads(preset.paperless) if preset.paperless else None
    return data


def print_preset_out(preset: PrintPreset) -> dict:
    data = preset.model_dump(mode="json")
    data["shared"] = preset.shared
    return data


def user_out(user: User) -> dict:
    return {
        "id": user.id, "username": user.username, "role": user.role, "email": user.email,
        "active": user.active, "allowed_printers": user.printer_list,
        "has_api_token": bool(user.api_token_hash),
        "has_paperless_token": bool(user.paperless_token),
        "quota_pages": user.quota_pages, "quota_period": user.quota_period,
        "created_at": user.created_at.isoformat(),
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
    }


def delivery_out(d: Delivery) -> dict:
    return d.model_dump(mode="json")


# --- me / users ----------------------------------------------------------------

@router.get("/me")
async def me(request: Request):
    user = _user(request)
    qs = _svc(request).quota_status(user)
    return {**user_out(user), "quota": {
        "limit": qs.limit, "period": qs.period, "used": qs.used, "remaining": qs.remaining}}


class UserCreate(BaseModel):
    username: str
    password: str
    role: str = Role.USER
    email: str = ""
    allowed_printers: list[str] = Field(default_factory=list)
    quota_pages: int = 0
    quota_period: str = "month"


class UserUpdate(BaseModel):
    role: str | None = None
    email: str | None = None
    active: bool | None = None
    allowed_printers: list[str] | None = None
    password: str | None = None
    quota_pages: int | None = None
    quota_period: str | None = None


@router.get("/users")
async def users(request: Request):
    _admin(request)
    return [user_out(u) for u in request.app.state.db.list_users()]


@router.post("/users", status_code=201)
async def create_user(request: Request, body: UserCreate):
    _admin(request)
    user = await asyncio.to_thread(
        request.app.state.users.create, body.username, body.password, body.role, body.email,
        ",".join(body.allowed_printers), body.quota_pages, body.quota_period,
    )
    return user_out(user)


@router.patch("/users/{user_id}")
async def update_user(request: Request, user_id: int, body: UserUpdate):
    _admin(request)
    users = request.app.state.users
    user = users.update(
        user_id, role=body.role, email=body.email, active=body.active,
        allowed_printers=(",".join(body.allowed_printers)
                          if body.allowed_printers is not None else None),
        quota_pages=body.quota_pages, quota_period=body.quota_period,
    )
    if body.password:
        user = await asyncio.to_thread(users.set_password, user_id, body.password)
    return user_out(user)


# --- devices -------------------------------------------------------------------

@router.get("/printers")
async def printers(request: Request):
    return [asdict(p) for p in await _svc(request).list_printers(_user(request))]


@router.post("/printers/sync")
async def sync_printers(request: Request):
    _admin(request)
    return {"messages": await _svc(request).sync_devices()}


@router.get("/scanners")
async def scanners(request: Request, refresh: bool = False):
    return [asdict(s) for s in await _svc(request).list_scanners(refresh=refresh)]


@router.get("/scanners/capabilities")
async def scanner_capabilities(request: Request, device: str):
    svc = _svc(request)
    await svc.get_scanner(device)
    return (await svc.scanner_caps(device)).to_dict()


# --- statistics ----------------------------------------------------------------

@router.get("/stats")
async def stats(request: Request, range: str = "30d", user: str | None = None):
    """Usage statistics. range: 7d, 30d, 90d, 365d or mtd. Admins may filter by user."""
    st = _svc(request).stats(_user(request), range, user)
    return {
        "range": st.range_key, "start": st.start.isoformat(), "end": st.end.isoformat(),
        "unit": st.unit,
        "totals": {k: getattr(st, k) for k in (
            "printed_pages", "print_jobs", "scanned_pages", "scan_jobs", "sheets",
            "sheets_saved", "duplex_pages", "simplex_pages", "color_pages", "mono_pages",
            "default_color_pages", "failed_jobs", "cancelled_jobs", "finished_jobs")},
        "series": st.series, "by_printer": st.by_printer,
        "by_user": st.by_user if _user(request).is_admin else [], "top_errors": st.top_errors,
    }


@router.get("/supplies")
async def supplies(request: Request, days: int = 90):
    return _svc(request).supply_history(min(max(days, 1), 730))


# --- jobs ----------------------------------------------------------------------

@router.get("/jobs")
async def jobs(request: Request, kind: str | None = None, status: str | None = None,
               limit: int = 100):
    return [job_out(j) for j in _svc(request).list_jobs(_user(request), kind, status,
                                                        min(limit, 1000))]


@router.get("/jobs/{job_id}")
async def job(request: Request, job_id: str):
    return job_out(_svc(request).get_job(job_id, _user(request)))


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(request: Request, job_id: str):
    return job_out(await _svc(request).cancel_job(job_id, _user(request)))


@router.get("/jobs/{job_id}/file")
async def job_file(request: Request, job_id: str):
    job, path = _svc(request).job_file(job_id, _user(request))
    return FileResponse(path, filename=job.filename or path.name)


@router.get("/jobs/{job_id}/deliveries")
async def deliveries(request: Request, job_id: str):
    return [delivery_out(d) for d in _svc(request).list_deliveries(job_id, _user(request))]


@router.post("/jobs/{job_id}/deliveries/{delivery_id}/retry", status_code=202)
async def retry_delivery(request: Request, job_id: str, delivery_id: str):
    return delivery_out(await _svc(request).retry_delivery(job_id, delivery_id,
                                                           _user(request)))


# --- print ---------------------------------------------------------------------

@router.post("/print", status_code=202)
async def print_file(
    request: Request,
    file: list[UploadFile] = File(...),
    printer: str | None = Form(None),
    copies: int | None = Form(None),
    duplex: str | None = Form(None),
    color_mode: str | None = Form(None),
    page_range: str = Form(""),
    media: str | None = Form(None),
    orientation: str | None = Form(None),
    scaling: str | None = Form(None),
    number_up: int | None = Form(None),
    quality: str | None = Form(None),
    hold: bool | None = Form(None),
    preset: int | None = Form(None),
    save_preset: str | None = Form(None),
    share_preset: bool = Form(False),
):
    """Print one file, or several PDFs and photos as one job. Settings left out come
    from ``preset`` when given, else the printer's defaults."""
    svc, user = _svc(request), _user(request)
    opts = PrintOptions()
    if preset is not None:
        saved = svc.get_print_preset(preset, user)
        opts = PrintOptions.from_preset(saved)
        printer = printer or saved.printer or None
    given = {"copies": copies, "duplex": duplex, "color_mode": color_mode, "media": media,
             "orientation": orientation, "scaling": scaling, "number_up": number_up,
             "quality": quality, "hold": hold}
    for name, value in given.items():
        if value is not None:
            setattr(opts, name, value)
    opts.page_range = page_range
    if not printer:
        raise ServiceError("Give a printer (or a preset that has one)")
    job = await svc.create_print_job(user, file, printer, opts, preset_name=save_preset,
                                     share_preset=share_preset)
    return job_out(job)


@router.get("/printers/{name}/capabilities")
async def printer_capabilities(request: Request, name: str):
    svc = _svc(request)
    info = await svc.get_printer(name, _user(request))
    return (await svc.printer_caps(info.name)).to_dict()


@router.get("/print/{job_id}/pages/{page}")
async def print_page_preview(request: Request, job_id: str, page: int):
    """A JPEG of one page of a print job's document."""
    path = await _svc(request).print_page_preview(job_id, _user(request), page)
    return FileResponse(path, media_type="image/jpeg")


class Reprint(BaseModel):
    printer: str | None = None        # default: the same printer
    copies: int | None = None
    hold: bool = False


@router.post("/jobs/{job_id}/reprint", status_code=202)
async def reprint_job(request: Request, job_id: str, body: Reprint | None = None):
    """Print a finished job again with the same settings."""
    body = body or Reprint()
    svc, user = _svc(request), _user(request)
    old = svc.get_job(job_id, user)
    opts = PrintOptions.from_job(old)
    opts.hold = body.hold
    if body.copies is not None:
        opts.copies = body.copies
    return job_out(await svc.reprint_job(job_id, user, body.printer, opts))


@router.post("/jobs/{job_id}/release", status_code=202)
async def release_job(request: Request, job_id: str):
    return job_out(await _svc(request).release_job(job_id, _user(request)))


@router.get("/print/presets")
async def print_presets(request: Request):
    return [print_preset_out(p) for p in _svc(request).list_print_presets(_user(request))]


@router.delete("/print/presets/{preset_id}", status_code=204)
async def delete_print_preset(request: Request, preset_id: int):
    _svc(request).delete_print_preset(preset_id, _user(request))


# --- scan ----------------------------------------------------------------------

class ScanStart(BaseModel):
    scanner: str | None = None        # required unless a preset is given
    dpi: int | None = None
    mode: str | None = None
    source: str | None = None         # one of the scanner's sources; default: the glass
    paper_size: str | None = None     # a4 | letter | legal | a5; default: whole scan area
    preset: int | None = None         # start with a saved preset's settings


class PaperlessOptions(BaseModel):
    title: str = ""
    tags: list[int] = Field(default_factory=list)
    correspondent: int | None = None
    document_type: int | None = None


class ScanFinish(BaseModel):
    email: str | None = None
    paperless: PaperlessOptions | None = None
    format: str = "pdf"               # pdf | jpeg | png
    quality: int | None = None        # None = original, 60, 40
    skip_blank: bool = False
    save_preset: str | None = None    # name: also save these settings as a preset
    share_preset: bool = False        # admins: share the new preset with everyone


class Rotate(BaseModel):
    degrees: int = 90                 # clockwise; -90 turns left


class Crop(BaseModel):
    left: float | None = None         # fractions of the (rotated) page, 0..1
    top: float | None = None
    right: float | None = None
    bottom: float | None = None
    auto: bool = False                # fit to the content instead


class PageOrder(BaseModel):
    pages: list[str]


@router.post("/scan", status_code=201)
async def start_scan(request: Request, body: ScanStart):
    svc, user = _svc(request), _user(request)
    if body.preset is not None:
        return job_out(await svc.start_from_preset(user, body.preset, body.scanner))
    if not body.scanner:
        raise ServiceError("Give a scanner or a preset")
    caps = await svc.scanner_caps((await svc.get_scanner(body.scanner)).id)
    job = await svc.create_scan_session(
        user, body.scanner, body.dpi or caps.default_resolution(),
        body.mode or caps.default_mode(), body.source, body.paper_size,
    )
    return job_out(job)


@router.get("/scan/{job_id}/pages")
async def scan_pages(request: Request, job_id: str):
    svc = _svc(request)
    svc.get_job(job_id, _user(request))
    return [page_out(job_id, p) for p in svc.db.list_pages(job_id)]


@router.post("/scan/{job_id}/pages", status_code=201)
async def scan_page(request: Request, job_id: str):
    """Scan one page (the glass, or one sheet from a one-sided feeder)."""
    return page_out(job_id, await _svc(request).scan_page(job_id, _user(request)))


@router.post("/scan/{job_id}/feeder", status_code=201)
async def scan_feeder(request: Request, job_id: str):
    """Scan everything in the document feeder. Returns the new pages."""
    pages = await _svc(request).scan_feeder(job_id, _user(request))
    return [page_out(job_id, p) for p in pages]


@router.put("/scan/{job_id}/pages")
async def order_pages(request: Request, job_id: str, body: PageOrder):
    svc, user = _svc(request), _user(request)
    svc.reorder_pages(job_id, user, body.pages)
    return [page_out(job_id, p) for p in svc.db.list_pages(job_id)]


@router.post("/scan/{job_id}/pages/{page_id}/rotate")
async def rotate_page(request: Request, job_id: str, page_id: str, body: Rotate | None = None):
    page = await _svc(request).rotate_page(job_id, page_id, _user(request),
                                           (body or Rotate()).degrees)
    return page_out(job_id, page)


@router.post("/scan/{job_id}/pages/{page_id}/crop")
async def crop_page(request: Request, job_id: str, page_id: str, body: Crop):
    """Set the crop box, fit it to the content (auto), or remove it (no values)."""
    box = (body.left, body.top, body.right, body.bottom)
    if any(v is None for v in box) and any(v is not None for v in box):
        raise ServiceError("Give all four of left, top, right and bottom, or none")
    crop = None if box[0] is None else box
    page = await _svc(request).crop_page(job_id, page_id, _user(request), crop, body.auto)
    return page_out(job_id, page)


@router.delete("/scan/{job_id}/pages/{page_id}", status_code=204)
async def delete_page(request: Request, job_id: str, page_id: str):
    _svc(request).delete_page(job_id, page_id, _user(request))


@router.post("/scan/{job_id}/finish", status_code=202)
async def finish_scan(request: Request, job_id: str, body: ScanFinish | None = None):
    body = body or ScanFinish()
    req = DeliveryRequest(
        email=body.email,
        paperless=PaperlessRequest(**body.paperless.model_dump()) if body.paperless else None,
    )
    output = OutputRequest(body.format, body.quality, body.skip_blank)
    return job_out(await _svc(request).finish_scan(job_id, _user(request), req, output,
                                                   body.save_preset, body.share_preset))


# --- scan presets ----------------------------------------------------------------

@router.get("/presets")
async def presets(request: Request):
    return [preset_out(p) for p in _svc(request).list_presets(_user(request))]


@router.delete("/presets/{preset_id}", status_code=204)
async def delete_preset(request: Request, preset_id: int):
    _svc(request).delete_preset(preset_id, _user(request))


@router.get("/paperless/metadata")
async def paperless_metadata(request: Request):
    return await _svc(request).paperless_metadata(_user(request))
