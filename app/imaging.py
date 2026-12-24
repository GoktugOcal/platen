"""Scanned page images: rotate, crop, blank detection and the finished output file.

Rotation and crop are stored on the page and applied when thumbnails and the output
are made, so editing a page never re-compresses the original scan more than once.
"""
from __future__ import annotations

import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .pdf import build_pdf

Crop = tuple[float, float, float, float]   # left, top, right, bottom as fractions

OUTPUT_FORMATS = {"pdf": "PDF document", "jpeg": "JPEG images", "png": "PNG images"}
QUALITY_LEVELS = {None: "Original quality", 60: "Smaller file", 40: "Smallest file"}

# Blank detection, tuned on 100 DPI copies of the scan: a pixel is ink when it is
# clearly darker than the paper, and a page is blank when almost nothing is ink.
BLANK_ANALYSIS_DPI = 100
BLANK_INK_CONTRAST = 70        # grey levels below the paper colour
BLANK_INK_RATIO = 0.0005       # 0.05% of the page: a few words is not blank
BLANK_MARGIN = 0.04            # edges often show the lid or a shadow


@dataclass
class PageImage:
    path: Path
    rotation: int = 0
    crop: Crop | None = None

    @property
    def edited(self) -> bool:
        return bool(self.rotation) or self.crop is not None


def rotate_crop(crop: Crop | None, degrees: int) -> Crop | None:
    """Move a crop box along with a clockwise rotation of the page."""
    if crop is None:
        return None
    for _ in range((degrees // 90) % 4):
        left, top, right, bottom = crop
        crop = (1 - bottom, left, 1 - top, right)
    return crop


def valid_crop(crop: Crop) -> bool:
    left, top, right, bottom = crop
    return 0 <= left < right <= 1 and 0 <= top < bottom <= 1 \
        and right - left >= 0.02 and bottom - top >= 0.02


def render(page: PageImage, with_crop: bool = True):
    """The page as a Pillow image with rotation (and crop) applied."""
    from PIL import Image

    img = Image.open(page.path)
    img.load()
    if page.rotation:
        transpose = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
                     270: Image.Transpose.ROTATE_90}[page.rotation % 360]
        img = img.transpose(transpose)
    if with_crop and page.crop:
        left, top, right, bottom = page.crop
        w, h = img.size
        img = img.crop((round(left * w), round(top * h), round(right * w), round(bottom * h)))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    return img


def thumbnail(page: PageImage, dst: Path, width: int = 360, with_crop: bool = True) -> None:
    img = render(page, with_crop)
    img.thumbnail((width, width * 2))
    img.save(dst, "JPEG", quality=80)


def _analysis_image(img, dpi: int | None):
    """Greyscale copy at about BLANK_ANALYSIS_DPI, edges cut off."""
    gray = img.convert("L")
    factor = max(1, round((dpi or 200) / BLANK_ANALYSIS_DPI))
    if factor > 1:
        gray = gray.reduce(factor)
    w, h = gray.size
    mx, my = round(w * BLANK_MARGIN), round(h * BLANK_MARGIN)
    return gray.crop((mx, my, w - mx, h - my))


def _paper_level(histogram: list[int]) -> int:
    """Median grey level: most of any page is paper."""
    half, seen = sum(histogram) / 2, 0
    for level, count in enumerate(histogram):
        seen += count
        if seen >= half:
            return level
    return 255


def is_blank(path: Path, dpi: int | None = None) -> bool:
    from PIL import Image

    with Image.open(path) as img:
        gray = _analysis_image(img, dpi)
    hist = gray.histogram()
    cutoff = max(_paper_level(hist) - BLANK_INK_CONTRAST, 0)
    ink = sum(hist[:cutoff])
    return ink / max(gray.width * gray.height, 1) < BLANK_INK_RATIO


def content_box(page: PageImage, dpi: int | None = None, padding: float = 0.02) -> Crop | None:
    """Crop box around everything on the (rotated) page, or None when it is empty."""
    img = render(page, with_crop=False)
    gray = img.convert("L")
    factor = max(1, round((dpi or 200) / BLANK_ANALYSIS_DPI))
    if factor > 1:
        gray = gray.reduce(factor)
    cutoff = max(_paper_level(gray.histogram()) - BLANK_INK_CONTRAST, 0)
    box = gray.point(lambda v: 255 if v < cutoff else 0).getbbox()
    if box is None:
        return None
    w, h = gray.size
    crop = (max(box[0] / w - padding, 0.0), max(box[1] / h - padding, 0.0),
            min(box[2] / w + padding, 1.0), min(box[3] / h + padding, 1.0))
    return crop if valid_crop(crop) else None


def _dpi(dpi: int | None) -> dict:
    return {"dpi": (dpi, dpi)} if dpi else {}


def _jpeg(page: PageImage, dst: Path, dpi: int | None, quality: int | None) -> Path:
    """The page as a JPEG: the original scan when nothing changes, else re-encoded."""
    if not page.edited and quality is None:
        return page.path
    img = render(page)
    img.save(dst, "JPEG", quality=quality or 92, **_dpi(dpi))
    return dst


def build_output(pages: list[PageImage], out_stem: Path, fmt: str = "pdf",
                 dpi: int | None = None, quality: int | None = None) -> Path:
    """Write the finished scan: one PDF, one image, or a ZIP with one image per page.
    ``out_stem`` is the path without extension. Returns the file written."""
    if not pages:
        raise ValueError("no pages to write")
    if fmt not in OUTPUT_FORMATS:
        raise ValueError(f"unknown output format {fmt}")
    work = out_stem.parent / f".render-{out_stem.name}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        if fmt == "pdf":
            images = [_jpeg(p, work / f"{i:04d}.jpg", dpi, quality)
                      for i, p in enumerate(pages, 1)]
            out = out_stem.with_suffix(".pdf")
            build_pdf(images, out, dpi)
            return out
        files = []
        for i, page in enumerate(pages, 1):
            if fmt == "jpeg":
                files.append(_jpeg(page, work / f"page-{i:03d}.jpg", dpi, quality))
            else:
                dst = work / f"page-{i:03d}.png"
                render(page).save(dst, "PNG", **_dpi(dpi))
                files.append(dst)
        ext = ".jpg" if fmt == "jpeg" else ".png"
        if len(files) == 1:
            out = out_stem.with_suffix(ext)
            shutil.copyfile(files[0], out)
            return out
        out = out_stem.with_suffix(".zip")
        tmp = out.with_suffix(".tmp")
        # Images are already compressed; storing them is as small and much faster.
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:
            for i, f in enumerate(files, 1):
                zf.write(f, f"{out_stem.name}-page-{i:03d}{ext}")
        tmp.replace(out)
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)
