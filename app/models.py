from __future__ import annotations

import uuid
import zlib
from datetime import datetime, timezone
from enum import StrEnum

from sqlmodel import Field, SQLModel


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def utcnow() -> datetime:
    """Timezone-aware UTC timestamp (SQLModel stores and returns UTC)."""
    return datetime.now(timezone.utc)


class JobKind(StrEnum):
    PRINT = "print"
    SCAN = "scan"


class JobStatus(StrEnum):
    OPEN = "open"            # scan session collecting pages / print waiting in preview
    HELD = "held"            # print waiting for its owner to release it at the printer
    QUEUED = "queued"
    RUNNING = "running"
    PRINTING = "printing"    # handed to CUPS, waiting for completion
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


ACTIVE_STATUSES = {JobStatus.OPEN, JobStatus.HELD, JobStatus.QUEUED, JobStatus.RUNNING,
                   JobStatus.PRINTING}
FINAL_STATUSES = {JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED}


class Job(SQLModel, table=True):
    id: str = Field(default_factory=new_id, primary_key=True)
    kind: str = Field(index=True)
    status: str = Field(default=JobStatus.QUEUED, index=True)
    user: str = "admin"

    device: str                       # CUPS queue name or SANE device id
    device_label: str = ""

    filename: str | None = None       # original upload name / produced PDF name
    file_path: str | None = None      # absolute path of the stored file
    file_size: int | None = None

    pages: int | None = None          # printed pages per copy (after page range and n-up)
    copies: int = 1
    page_range: str | None = None
    duplex: str | None = None         # IPP "sides" value
    color_mode: str | None = None     # print: color/monochrome, scan: SANE mode
    dpi: int | None = None
    # print only; None = the printer's default
    media: str | None = None          # PWG media name, e.g. iso_a4_210x297mm
    orientation: str | None = None    # portrait | landscape
    scaling: str | None = None        # fit | fill | none (IPP print-scaling)
    number_up: int = 1                # document pages per side of paper
    print_quality: str | None = None  # draft | normal | high
    document_pages: int | None = None  # pages in the document itself (preview)
    held_at: datetime | None = None   # when the job started waiting for release
    reprint_of: str | None = None     # id of the job this one prints again
    # scan only
    scan_source: str | None = None    # SANE --source value (flatbed, ADF, ADF Duplex, ...)
    paper_size: str | None = None     # key of PAPER_SIZES; None = the whole scan area
    output_format: str | None = None  # pdf | jpeg | png (several images become a ZIP)
    quality: int | None = None        # JPEG quality when re-encoding; None = keep the scan
    skip_blank: bool = False
    preset_id: int | None = None      # scan_preset or print_preset, by kind

    cups_job_id: int | None = None
    error: str | None = None

    created_at: datetime = Field(default_factory=utcnow, index=True)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    files_purged: bool = False

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_STATUSES


class Role(StrEnum):
    ADMIN = "admin"
    USER = "user"


class User(SQLModel, table=True):
    __tablename__ = "users"

    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(index=True, unique=True)
    password_hash: str
    role: str = Role.USER
    email: str = ""
    paperless_token: str = ""
    allowed_printers: str = ""        # comma-separated CUPS queue names; empty = all
    api_token_hash: str = Field(default="", index=True)
    session_epoch: int = 0            # bump to invalidate existing sessions
    quota_pages: int = 0              # printed pages per period; 0 = unlimited
    quota_period: str = "month"       # month | week
    active: bool = True
    created_at: datetime = Field(default_factory=utcnow)
    last_login_at: datetime | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == Role.ADMIN

    @property
    def printer_list(self) -> list[str]:
        return [p.strip() for p in self.allowed_printers.split(",") if p.strip()]

    def may_use_printer(self, name: str) -> bool:
        allowed = self.printer_list
        return not allowed or name in allowed


class DeliveryKind(StrEnum):
    EMAIL = "email"
    PAPERLESS = "paperless"


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    SENDING = "sending"
    DONE = "done"
    FAILED = "failed"


class Delivery(SQLModel, table=True):
    id: str = Field(default_factory=new_id, primary_key=True)
    job_id: str = Field(foreign_key="job.id", index=True)
    kind: str
    target: str = ""                  # email address or Paperless URL
    options: str = "{}"               # JSON: title, tags, correspondent, document_type
    status: str = DeliveryStatus.PENDING
    error: str | None = None
    result: str | None = None         # human-readable outcome
    result_url: str | None = None     # e.g. link to the Paperless document
    attempts: int = 0
    created_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None


class SupplySample(SQLModel, table=True):
    """Toner/ink level of one printer marker at one point in time."""

    __tablename__ = "supply_sample"

    id: int | None = Field(default=None, primary_key=True)
    printer: str = Field(index=True)
    marker: str
    color: str = ""
    level: int                        # percent; negative = unknown
    sampled_at: datetime = Field(default_factory=utcnow, index=True)


class SchemaVersion(SQLModel, table=True):
    __tablename__ = "schema_version"

    id: int = Field(default=1, primary_key=True)
    version: int = 0


class ScanPage(SQLModel, table=True):
    id: str = Field(default_factory=new_id, primary_key=True)
    job_id: str = Field(foreign_key="job.id", index=True)
    position: int
    path: str
    thumb_path: str
    rotation: int = 0                 # clockwise degrees: 0, 90, 180, 270
    crop: str | None = None           # "left,top,right,bottom" as fractions, after rotation
    blank: bool = False               # detected when scanned
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def version(self) -> str:
        """Changes whenever the page image or its edits change (thumbnail cache key)."""
        return f"{int(self.created_at.timestamp())}-{self.rotation}-{zlib.crc32((self.crop or '').encode())}"

    @property
    def crop_box(self) -> tuple[float, float, float, float] | None:
        if not self.crop:
            return None
        left, top, right, bottom = (float(v) for v in self.crop.split(","))
        return left, top, right, bottom


class ScanPreset(SQLModel, table=True):
    """Saved scan settings and destinations. owner "" = shared by an admin with everyone."""

    __tablename__ = "scan_preset"

    id: int | None = Field(default=None, primary_key=True)
    owner: str = Field(default="", index=True)
    name: str
    device: str = ""                  # SANE id; "" = whichever scanner is chosen
    dpi: int | None = None
    color_mode: str | None = None
    scan_source: str | None = None
    paper_size: str | None = None
    output_format: str = "pdf"
    quality: int | None = None
    skip_blank: bool = False
    email: str = ""                   # "" = no email delivery
    paperless: str = ""               # JSON PaperlessRequest; "" = no Paperless delivery
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def shared(self) -> bool:
        return self.owner == ""


class PrintPreset(SQLModel, table=True):
    """Saved print settings. owner "" = shared by an admin with everyone."""

    __tablename__ = "print_preset"

    id: int | None = Field(default=None, primary_key=True)
    owner: str = Field(default="", index=True)
    name: str
    printer: str = ""                 # CUPS queue; "" = whichever printer is chosen
    copies: int = 1
    duplex: str = "one-sided"
    color_mode: str | None = None
    media: str | None = None
    orientation: str | None = None
    scaling: str | None = None
    number_up: int = 1
    print_quality: str | None = None
    hold: bool = False
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def shared(self) -> bool:
        return self.owner == ""
