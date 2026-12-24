"""Scanner access through SANE (sane-airscan for eSCL/WSD network scanners)."""
from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

STANDARD_DPI = [75, 100, 150, 200, 300, 600, 1200]


class ScannerError(Exception):
    pass


@dataclass
class ScannerInfo:
    id: str          # SANE device name, e.g. "airscan:e0:HP LaserJet MFP M234dw"
    label: str


# name -> (label, width mm, height mm)
PAPER_SIZES: dict[str, tuple[str, float, float]] = {
    "a4": ("A4", 210.0, 297.0),
    "letter": ("Letter", 215.9, 279.4),
    "legal": ("Legal", 215.9, 355.6),
    "a5": ("A5", 148.0, 210.0),
}
FIT_TOLERANCE_MM = 1.5   # glass sizes are often reported a little short (215.9 x 297.011)


def source_kind(source: str | None) -> str:
    """flatbed / feeder / duplex, from a SANE source name ("ADF Duplex", "Automatic
    Document Feeder", "Flatbed", ...)."""
    name = (source or "").lower()
    if "duplex" in name or "both" in name:
        return "duplex"
    if "adf" in name or "feeder" in name:
        return "feeder"
    return "flatbed"


_SOURCE_LABELS = {"flatbed": "Glass (flatbed)", "adf": "Document feeder",
                  "adf duplex": "Document feeder, both sides"}


def source_label(source: str) -> str:
    return _SOURCE_LABELS.get(source.lower(), source)


@dataclass
class ScanOptions:
    dpi: int
    mode: str
    source: str | None = None
    width_mm: float | None = None     # None = the whole scan area
    height_mm: float | None = None

    @property
    def uses_feeder(self) -> bool:
        return source_kind(self.source) != "flatbed"


@dataclass
class ScannerCaps:
    resolutions: list[int] = field(default_factory=list)
    modes: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    max_width_mm: float | None = None
    max_height_mm: float | None = None

    def default_resolution(self) -> int:
        for dpi in (200, 300, 150):
            if dpi in self.resolutions:
                return dpi
        return self.resolutions[0] if self.resolutions else 200

    def default_mode(self) -> str:
        for mode in self.modes:
            if mode.lower().startswith("gray") or mode.lower().startswith("grey"):
                return mode
        return self.modes[0] if self.modes else ""

    def default_source(self) -> str | None:
        for source in self.sources:
            if source_kind(source) == "flatbed":
                return source
        return self.sources[0] if self.sources else None

    @property
    def has_feeder(self) -> bool:
        return any(source_kind(s) != "flatbed" for s in self.sources)

    def paper_sizes(self) -> list[str]:
        """Paper sizes that fit the scan area (none when the scanner does not say)."""
        if not self.max_width_mm or not self.max_height_mm:
            return []
        return [key for key, (_, w, h) in PAPER_SIZES.items()
                if w <= self.max_width_mm + FIT_TOLERANCE_MM
                and h <= self.max_height_mm + FIT_TOLERANCE_MM]

    def area(self, paper_size: str | None) -> tuple[float | None, float | None]:
        """Scan width and height for a paper size, clamped to the scan area."""
        if not paper_size:
            return None, None
        _, w, h = PAPER_SIZES[paper_size]
        return (min(w, self.max_width_mm or w), min(h, self.max_height_mm or h))

    def to_dict(self) -> dict:
        return {"resolutions": self.resolutions, "modes": self.modes, "sources": self.sources,
                "max_width_mm": self.max_width_mm, "max_height_mm": self.max_height_mm,
                "paper_sizes": self.paper_sizes()}


class ScannerBackend(Protocol):
    def list_scanners(self) -> list[ScannerInfo]: ...
    def capabilities(self, device: str) -> ScannerCaps: ...
    def scan(self, device: str, options: ScanOptions, out: Path) -> None: ...
    def scan_batch(self, device: str, options: ScanOptions, out_dir: Path) -> list[Path]: ...


def parse_device_list(output: str) -> list[ScannerInfo]:
    """Parse ``scanimage -f '%d\\t%v %m%n'`` output."""
    result = []
    for line in output.splitlines():
        if "\t" not in line:
            continue
        dev, label = line.split("\t", 1)
        # sane-airscan reports the protocol as the vendor ("eSCL HP ...").
        label = re.sub(r"^(eSCL|WSD)\s+", "", label.strip())
        if dev.strip():
            result.append(ScannerInfo(dev.strip(), label.strip() or dev.strip()))
    return result


def _option_values(line: str) -> tuple[list[str], str | None]:
    """Split the value part of a ``scanimage -A`` option line."""
    m = re.match(r"\s*--?[\w-]+\s+(.*?)\s*(\[(.*?)\])?\s*$", line)
    if not m:
        return [], None
    return [v.strip() for v in m.group(1).split("|")], m.group(3)


def parse_capabilities(output: str) -> ScannerCaps:
    """Parse the resolution, mode and source options from ``scanimage -A``."""
    caps = ScannerCaps()
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("--resolution"):
            values, _ = _option_values(stripped)
            text = " ".join(values)
            rng = re.match(r"(\d+)\.\.(\d+)", text)
            if rng:
                lo, hi = int(rng.group(1)), int(rng.group(2))
                caps.resolutions = [d for d in STANDARD_DPI if lo <= d <= hi]
            else:
                caps.resolutions = sorted(
                    {int(m) for v in values for m in re.findall(r"\d+", v)}
                )
        elif stripped.startswith("--mode"):
            caps.modes, _ = _option_values(stripped)
        elif stripped.startswith("--source"):
            caps.sources, _ = _option_values(stripped)
        elif re.match(r"-[xy]\s", stripped):
            size = re.match(r"-([xy])\s+[\d.]+\.\.([\d.]+)mm", stripped)
            if size:
                if size.group(1) == "x":
                    caps.max_width_mm = float(size.group(2))
                else:
                    caps.max_height_mm = float(size.group(2))
    return caps


class SaneScannerBackend:
    def __init__(self, scan_timeout: int = 300) -> None:
        self.scan_timeout = scan_timeout

    def _run(self, cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError as exc:
            raise ScannerError("scanimage is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise ScannerError(f"scanner did not respond within {timeout}s") from exc

    def list_scanners(self) -> list[ScannerInfo]:
        proc = self._run(["scanimage", "-f", "%d\t%v %m%n"], timeout=60)
        return parse_device_list(proc.stdout)

    def capabilities(self, device: str) -> ScannerCaps:
        proc = self._run(["scanimage", "-d", device, "-A"], timeout=60)
        if proc.returncode != 0:
            raise ScannerError(_last_line(proc.stderr) or "could not read scanner options")
        return parse_capabilities(proc.stdout)

    @staticmethod
    def _command(device: str, options: ScanOptions) -> list[str]:
        cmd = ["scanimage", "-d", device, "--resolution", str(options.dpi),
               "--mode", options.mode, "--format=jpeg"]
        if options.source:
            cmd += ["--source", options.source]
        if options.width_mm and options.height_mm:
            cmd += ["-l", "0", "-t", "0", "-x", f"{options.width_mm:g}",
                    "-y", f"{options.height_mm:g}"]
        return cmd

    def scan(self, device: str, options: ScanOptions, out: Path) -> None:
        proc = self._run(self._command(device, options) + ["-o", str(out)],
                         timeout=self.scan_timeout)
        if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            out.unlink(missing_ok=True)
            raise ScannerError(_friendly(_last_line(proc.stderr)) or "scan failed")

    def scan_batch(self, device: str, options: ScanOptions, out_dir: Path) -> list[Path]:
        """Scan every sheet in the feeder. scanimage exits 0 when the feeder runs empty
        after at least one page."""
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = self._command(device, options) + [f"--batch={out_dir}/batch-%04d.jpg"]
        # A whole stack takes longer than one page; the timeout is per batch.
        proc = self._run(cmd, timeout=self.scan_timeout * 10)
        pages = sorted(p for p in out_dir.glob("batch-*.jpg") if p.stat().st_size > 0)
        if proc.returncode != 0 and not pages:
            raise ScannerError(_friendly(_last_line(proc.stderr)) or "scan failed")
        return pages


def _friendly(message: str) -> str:
    if "out of documents" in message.lower() or "no docs" in message.lower():
        return "The document feeder is empty. Put the pages in the feeder and try again."
    return message


def _last_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


class FakeScannerBackend:
    """Simulated scanner with a glass and a two-sided feeder; used by tests and
    PLATEN_BACKEND=fake. Pages look like a short typed letter."""

    def __init__(self) -> None:
        self.scans = 0
        self.fail_next = False
        self.feeder_sheets = 3          # sheets in the feeder for the next batch
        self.blank_scans: set[int] = set()   # scan numbers that come out blank
        self.last_options: ScanOptions | None = None

    def list_scanners(self) -> list[ScannerInfo]:
        return [ScannerInfo("fake:scanner", "Fake Scanner")]

    def capabilities(self, device: str) -> ScannerCaps:
        return ScannerCaps([150, 200, 300, 600], ["Color", "Gray"],
                           ["Flatbed", "ADF", "ADF Duplex"], 215.9, 355.6)

    def scan(self, device: str, options: ScanOptions, out: Path) -> None:
        if self.fail_next:
            self.fail_next = False
            raise ScannerError("fake scanner jammed")
        self.last_options = options
        self._page(options, out)

    def scan_batch(self, device: str, options: ScanOptions, out_dir: Path) -> list[Path]:
        if self.fail_next:
            self.fail_next = False
            raise ScannerError("fake scanner jammed")
        self.last_options = options
        if self.feeder_sheets <= 0:
            raise ScannerError(_friendly("Document feeder out of documents"))
        out_dir.mkdir(parents=True, exist_ok=True)
        sides = 2 if source_kind(options.source) == "duplex" else 1
        pages = []
        for n in range(self.feeder_sheets * sides):
            out = out_dir / f"batch-{n + 1:04d}.jpg"
            self._page(options, out)
            pages.append(out)
        return pages

    def _page(self, options: ScanOptions, out: Path) -> None:
        from PIL import Image, ImageDraw, ImageFont

        self.scans += 1
        dpi = options.dpi
        width_mm = options.width_mm or 215.9
        height_mm = options.height_mm or 297.0
        size = (round(width_mm / 25.4 * dpi), round(height_mm / 25.4 * dpi))
        img = Image.new("RGB" if options.mode == "Color" else "L", size, "white")
        if self.scans not in self.blank_scans:
            draw = ImageDraw.Draw(img)
            try:
                font = ImageFont.load_default(size=max(dpi // 5, 10))
            except TypeError:  # Pillow < 10.1
                font = ImageFont.load_default()
            margin = dpi
            draw.text((margin, margin), f"Fake scan {self.scans}", fill="black", font=font)
            line_h = dpi // 4
            for i in range(14):
                y = margin + dpi // 2 + i * line_h
                length = size[0] - 2 * margin - (i * 37 % 5) * dpi // 3
                if y + dpi // 12 < size[1] - margin:
                    draw.rectangle((margin, y, margin + length, y + dpi // 12), fill="#555")
        img.save(out, "JPEG", quality=75, dpi=(dpi, dpi))
