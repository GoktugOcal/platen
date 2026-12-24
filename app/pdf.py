"""File helpers: type detection, page counting, PDF building, thumbnails."""
from __future__ import annotations

import io
import re
from pathlib import Path

PDF_MAGIC = b"%PDF-"
JPEG_MAGIC = b"\xff\xd8\xff"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

EXTENSIONS = {"pdf": ".pdf", "jpeg": ".jpg", "png": ".png", "text": ".txt", "heic": ".heic"}
IMAGE_TYPES = ("jpeg", "png", "heic")
# ISO base media "ftyp" brands of HEIF photos (iPhone and most Android cameras).
HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}

ZIP_MAGIC = b"PK\x03\x04"            # docx/xlsx/pptx/odt/ods/odp
OLE_MAGIC = b"\xd0\xcf\x11\xe0"      # doc/xls/ppt
RTF_MAGIC = b"{\\rtf"
OFFICE_EXTENSIONS = {
    ZIP_MAGIC: {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"},
    OLE_MAGIC: {".doc", ".xls", ".ppt"},
    RTF_MAGIC: {".rtf"},
}
ALL_OFFICE_EXTENSIONS = sorted(set().union(*OFFICE_EXTENSIONS.values()))


def detect_office(head: bytes, filename: str) -> str | None:
    """Return the file extension if this is an Office document LibreOffice can convert."""
    ext = Path(filename).suffix.lower()
    for magic, extensions in OFFICE_EXTENSIONS.items():
        if head.startswith(magic) and ext in extensions:
            return ext
    return None

_RANGE_RE = re.compile(r"^\s*\d+\s*(-\s*\d+\s*)?(,\s*\d+\s*(-\s*\d+\s*)?)*$")


def detect_type(head: bytes) -> str | None:
    """Identify an upload from its first bytes. Returns pdf/jpeg/png/text or None."""
    if head.startswith(PDF_MAGIC):
        return "pdf"
    if head.startswith(JPEG_MAGIC):
        return "jpeg"
    if head.startswith(PNG_MAGIC):
        return "png"
    if head[4:8] == b"ftyp" and head[8:12] in HEIC_BRANDS:
        return "heic"
    if head and b"\x00" not in head:
        try:
            head.decode("utf-8")
        except UnicodeDecodeError as exc:
            # A multi-byte character may be cut at the end of the sample.
            if exc.start < len(head) - 4:
                return None
        return "text"
    return None


def is_valid_page_range(value: str) -> bool:
    if not _RANGE_RE.match(value):
        return False
    for part in value.split(","):
        bounds = [int(x) for x in part.split("-")]
        if bounds[0] < 1 or bounds[-1] < bounds[0]:
            return False
    return True


def page_range_count(page_range: str | None, total: int) -> int:
    """Number of pages of a ``total``-page document selected by an IPP page range."""
    if not page_range or not page_range.strip():
        return total
    selected: set[int] = set()
    for part in page_range.split(","):
        bounds = [int(x) for x in part.split("-")]
        start, end = bounds[0], bounds[-1]
        selected.update(range(max(start, 1), min(end, total) + 1))
    return len(selected)


def count_pages(path: Path, file_type: str) -> int | None:
    """Pages in a document, or None when we cannot know before printing (text)."""
    if file_type in IMAGE_TYPES:
        return 1
    if file_type == "pdf":
        from pypdf import PdfReader

        return len(PdfReader(str(path)).pages)
    return None


def build_pdf(images: list[Path], out: Path, dpi: int | None = None) -> int:
    """Combine page images into one PDF without re-encoding. Returns page count."""
    import img2pdf

    kwargs = {}
    if dpi:
        kwargs["layout_fun"] = img2pdf.get_fixed_dpi_layout_fun((dpi, dpi))
    data = img2pdf.convert([str(p) for p in images], **kwargs)
    tmp = out.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(out)
    return len(images)


def make_thumbnail(src: Path, dst: Path, width: int = 360) -> None:
    from PIL import Image

    with Image.open(src) as img:
        img.thumbnail((width, width * 2))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.save(dst, "JPEG", quality=80)


def heic_supported() -> bool:
    try:
        import pillow_heif  # noqa: F401
    except ImportError:
        return False
    return True


def _open_image(path: Path):
    """Open an image (HEIC too), turned upright from its EXIF orientation."""
    from PIL import Image, ImageOps

    if heic_supported():
        import pillow_heif

        pillow_heif.register_heif_opener()
    img = Image.open(path)
    img.load()
    return ImageOps.exif_transpose(img)


def heic_to_jpeg(src: Path, dst: Path) -> None:
    """Printers and CUPS do not read HEIC; print the photo as a high-quality JPEG."""
    img = _open_image(src)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    tmp = dst.with_suffix(".tmp")
    img.save(tmp, "JPEG", quality=92)
    tmp.replace(dst)


def merge_to_pdf(parts: list[tuple[Path, str]], out: Path,
                 page_mm: tuple[float, float] | None = None) -> int:
    """One PDF from several PDFs and photos, in the given order. Photos get a page of
    ``page_mm`` (turned to match the photo), fitted inside a small margin; without a
    size each photo keeps its own page size. Returns the page count."""
    import img2pdf
    from pypdf import PdfReader, PdfWriter

    layout = None
    if page_mm:
        mm = img2pdf.mm_to_pt
        layout = img2pdf.get_layout_fun(
            (mm(page_mm[0]), mm(page_mm[1])), border=(mm(5), mm(5)),
            fit=img2pdf.FitMode.into, auto_orient=True)
    writer = PdfWriter()
    for path, kind in parts:
        if kind == "pdf":
            writer.append(str(path))
            continue
        src = path
        if kind == "heic":
            src = path.with_suffix(".jpg")
            heic_to_jpeg(path, src)
        kwargs = {"layout_fun": layout} if layout else {}
        try:
            data = img2pdf.convert(str(src), **kwargs)
        except img2pdf.AlphaChannelError:
            png = path.with_suffix(".flat.png")
            _open_image(src).convert("RGB").save(png)
            data = img2pdf.convert(str(png), **kwargs)
        writer.append(PdfReader(io.BytesIO(data)))
    tmp = out.with_suffix(".tmp")
    with tmp.open("wb") as fh:
        writer.write(fh)
    tmp.replace(out)
    return len(writer.pages)


def render_page(src: Path, file_type: str, page: int, dst: Path, width: int = 400,
                timeout: float = 60) -> None:
    """A JPEG preview of one page (1-based) of a PDF or of an image."""
    import subprocess

    if file_type in IMAGE_TYPES:
        img = _open_image(src)
        img.thumbnail((width, width * 2))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.save(dst, "JPEG", quality=80)
        return
    prefix = dst.with_suffix("")
    cmd = ["pdftoppm", "-f", str(page), "-l", str(page), "-scale-to-x", str(width),
           "-scale-to-y", "-1", "-jpeg", "-jpegopt", "quality=75", "-singlefile", str(src), str(prefix)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Cannot draw a preview: {exc}") from exc
    produced = prefix.with_suffix(".jpg")
    if proc.returncode != 0 or not produced.is_file():
        raise ValueError(f"Cannot draw a preview: {proc.stderr.decode(errors='replace')[:200]}")
    if produced != dst:
        produced.replace(dst)
