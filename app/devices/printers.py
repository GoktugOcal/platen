"""Printer access through CUPS (driverless / IPP Everywhere queues)."""
from __future__ import annotations

import itertools
import logging
import re
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlparse

log = logging.getLogger(__name__)


class PrinterError(Exception):
    pass


@dataclass
class Marker:
    name: str
    level: int      # percent; negative means unknown
    color: str = ""


@dataclass
class PrinterInfo:
    name: str                 # CUPS queue name
    uri: str
    label: str
    make_model: str = ""
    state: str = "unknown"    # idle / printing / stopped
    state_message: str = ""
    accepting: bool = True
    color: bool = False
    duplex: bool = False
    markers: list[Marker] = field(default_factory=list)


@dataclass
class CupsJobState:
    state: str                # pending held processing stopped cancelled aborted completed
    reasons: list[str] = field(default_factory=list)
    impressions: int | None = None

    @property
    def final(self) -> bool:
        return self.state in ("cancelled", "aborted", "completed")


QUALITY_NAMES = {3: "draft", 4: "normal", 5: "high"}
DEFAULT_NUMBER_UP = [1, 2, 4, 6, 9, 16]

# Friendly names for common PWG media names ("iso_a4_210x297mm" -> "A4").
MEDIA_NAMES = {
    "iso_a3": "A3", "iso_a4": "A4", "iso_a5": "A5", "iso_a6": "A6", "iso_b5": "B5",
    "jis_b5": "B5 (JIS)", "jis_b6": "B6 (JIS)", "na_letter": "Letter", "na_legal": "Legal",
    "na_executive": "Executive", "na_foolscap": "Foolscap", "na_oficio": "Oficio",
    "na_ledger": "Ledger", "na_index-4x6": "Photo 4 × 6 in", "na_5x7": "Photo 5 × 7 in",
    "om_small-photo": "Photo 10 × 15 cm", "iso_dl": "Envelope DL", "iso_c5": "Envelope C5",
    "iso_c6": "Envelope C6", "na_number-10": "Envelope #10", "jpn_hagaki": "Postcard (Hagaki)",
}
# Shown first, in this order; everything else follows in the printer's order.
COMMON_MEDIA = ["iso_a4", "na_letter", "na_legal", "iso_a5", "iso_a3"]
_MEDIA_RE = re.compile(r"^([a-z0-9]+_[a-z0-9.-]+)_([\d.]+)x([\d.]+)(mm|in)$")


def media_size_mm(name: str) -> tuple[float, float] | None:
    """Width and height of a PWG self-describing media name, in millimetres."""
    m = _MEDIA_RE.match(name or "")
    if not m:
        return None
    factor = 25.4 if m.group(4) == "in" else 1.0
    return float(m.group(2)) * factor, float(m.group(3)) * factor


def media_label(name: str) -> str:
    m = _MEDIA_RE.match(name or "")
    if not m:
        return name
    known = MEDIA_NAMES.get(m.group(1))
    if known:
        return known
    unit = m.group(4)
    words = m.group(1).split("_", 1)[1].replace("-", " ").title()
    return f"{words} ({m.group(2)} × {m.group(3)} {unit})"


def sort_media(names: list[str]) -> list[str]:
    usable = [n for n in names if _MEDIA_RE.match(n) and not n.startswith("custom_")]
    def rank(name: str) -> tuple[int, int]:
        base = _MEDIA_RE.match(name).group(1)
        common = COMMON_MEDIA.index(base) if base in COMMON_MEDIA else len(COMMON_MEDIA)
        return common, usable.index(name)
    return sorted(dict.fromkeys(usable), key=rank)


@dataclass
class PrintCaps:
    """What a printer offers. Orientation, scaling and pages per sheet are done by
    the CUPS filters, so they are available on every printer."""

    media: list[str] = field(default_factory=list)        # PWG names, common sizes first
    media_default: str = ""
    media_ready: list[str] = field(default_factory=list)  # loaded in a tray right now
    qualities: list[str] = field(default_factory=list)    # draft / normal / high
    quality_default: str = ""
    number_up: list[int] = field(default_factory=lambda: list(DEFAULT_NUMBER_UP))
    color: bool = False
    duplex: bool = False

    def to_dict(self) -> dict:
        return {
            "media": [{"name": m, "label": media_label(m), "loaded": m in self.media_ready}
                      for m in self.media],
            "media_default": self.media_default, "qualities": self.qualities,
            "quality_default": self.quality_default, "number_up": self.number_up,
            "color": self.color, "duplex": self.duplex,
        }


CAPABILITY_ATTRIBUTES = [
    "media-supported", "media-default", "media-ready", "print-quality-supported",
    "print-quality-default", "number-up-supported", "sides-supported", "color-supported",
    "print-color-mode-supported",
]


def caps_from_attrs(attrs: dict) -> PrintCaps:
    def qualities(values) -> list[str]:
        return [QUALITY_NAMES[int(v)] for v in _as_list(values) if int(v) in QUALITY_NAMES]

    number_up = sorted({int(v) for v in _as_list(attrs.get("number-up-supported"))
                        if isinstance(v, int) and 1 <= v <= 16})
    default_quality = qualities(attrs.get("print-quality-default"))
    return PrintCaps(
        media=sort_media([str(m) for m in _as_list(attrs.get("media-supported"))]),
        media_default=str(attrs.get("media-default") or ""),
        media_ready=[str(m) for m in _as_list(attrs.get("media-ready"))],
        qualities=qualities(attrs.get("print-quality-supported")),
        quality_default=default_quality[0] if default_quality else "",
        number_up=number_up if len(number_up) > 1 else list(DEFAULT_NUMBER_UP),
        color=bool(attrs.get("color-supported"))
        or "color" in _as_list(attrs.get("print-color-mode-supported")),
        duplex=any(str(s).startswith("two-sided")
                   for s in _as_list(attrs.get("sides-supported"))),
    )


class PrinterBackend(Protocol):
    def list_printers(self) -> list[PrinterInfo]: ...
    def ensure_queue(self, name: str, uri: str, label: str | None = None) -> str: ...
    def remove_queue(self, name: str) -> None: ...
    def submit(self, printer: str, path: Path, title: str, options: dict[str, str]) -> int: ...
    def job_state(self, job_id: int) -> CupsJobState: ...
    def cancel(self, job_id: int) -> None: ...
    def supply_levels(self, name: str) -> list[Marker]: ...
    def capabilities(self, name: str) -> PrintCaps: ...


MARKER_ATTRIBUTES = ["marker-names", "marker-levels", "marker-colors"]


def markers_from_attrs(attrs: dict) -> list[Marker]:
    names = _as_list(attrs.get("marker-names"))
    levels = _as_list(attrs.get("marker-levels"))
    colors = _as_list(attrs.get("marker-colors"))
    return [Marker(n, int(lv), colors[i] if i < len(colors) else "")
            for i, (n, lv) in enumerate(zip(names, levels))]


def queue_name(label: str) -> str:
    """CUPS queue names may only contain printable chars except space, / and #."""
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", label).strip("_")
    return name[:100] or "printer"


def name_from_uri(uri: str) -> str:
    """Readable printer name from a dnssd:// service name or an ipp:// host."""
    parsed = urlparse(uri)
    if parsed.scheme == "dnssd":
        service = unquote(parsed.netloc)
        return re.split(r"\._ipps?\._tcp", service)[0]
    return parsed.hostname or uri


def _as_list(value) -> list:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


class CupsPrinterBackend:
    """Talks to the CUPS daemon (default: the unix socket inside the container)."""

    PRINTER_STATES = {3: "idle", 4: "printing", 5: "stopped"}
    JOB_STATES = {
        3: "pending", 4: "held", 5: "processing", 6: "stopped",
        7: "cancelled", 8: "aborted", 9: "completed",
    }

    def __init__(self) -> None:
        # pycups connections are not thread safe; one call at a time is plenty here.
        self._lock = threading.Lock()

    def _conn(self):
        import cups  # Debian python3-cups

        return cups.Connection()

    def list_printers(self) -> list[PrinterInfo]:
        import cups

        with self._lock:
            conn = self._conn()
            result = []
            for name, a in sorted(conn.getPrinters().items()):
                info = PrinterInfo(
                    name=name,
                    uri=a.get("device-uri", ""),
                    label=a.get("printer-info") or name,
                    make_model=a.get("printer-make-and-model", ""),
                    state=self.PRINTER_STATES.get(a.get("printer-state"), "unknown"),
                    state_message=a.get("printer-state-message", ""),
                    accepting=bool(a.get("printer-is-accepting-jobs", True)),
                )
                try:
                    attrs = conn.getPrinterAttributes(
                        name,
                        requested_attributes=[
                            "sides-supported", "color-supported",
                            "print-color-mode-supported",
                            "marker-names", "marker-levels", "marker-colors",
                        ],
                    )
                except cups.IPPError:
                    attrs = {}
                info.duplex = any(
                    s.startswith("two-sided") for s in _as_list(attrs.get("sides-supported"))
                )
                info.color = bool(attrs.get("color-supported")) or "color" in _as_list(
                    attrs.get("print-color-mode-supported")
                )
                info.markers = markers_from_attrs(attrs)
                result.append(info)
            return result

    def ensure_queue(self, name: str, uri: str, label: str | None = None) -> str:
        with self._lock:
            existing = self._conn().getPrinters().get(name)
        if existing and existing.get("device-uri") == uri:
            return name
        cmd = ["lpadmin", "-p", name, "-E", "-v", uri, "-m", "everywhere"]
        if label:
            cmd += ["-D", label]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PrinterError(f"lpadmin failed for {uri}: {exc}") from exc
        if proc.returncode != 0:
            msg = (proc.stderr or proc.stdout).strip()
            raise PrinterError(f"could not add {uri}: {msg}")
        log.info("added printer queue %s -> %s", name, uri)
        return name

    def remove_queue(self, name: str) -> None:
        try:
            proc = subprocess.run(["lpadmin", "-x", name], capture_output=True, text=True,
                                  timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PrinterError(f"could not remove {name}: {exc}") from exc
        if proc.returncode != 0:
            raise PrinterError(f"could not remove {name}: {(proc.stderr or proc.stdout).strip()}")
        log.info("removed printer queue %s", name)

    def submit(self, printer: str, path: Path, title: str, options: dict[str, str]) -> int:
        import cups

        with self._lock:
            try:
                return self._conn().printFile(printer, str(path), title, options)
            except cups.IPPError as exc:
                raise PrinterError(f"CUPS rejected the job: {exc.args[-1]}") from exc

    def job_state(self, job_id: int) -> CupsJobState:
        with self._lock:
            a = self._conn().getJobAttributes(
                job_id,
                requested_attributes=[
                    "job-state", "job-state-reasons", "job-impressions-completed",
                ],
            )
        impressions = a.get("job-impressions-completed")
        return CupsJobState(
            state=self.JOB_STATES.get(a.get("job-state"), "unknown"),
            reasons=_as_list(a.get("job-state-reasons")),
            impressions=int(impressions) if impressions else None,
        )

    def capabilities(self, name: str) -> PrintCaps:
        import cups

        with self._lock:
            try:
                attrs = self._conn().getPrinterAttributes(
                    name, requested_attributes=CAPABILITY_ATTRIBUTES)
            except cups.IPPError as exc:
                raise PrinterError(f"Cannot read the options of {name}: {exc.args[-1]}") from exc
        return caps_from_attrs(attrs)

    def supply_levels(self, name: str) -> list[Marker]:
        """Toner/ink levels. Driverless CUPS queues often do not report them, so
        ask the printer itself over IPP when the queue has an ipp(s):// URI."""
        import cups

        with self._lock:
            conn = self._conn()
            attrs = conn.getPrinters().get(name)
            if attrs is None:
                return []
            uri = attrs.get("device-uri", "")
            try:
                markers = markers_from_attrs(conn.getPrinterAttributes(
                    name, requested_attributes=MARKER_ATTRIBUTES))
            except cups.IPPError:
                markers = []
        parsed = urlparse(uri)
        if markers or parsed.scheme not in ("ipp", "ipps") or not parsed.hostname:
            return markers
        try:
            kwargs = {"host": parsed.hostname, "port": parsed.port or 631}
            if parsed.scheme == "ipps":
                kwargs["encryption"] = cups.HTTP_ENCRYPT_ALWAYS
            with self._lock:
                direct = cups.Connection(**kwargs)
                return markers_from_attrs(direct.getPrinterAttributes(
                    uri=uri, requested_attributes=MARKER_ATTRIBUTES))
        except (cups.IPPError, RuntimeError, OSError) as exc:
            log.info("could not read supplies from %s: %s", uri, exc)
            return []

    def cancel(self, job_id: int) -> None:
        import cups

        with self._lock:
            try:
                self._conn().cancelJob(job_id)
            except cups.IPPError as exc:
                log.info("cancel of CUPS job %s ignored: %s", job_id, exc)


class FakePrinterBackend:
    """In-memory printer used by tests and PLATEN_BACKEND=fake."""

    def __init__(self, steps_to_complete: int = 2) -> None:
        self.printers = {
            "Fake_Printer": PrinterInfo(
                name="Fake_Printer", uri="ipp://fake/ipp/print", label="Fake Printer",
                make_model="Fake IPP Everywhere", state="idle", color=True, duplex=True,
                markers=[Marker("Black toner", 72, "#000000")],
            )
        }
        self.jobs: dict[int, dict] = {}
        self.steps_to_complete = steps_to_complete
        self.fail_next = False
        self._ids = itertools.count(1)

    def list_printers(self) -> list[PrinterInfo]:
        return list(self.printers.values())

    def ensure_queue(self, name: str, uri: str, label: str | None = None) -> str:
        info = self.printers.setdefault(
            name, PrinterInfo(name=name, uri=uri, label=label or name, state="idle")
        )
        info.uri = uri
        return name

    def remove_queue(self, name: str) -> None:
        self.printers.pop(name, None)

    def submit(self, printer: str, path: Path, title: str, options: dict[str, str]) -> int:
        if printer not in self.printers:
            raise PrinterError(f"unknown printer {printer}")
        job_id = next(self._ids)
        self.jobs[job_id] = {
            "printer": printer, "path": str(path), "title": title, "options": dict(options),
            "polls": 0, "state": "pending", "fail": self.fail_next,
        }
        self.fail_next = False
        return job_id

    def job_state(self, job_id: int) -> CupsJobState:
        job = self.jobs[job_id]
        if job["state"] in ("cancelled", "aborted", "completed"):
            return CupsJobState(job["state"])
        job["polls"] += 1
        if job["polls"] >= self.steps_to_complete:
            job["state"] = "aborted" if job["fail"] else "completed"
            reasons = ["printer-stopped"] if job["fail"] else ["job-completed-successfully"]
            return CupsJobState(job["state"], reasons)
        job["state"] = "processing"
        return CupsJobState("processing", ["job-printing"])

    def capabilities(self, name: str) -> PrintCaps:
        info = self.printers.get(name)
        if info is None:
            raise PrinterError(f"unknown printer {name}")
        return PrintCaps(
            media=["iso_a4_210x297mm", "na_letter_8.5x11in", "iso_a5_148x210mm",
                   "na_index-4x6_4x6in"],
            media_default="iso_a4_210x297mm", media_ready=["iso_a4_210x297mm"],
            qualities=["draft", "normal", "high"], quality_default="normal",
            color=info.color, duplex=info.duplex,
        )

    def supply_levels(self, name: str) -> list[Marker]:
        info = self.printers.get(name)
        return list(info.markers) if info else []

    def cancel(self, job_id: int) -> None:
        if job_id in self.jobs:
            self.jobs[job_id]["state"] = "cancelled"
