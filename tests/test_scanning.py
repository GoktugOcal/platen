"""v0.5 scanning: sources and the feeder, paper size, page tools, blank pages,
output formats and presets."""
from __future__ import annotations

import io
import os
import stat
import zipfile

import pytest
from pypdf import PdfReader

from app.db import Database
from app.devices.scanners import (
    SaneScannerBackend,
    ScannerError,
    ScanOptions,
    parse_capabilities,
    source_kind,
)
from app.imaging import PageImage, build_output, content_box, is_blank, rotate_crop

from .conftest import login, wait_for

HP_OPTIONS = """
All options specific to device `airscan:e0:HP LaserJet MFP M234dw':
  Standard:
    --resolution 200|300|600dpi [300]
    --mode Color|Gray [Color]
    --source Flatbed [Flatbed]
  Geometry:
    -l 0..215.9mm [0]
    -t 0..297.011mm [0]
    -x 0..215.9mm [215.9]
    -y 0..297.011mm [297.011]
"""


# --- scanner options -------------------------------------------------------

def test_scan_area_and_paper_sizes():
    caps = parse_capabilities(HP_OPTIONS)
    assert (caps.max_width_mm, caps.max_height_mm) == (215.9, 297.011)
    assert caps.paper_sizes() == ["a4", "letter", "a5"]      # Legal does not fit the glass
    assert caps.area("a4") == (210.0, 297.0)
    assert caps.area(None) == (None, None)
    assert not caps.has_feeder and caps.default_source() == "Flatbed"
    assert parse_capabilities("--resolution 300dpi\n").paper_sizes() == []


def test_source_kinds():
    assert source_kind("Flatbed") == "flatbed"
    assert source_kind(None) == "flatbed"
    assert source_kind("ADF") == "feeder"
    assert source_kind("Automatic Document Feeder") == "feeder"
    assert source_kind("ADF Duplex") == "duplex"


def test_scanimage_command():
    cmd = SaneScannerBackend._command("dev", ScanOptions(300, "Gray", "ADF", 210, 297))
    assert cmd[cmd.index("--source") + 1] == "ADF"
    assert cmd[cmd.index("-x") + 1] == "210" and cmd[cmd.index("-y") + 1] == "297"
    plain = SaneScannerBackend._command("dev", ScanOptions(200, "Color"))
    assert "--source" not in plain and "-x" not in plain


def _fake_scanimage(tmp_path, monkeypatch, script: str):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "scanimage"
    exe.write_text("#!/bin/sh\n" + script)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def test_feeder_batch_with_scanimage(tmp_path, monkeypatch):
    # Writes two pages to the --batch pattern, like scanimage does, then exits 0.
    _fake_scanimage(tmp_path, monkeypatch, """
for arg in "$@"; do case "$arg" in --batch=*) pattern="${arg#--batch=}";; esac; done
for n in 1 2; do printf 'jpeg' > "$(printf "$pattern" "$n")"; done
echo "scanimage: sane_start: Document feeder out of documents" >&2
exit 0
""")
    pages = SaneScannerBackend().scan_batch("dev", ScanOptions(200, "Gray", "ADF"),
                                            tmp_path / "out")
    assert [p.name for p in pages] == ["batch-0001.jpg", "batch-0002.jpg"]


def test_empty_feeder_message(tmp_path, monkeypatch):
    _fake_scanimage(tmp_path, monkeypatch, """
echo "scanimage: sane_start: Document feeder out of documents" >&2
exit 7
""")
    with pytest.raises(ScannerError, match="feeder is empty"):
        SaneScannerBackend().scan_batch("dev", ScanOptions(200, "Gray", "ADF"), tmp_path / "o")


# --- imaging ---------------------------------------------------------------

def _image(path, size=(400, 600), ink=True):
    from PIL import Image, ImageDraw

    img = Image.new("L", size, 250)
    if ink:
        ImageDraw.Draw(img).rectangle((100, 100, 300, 140), fill=20)
    img.save(path, "JPEG", dpi=(100, 100))
    return path


def test_rotate_crop_follows_the_page():
    box = (0.1, 0.2, 0.5, 0.6)
    assert rotate_crop(box, 90) == pytest.approx((0.4, 0.1, 0.8, 0.5))
    assert rotate_crop(box, 360) == box
    assert rotate_crop(rotate_crop(box, 90), 270) == pytest.approx(box)
    assert rotate_crop(None, 90) is None


def test_blank_detection(tmp_path):
    assert is_blank(_image(tmp_path / "blank.jpg", ink=False), 100)
    assert not is_blank(_image(tmp_path / "text.jpg"), 100)
    # A few specks of dust are still blank.
    from PIL import Image, ImageDraw

    img = Image.new("L", (850, 1100), 245)
    draw = ImageDraw.Draw(img)
    for x in range(100, 800, 100):
        draw.point((x, 500), fill=0)
    img.save(tmp_path / "dust.jpg", "JPEG")
    assert is_blank(tmp_path / "dust.jpg", 100)


def test_content_box(tmp_path):
    page = PageImage(_image(tmp_path / "p.jpg"))
    left, top, right, bottom = content_box(page, 100, padding=0)
    assert (left, top, right, bottom) == pytest.approx((0.25, 1 / 6, 0.75, 141 / 600), abs=0.02)
    assert content_box(PageImage(_image(tmp_path / "e.jpg", ink=False)), 100) is None


def test_build_output_formats(tmp_path):
    a, b = _image(tmp_path / "a.jpg"), _image(tmp_path / "b.jpg")
    pages = [PageImage(a, rotation=90), PageImage(b, crop=(0, 0, 0.5, 0.5))]

    pdf = build_output(pages, tmp_path / "scan", "pdf", dpi=100)
    reader = PdfReader(pdf)
    sizes = [(round(float(p.mediabox.width)), round(float(p.mediabox.height)))
             for p in reader.pages]
    assert sizes == [(432, 288), (144, 216)]       # rotated, then cropped to a quarter

    one = build_output(pages[:1], tmp_path / "single", "jpeg", dpi=100)
    assert one.name == "single.jpg"
    from PIL import Image

    assert Image.open(one).size == (600, 400)

    archive = build_output(pages, tmp_path / "set", "png", dpi=100)
    assert archive.suffix == ".zip"
    with zipfile.ZipFile(archive) as zf:
        assert zf.namelist() == ["set-page-001.png", "set-page-002.png"]
    assert not list(tmp_path.glob(".render-*"))      # work files are cleaned up

    # Untouched pages at original quality are embedded as they are.
    untouched = build_output([PageImage(a)], tmp_path / "raw", "jpeg")
    assert untouched.read_bytes() == a.read_bytes()


# --- sessions through the API ------------------------------------------------

def start(client, **body):
    r = client.post("/api/scan", json={"scanner": "fake:scanner", "dpi": 150, **body})
    assert r.status_code == 201, r.text
    return r.json()


def test_capabilities_api(client):
    caps = client.get("/api/scanners/capabilities", params={"device": "fake:scanner"}).json()
    assert caps["sources"] == ["Flatbed", "ADF", "ADF Duplex"]
    assert caps["paper_sizes"] == ["a4", "letter", "legal", "a5"]


def test_feeder_session(client, scanners):
    job = start(client, source="ADF Duplex", paper_size="legal")
    assert job["scan_source"] == "ADF Duplex" and job["paper_size"] == "legal"
    pages = client.post(f"/api/scan/{job['id']}/feeder").json()
    assert len(pages) == 6                           # 3 sheets, both sides
    assert (scanners.last_options.width_mm, scanners.last_options.height_mm) == (215.9, 355.6)
    # One sheet at a time makes no sense for two-sided scans.
    assert client.post(f"/api/scan/{job['id']}/pages").status_code == 409

    scanners.feeder_sheets = 0
    r = client.post(f"/api/scan/{job['id']}/feeder")
    assert r.status_code == 502 and "feeder is empty" in r.json()["detail"]

    assert client.post(f"/api/scan/{job['id']}/finish").status_code == 202
    assert wait_for(client, job["id"])["pages"] == 6


def test_flatbed_feeder_call_scans_one_page(client):
    job = start(client)
    assert job["scan_source"] == "Flatbed"
    assert len(client.post(f"/api/scan/{job['id']}/feeder").json()) == 1


def test_session_validation(client):
    r = client.post("/api/scan", json={"scanner": "fake:scanner", "source": "Tray 9"})
    assert r.status_code == 400 and "Source" in r.json()["detail"]
    r = client.post("/api/scan", json={"scanner": "fake:scanner", "paper_size": "b0"})
    assert r.status_code == 400
    assert client.post("/api/scan", json={}).status_code == 400


def test_page_tools(client):
    job_id = start(client)["id"]
    p1, p2, p3 = (client.post(f"/api/scan/{job_id}/pages").json() for _ in range(3))

    rotated = client.post(f"/api/scan/{job_id}/pages/{p1['id']}/rotate", json={}).json()
    assert rotated["rotation"] == 90 and rotated["thumbnail_url"] != p1["thumbnail_url"]
    left = client.post(f"/api/scan/{job_id}/pages/{p1['id']}/rotate",
                       json={"degrees": -90}).json()
    assert left["rotation"] == 0
    assert client.post(f"/api/scan/{job_id}/pages/{p1['id']}/rotate",
                       json={"degrees": 45}).status_code == 400
    client.post(f"/api/scan/{job_id}/pages/{p1['id']}/rotate", json={"degrees": 90})

    cropped = client.post(f"/api/scan/{job_id}/pages/{p2['id']}/crop",
                          json={"left": 0, "top": 0, "right": 0.5, "bottom": 0.5}).json()
    assert cropped["crop"] == [0, 0, 0.5, 0.5]
    auto = client.post(f"/api/scan/{job_id}/pages/{p3['id']}/crop", json={"auto": True}).json()
    assert auto["crop"] is not None
    reset = client.post(f"/api/scan/{job_id}/pages/{p3['id']}/crop", json={}).json()
    assert reset["crop"] is None
    assert client.post(f"/api/scan/{job_id}/pages/{p3['id']}/crop",
                       json={"left": 0.5, "top": 0, "right": 0.2, "bottom": 1}).status_code == 400
    assert client.post(f"/api/scan/{job_id}/pages/{p3['id']}/crop",
                       json={"left": 0.5}).status_code == 400

    order = [p3["id"], p1["id"], p2["id"]]
    assert [p["id"] for p in client.put(f"/api/scan/{job_id}/pages",
                                        json={"pages": order}).json()] == order
    assert client.put(f"/api/scan/{job_id}/pages", json={"pages": order[:2]}).status_code == 400

    client.post(f"/api/scan/{job_id}/finish")
    assert wait_for(client, job_id)["status"] == "done"
    reader = PdfReader(io.BytesIO(client.get(f"/api/jobs/{job_id}/file").content))
    sizes = [(round(float(p.mediabox.width)), round(float(p.mediabox.height)))
             for p in reader.pages]
    portrait, landscape = sizes[0], sizes[1]
    assert portrait[0] < portrait[1] and landscape[0] > landscape[1]   # p1 is turned
    assert sizes[2] == (round(portrait[0] / 2), round(portrait[1] / 2))  # p2 is cropped


def test_blank_pages(client, scanners):
    job_id = start(client)["id"]
    scanners.blank_scans = {scanners.scans + 2}
    pages = [client.post(f"/api/scan/{job_id}/pages").json() for _ in range(3)]
    assert [p["blank"] for p in pages] == [False, True, False]
    client.post(f"/api/scan/{job_id}/finish", json={"skip_blank": True})
    done = wait_for(client, job_id)
    assert done["pages"] == 2 and done["skip_blank"] is True

    job_id = start(client)["id"]
    scanners.blank_scans = {scanners.scans + 1}
    client.post(f"/api/scan/{job_id}/pages")
    r = client.post(f"/api/scan/{job_id}/finish", json={"skip_blank": True})
    assert r.status_code == 409 and "blank" in r.json()["detail"]


def test_output_formats(client):
    job_id = start(client)["id"]
    client.post(f"/api/scan/{job_id}/pages")
    client.post(f"/api/scan/{job_id}/finish", json={"format": "jpeg", "quality": 40})
    job = wait_for(client, job_id)
    assert job["filename"].endswith(".jpg") and job["quality"] == 40
    assert client.get(f"/api/jobs/{job_id}/file").content[:3] == b"\xff\xd8\xff"

    job_id = start(client)["id"]
    for _ in range(2):
        client.post(f"/api/scan/{job_id}/pages")
    client.post(f"/api/scan/{job_id}/finish", json={"format": "png"})
    job = wait_for(client, job_id)
    assert job["filename"].endswith(".zip")
    with zipfile.ZipFile(io.BytesIO(client.get(f"/api/jobs/{job_id}/file").content)) as zf:
        assert len(zf.namelist()) == 2
    assert "Download ZIP" in client.get(f"/jobs/{job_id}").text

    job_id = start(client)["id"]
    client.post(f"/api/scan/{job_id}/pages")
    assert client.post(f"/api/scan/{job_id}/finish", json={"format": "tiff"}).status_code == 400
    assert client.post(f"/api/scan/{job_id}/finish", json={"quality": 99}).status_code == 400


# --- presets ---------------------------------------------------------------

def test_presets(client, scanners):
    job_id = start(client, source="ADF", paper_size="a4", dpi=300, mode="Color")["id"]
    client.post(f"/api/scan/{job_id}/feeder")
    r = client.post(f"/api/scan/{job_id}/finish",
                    json={"format": "jpeg", "skip_blank": True, "save_preset": "Letters"})
    assert r.status_code == 202, r.text
    [preset] = client.get("/api/presets").json()
    assert preset["name"] == "Letters" and preset["dpi"] == 300 and preset["scan_source"] == "ADF"
    assert preset["output_format"] == "jpeg" and preset["skip_blank"] and not preset["shared"]

    job = client.post("/api/scan", json={"preset": preset["id"]}).json()
    assert (job["dpi"], job["color_mode"], job["scan_source"], job["paper_size"]) == \
        (300, "Color", "ADF", "a4")
    page = client.get(f"/scan/{job['id']}").text
    assert 'value="jpeg" selected' in page and "preset <strong>Letters</strong>" in page

    # Names are unique per owner.
    client.post(f"/api/scan/{job['id']}/feeder")
    r = client.post(f"/api/scan/{job['id']}/finish", json={"save_preset": "letters"})
    assert r.status_code == 409

    # UI: start from the preset and delete it.
    r = client.post(f"/scan/presets/{preset['id']}/start", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/scan/")
    assert "Letters" in client.get("/scan").text
    client.post(f"/scan/presets/{preset['id']}/delete")
    assert client.get("/api/presets").json() == []


def test_shared_presets_and_permissions(client):
    job_id = start(client)["id"]
    client.post(f"/api/scan/{job_id}/pages")
    client.post(f"/api/scan/{job_id}/finish", json={"save_preset": "Office", "share_preset": True})
    job_id = start(client)["id"]
    client.post(f"/api/scan/{job_id}/pages")
    client.post(f"/api/scan/{job_id}/finish", json={"save_preset": "Mine"})
    presets = {p["name"]: p for p in client.get("/api/presets").json()}
    assert presets["Office"]["shared"] and not presets["Mine"]["shared"]

    client.post("/api/users", json={"username": "bob", "password": "bob-password-1"})
    login(client, "bob", "bob-password-1")
    assert [p["name"] for p in client.get("/api/presets").json()] == ["Office"]
    assert client.post("/api/scan", json={"preset": presets["Mine"]["id"]}).status_code == 404
    assert client.delete(f"/api/presets/{presets['Office']['id']}").status_code == 403
    job = client.post("/api/scan", json={"preset": presets["Office"]["id"]}).json()
    client.post(f"/api/scan/{job['id']}/pages")
    r = client.post(f"/api/scan/{job['id']}/finish", json={"save_preset": "X", "share_preset": True})
    assert r.status_code == 403


# --- UI --------------------------------------------------------------------

def test_scan_ui_page_tools(client):
    page = client.get("/scan").text
    assert "Document feeder, both sides" in page and "Paper size" in page

    r = client.post("/scan", data={"device": "fake:scanner", "dpi": "150", "mode": "Gray",
                                   "source": "ADF", "paper_size": "a4"}, follow_redirects=False)
    url = r.headers["location"]
    batch = client.post(f"{url}/feeder", headers={"HX-Request": "true"}).text
    assert "Page 3" in batch and "One sheet" in batch
    job_id = url.rsplit("/", 1)[-1]
    ids = [p.id for p in client.app.state.db.list_pages(job_id)]

    assert "Page 1" in client.post(f"{url}/pages/{ids[0]}/rotate").text
    client.post(f"{url}/pages/{ids[0]}/move", data={"offset": "1"})
    assert [p.id for p in client.app.state.db.list_pages(job_id)][:2] == [ids[1], ids[0]]
    client.post(f"{url}/pages/order", data={"page": list(reversed(ids))})
    assert [p.id for p in client.app.state.db.list_pages(job_id)] == list(reversed(ids))

    crop_page = client.get(f"{url}/pages/{ids[1]}/crop")
    assert crop_page.status_code == 200 and "data-cropper" in crop_page.text
    assert client.get(f"{url}/pages/{ids[1]}/preview").headers["content-type"] == "image/jpeg"
    r = client.post(f"{url}/pages/{ids[1]}/crop", data={"action": "apply", "left": "0.1",
                    "top": "0.1", "right": "0.9", "bottom": "0.5"}, follow_redirects=False)
    assert r.status_code == 303
    assert client.app.state.db.get_page(job_id, ids[1]).crop_box == (0.1, 0.1, 0.9, 0.5)
    r = client.post(f"{url}/pages/{ids[1]}/crop", data={"action": "apply", "left": "0.9",
                    "top": "0.1", "right": "0.1", "bottom": "0.5"})
    assert r.status_code == 400 and "crop area" in r.text
    client.post(f"{url}/pages/{ids[1]}/crop", data={"action": "reset"})
    assert client.app.state.db.get_page(job_id, ids[1]).crop is None
    client.post(f"{url}/pages/{ids[1]}/crop", data={"action": "auto"})
    assert client.app.state.db.get_page(job_id, ids[1]).crop is not None

    r = client.post(f"{url}/finish", data={"format": "pdf", "quality": "60",
                                           "save_preset": "1", "preset_name": "Feeder A4"},
                    follow_redirects=False)
    assert r.status_code == 303
    done = wait_for(client, job_id)
    assert done["pages"] == 3 and done["quality"] == 60
    assert [p["name"] for p in client.get("/api/presets").json()] == ["Feeder A4"]


def test_migration_adds_scanning_columns(tmp_path):
    if os.environ.get("PLATEN_TEST_DATABASE_URL"):
        pytest.skip("SQLite only")
    from sqlalchemy import inspect, text

    db = Database(f"sqlite:///{tmp_path / 'old.db'}")
    with db.engine.begin() as conn:       # make it look like a v0.4 database
        for column in ("scan_source", "paper_size", "output_format", "quality",
                       "skip_blank", "preset_id"):
            conn.execute(text(f"ALTER TABLE job DROP COLUMN {column}"))
        for column in ("rotation", "crop", "blank"):
            conn.execute(text(f"ALTER TABLE scanpage DROP COLUMN {column}"))
        conn.execute(text("UPDATE schema_version SET version = 1"))
    db.engine.dispose()

    db = Database(f"sqlite:///{tmp_path / 'old.db'}")
    columns = {c["name"] for c in inspect(db.engine).get_columns("scanpage")}
    assert {"rotation", "crop", "blank"} <= columns
    assert "skip_blank" in {c["name"] for c in inspect(db.engine).get_columns("job")}
