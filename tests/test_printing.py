"""v0.6 printing: options from the printer, preview, several files, HEIC,
reprint, hold and release, presets."""
from __future__ import annotations

import io
import os
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader

from app.db import Database
from app.devices import PrinterInfo
from app.devices.printers import caps_from_attrs, media_label, media_size_mm, sort_media
from app.main import create_app
from app.models import utcnow
from app.pdf import detect_type, heic_supported

from .conftest import login, make_settings, pdf_bytes, wait_for

HP_ATTRS = {
    "media-supported": ["om_small-photo_100x150mm", "na_index-4x6_4x6in", "iso_a4_210x297mm",
                        "iso_a5_148x210mm", "na_legal_8.5x14in", "na_letter_8.5x11in",
                        "custom_min_89.91x147.99mm", "custom_max_8.5x14in"],
    "media-default": "iso_a4_210x297mm",
    "media-ready": ["iso_a4_210x297mm", "iso_a5_148x210mm"],
    "print-quality-supported": [3, 4, 5],
    "print-quality-default": 4,
    "number-up-supported": [1, 2, 4, 6, 9, 16],
    "sides-supported": ["one-sided", "two-sided-long-edge", "two-sided-short-edge"],
    "print-color-mode-supported": ["monochrome"],
}


def png_bytes(size=(300, 200), color="red", mode="RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, "PNG")
    return buf.getvalue()


def heic_bytes() -> bytes:
    import pillow_heif

    pillow_heif.register_heif_opener()
    buf = io.BytesIO()
    Image.new("RGB", (320, 240), "blue").save(buf, "HEIF")
    return buf.getvalue()


def add_mono_printer(printers) -> None:
    printers.printers["Mono"] = PrinterInfo(name="Mono", uri="ipp://mono/ipp/print",
                                            label="Mono laser", state="idle")


def post_print(client, files=None, **data):
    files = files or [("file", ("doc.pdf", pdf_bytes(1)))]
    return client.post("/api/print", files=files, data={"printer": "Fake_Printer", **data})


# --- capabilities --------------------------------------------------------------

def test_media_names_and_capabilities():
    assert media_label("iso_a4_210x297mm") == "A4"
    assert media_label("na_letter_8.5x11in") == "Letter"
    assert media_label("om_16k_184x260mm") == "16K (184 × 260 mm)"
    assert media_size_mm("na_letter_8.5x11in") == pytest.approx((215.9, 279.4))
    assert media_size_mm("weird") is None
    assert sort_media(["iso_a5_148x210mm", "custom_min_1x2mm", "na_letter_8.5x11in",
                       "iso_a4_210x297mm"]) == [
        "iso_a4_210x297mm", "na_letter_8.5x11in", "iso_a5_148x210mm"]

    caps = caps_from_attrs(HP_ATTRS)
    assert caps.media[:3] == ["iso_a4_210x297mm", "na_letter_8.5x11in", "na_legal_8.5x14in"]
    assert not any(m.startswith("custom_") for m in caps.media)
    assert caps.qualities == ["draft", "normal", "high"] and caps.quality_default == "normal"
    assert caps.number_up == [1, 2, 4, 6, 9, 16]
    assert caps.duplex and not caps.color
    # A printer that reports nothing still gets the CUPS-side options.
    bare = caps_from_attrs({})
    assert bare.media == [] and bare.qualities == [] and bare.number_up[:3] == [1, 2, 4]


def test_capabilities_api(client):
    caps = client.get("/api/printers/Fake_Printer/capabilities").json()
    assert caps["media"][0] == {"name": "iso_a4_210x297mm", "label": "A4", "loaded": True}
    assert caps["qualities"] == ["draft", "normal", "high"]
    assert caps["color"] and caps["duplex"]
    assert client.get("/api/printers/Nope/capabilities").status_code == 404


# --- options -------------------------------------------------------------------

def test_print_options_sent_to_cups(client, printers):
    r = post_print(client, [("file", ("report.pdf", pdf_bytes(5)))], media="na_letter_8.5x11in",
                   orientation="landscape", scaling="fit", number_up="2", quality="high",
                   duplex="two-sided-short-edge")
    assert r.status_code == 202, r.text
    job = wait_for(client, r.json()["id"])
    assert job["status"] == "done"
    assert job["document_pages"] == 5
    assert job["pages"] == 3                  # 5 pages, 2 per sheet
    assert printers.jobs[job["cups_job_id"]]["options"] == {
        "copies": "1", "sides": "two-sided-short-edge", "media": "na_letter_8.5x11in",
        "orientation-requested": "4", "print-scaling": "fit", "number-up": "2",
        "print-quality": "5",
    }


def test_print_option_validation(client, printers):
    add_mono_printer(printers)
    assert post_print(client, media="iso_a3_297x420mm").status_code == 400
    assert post_print(client, number_up="3").status_code == 400
    assert post_print(client, quality="photo").status_code == 400
    assert post_print(client, orientation="sideways").status_code == 400
    assert post_print(client, scaling="stretch").status_code == 400
    r = post_print(client, printer="Mono", color_mode="color")
    assert r.status_code == 400 and "black and white" in r.json()["detail"]
    r = post_print(client, printer="Mono", duplex="two-sided-long-edge")
    assert r.status_code == 400 and "both sides" in r.json()["detail"]
    assert client.get("/api/jobs").json() == []


def test_options_fragment_follows_the_printer(client, printers):
    add_mono_printer(printers)
    html = client.get("/print").text
    assert 'value="na_letter_8.5x11in"' in html and "A4 · loaded" in html
    assert 'value="two-sided-long-edge"' in html and 'value="color"' in html
    mono = client.get("/print/options", params={"printer": "Mono", "number_up": "4",
                                                "media": "iso_a5_148x210mm"}).text
    assert 'value="two-sided-long-edge"' not in mono and 'value="color"' not in mono
    assert 'value="4" selected' in mono and 'value="iso_a5_148x210mm" selected' in mono


# --- several files and HEIC ----------------------------------------------------

def test_several_files_become_one_pdf(client, printers):
    files = [("file", ("a.pdf", pdf_bytes(2))), ("file", ("photo.png", png_bytes())),
             ("file", ("b.pdf", pdf_bytes(1))),
             ("file", ("alpha.png", png_bytes(mode="RGBA", color=(0, 0, 0, 0))))]
    r = post_print(client, files, media="iso_a5_148x210mm")
    assert r.status_code == 202, r.text
    job = wait_for(client, r.json()["id"])
    assert job["status"] == "done" and job["pages"] == 5
    assert job["filename"] == "a.pdf + 3 more"
    path = printers.jobs[job["cups_job_id"]]["path"]
    assert path.endswith("input.pdf")
    reader = PdfReader(path)
    assert len(reader.pages) == 5
    photo_page = reader.pages[2].mediabox       # the photo got an A5 page
    assert round(float(photo_page.width) / 72 * 25.4) in (148, 210)
    leftovers = sorted(p.name for p in os.scandir(os.path.dirname(path)))
    assert leftovers == ["input.pdf"]


def test_several_files_only_pdfs_and_photos(client):
    files = [("file", ("a.pdf", pdf_bytes(1))), ("file", ("notes.txt", b"hello\n"))]
    r = post_print(client, files)
    assert r.status_code == 415 and "notes.txt" in r.json()["detail"]
    too_many = [("file", (f"{i}.pdf", pdf_bytes(1))) for i in range(21)]
    assert post_print(client, too_many).status_code == 400
    assert client.get("/api/jobs").json() == []


@pytest.mark.skipif(not heic_supported(), reason="pillow-heif not installed")
def test_heic_photos(client, printers):
    data = heic_bytes()
    assert detect_type(data[:64]) == "heic"
    r = post_print(client, [("file", ("IMG_0001.HEIC", data))])
    assert r.status_code == 202, r.text
    job = wait_for(client, r.json()["id"])
    assert job["status"] == "done" and job["pages"] == 1
    path = printers.jobs[job["cups_job_id"]]["path"]
    assert path.endswith("input.jpg")
    with Image.open(path) as img:
        assert img.format == "JPEG" and img.size == (320, 240)
    # ... and mixed with other files.
    r = post_print(client, [("file", ("IMG_0002.heic", data)), ("file", ("a.pdf", pdf_bytes(1)))])
    job = wait_for(client, r.json()["id"])
    assert job["status"] == "done" and job["pages"] == 2


# --- preview ---------------------------------------------------------------------

def test_preview_then_print(client, printers):
    r = client.post("/print", files={"file": ("report.pdf", pdf_bytes(3))},
                    data={"printer": "Fake_Printer", "action": "preview"},
                    follow_redirects=False)
    assert r.status_code == 303
    url = r.headers["location"]
    job_id = url.rsplit("/", 1)[-1]
    assert url == f"/print/{job_id}"
    assert client.get(f"/api/jobs/{job_id}").json()["status"] == "open"
    assert printers.jobs == {}                    # nothing printed yet

    html = client.get(url).text
    assert "3 pages" in html and f"/print/{job_id}/pages/3" in html
    thumb = client.get(f"/print/{job_id}/pages/2")
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"
    assert Image.open(io.BytesIO(thumb.content)).width == 400
    assert client.get(f"/print/{job_id}/pages/4").status_code == 404
    assert client.get(f"/api/print/{job_id}/pages/1").status_code == 200
    # The job list links an open preview to its preview page.
    assert f'href="/print/{job_id}"' in client.get("/jobs").text
    assert client.get(f"/jobs/{job_id}", follow_redirects=False).headers["location"] == url

    r = client.post(f"/print/{job_id}/submit",
                    data={"printer": "Fake_Printer", "copies": "2", "number_up": "4",
                          "duplex": "one-sided"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/jobs/{job_id}"
    job = wait_for(client, job_id)
    assert job["status"] == "done" and job["pages"] == 1 and job["copies"] == 2
    assert printers.jobs[job["cups_job_id"]]["options"]["number-up"] == "4"
    # A printed job shows its pages and can no longer be submitted from the preview.
    assert f"/print/{job_id}/pages/1" in client.get(f"/jobs/{job_id}").text
    again = client.post(f"/print/{job_id}/submit", data={"printer": "Fake_Printer"})
    assert again.status_code == 409


def test_preview_errors_keep_the_preview(client):
    r = client.post("/print", files={"file": ("a.pdf", pdf_bytes(1))},
                    data={"printer": "Fake_Printer", "action": "preview"})
    job_id = str(r.url).rsplit("/", 1)[-1]
    r = client.post(f"/print/{job_id}/submit", data={"printer": "Fake_Printer", "copies": "0"})
    assert r.status_code == 400 and "Copies must be" in r.text and "Preview" in r.text
    assert client.get(f"/api/jobs/{job_id}").json()["status"] == "open"


def test_discard_preview(client, settings):
    r = client.post("/print", files={"file": ("a.pdf", pdf_bytes(1))},
                    data={"printer": "Fake_Printer", "action": "preview"})
    job_id = str(r.url).rsplit("/", 1)[-1]
    assert "In preview" in client.get("/print").text
    r = client.post(f"/print/{job_id}/discard", follow_redirects=False)
    assert r.status_code == 303
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "cancelled" and job["has_file"] is False
    assert not (settings.jobs_dir / job_id).exists()


def test_text_has_no_preview(client):
    r = client.post("/print", files={"file": ("notes.txt", b"hello\n")},
                    data={"printer": "Fake_Printer", "action": "preview"})
    assert r.status_code == 200 and "no preview" in r.text
    job_id = str(r.url).rsplit("/", 1)[-1]
    assert client.get(f"/print/{job_id}/pages/1").status_code == 404


def test_office_preview_converts_first(tmp_path, printers, scanners):
    from .test_delivery import DOCX, fake_soffice

    fixture = tmp_path / "fixture.pdf"
    fixture.write_bytes(pdf_bytes(2))
    soffice = fake_soffice(tmp_path, f'cp "{fixture}" "$outdir/${{name%.*}}.pdf"')
    with TestClient(create_app(make_settings(tmp_path, libreoffice=soffice),
                               printers, scanners)) as c:
        login(c)
        r = c.post("/print", files={"file": ("letter.docx", DOCX)},
                   data={"printer": "Fake_Printer", "action": "preview"})
        assert r.status_code == 200 and "2 pages" in r.text
        job_id = str(r.url).rsplit("/", 1)[-1]
        assert c.get(f"/print/{job_id}/pages/2").status_code == 200
        c.post(f"/print/{job_id}/submit", data={"printer": "Fake_Printer"})
        job = wait_for(c, job_id)
        assert job["status"] == "done" and job["pages"] == 2
        assert printers.jobs[job["cups_job_id"]]["path"].endswith("converted.pdf")


# --- hold and release ------------------------------------------------------------

def test_hold_and_release(client, printers):
    r = post_print(client, [("file", ("secret.pdf", pdf_bytes(2)))], hold="true")
    job = r.json()
    assert r.status_code == 202 and job["status"] == "held" and job["held_at"]
    assert job["document_pages"] == 2         # counted at upload, shown while held
    assert printers.jobs == {}
    html = client.get("/print").text
    assert "Waiting for you to release" in html and "secret.pdf" in html
    assert "Release and print" in client.get(f"/jobs/{job['id']}").text
    assert "2 pages" in html

    r = client.post(f"/jobs/{job['id']}/release", data={"next": "/print"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/print"
    done = wait_for(client, job["id"])
    assert done["status"] == "done" and done["pages"] == 2
    assert client.post(f"/api/jobs/{job['id']}/release").status_code == 409


def test_held_job_can_be_cancelled_and_expires(client, printers):
    services = client.app.state.services
    first = post_print(client, hold="true").json()
    assert client.post(f"/api/jobs/{first['id']}/cancel").json()["status"] == "cancelled"

    second = post_print(client, hold="true").json()
    services.db.update_job(second["id"], held_at=utcnow() - timedelta(hours=25))
    services.cleanup()
    job = client.get(f"/api/jobs/{second['id']}").json()
    assert job["status"] == "cancelled" and "not released within 24 hours" in job["error"]
    assert printers.jobs == {}


def test_only_the_owner_or_an_admin_releases(client):
    client.post("/api/users", json={"username": "bob", "password": "bob-pass-123"})
    job = post_print(client, hold="true").json()
    with TestClient(client.app) as other:
        login(other, "bob", "bob-pass-123")
        assert other.post(f"/api/jobs/{job['id']}/release").status_code == 404
        mine = post_print(other, hold="true").json()
        assert other.post(f"/api/jobs/{mine['id']}/release").status_code == 202
    assert client.post(f"/api/jobs/{job['id']}/release").status_code == 202


# --- reprint ---------------------------------------------------------------------

def test_reprint(client, printers):
    first = wait_for(client, post_print(
        client, [("file", ("report.pdf", pdf_bytes(4)))], number_up="2",
        media="iso_a4_210x297mm").json()["id"])
    r = client.post(f"/api/jobs/{first['id']}/reprint", json={"copies": 3})
    assert r.status_code == 202, r.text
    again = wait_for(client, r.json()["id"])
    assert again["status"] == "done" and again["reprint_of"] == first["id"]
    assert again["copies"] == 3 and again["pages"] == 2 and again["filename"] == "report.pdf"
    opts = printers.jobs[again["cups_job_id"]]["options"]
    assert opts["number-up"] == "2" and opts["media"] == "iso_a4_210x297mm"
    paths = {printers.jobs[j["cups_job_id"]]["path"] for j in (first, again)}
    assert len(paths) == 2                    # the reprint has its own copy of the file

    # The UI opens the preview with the old settings.
    r = client.post(f"/jobs/{first['id']}/reprint", follow_redirects=False)
    preview = r.headers["location"]
    assert preview.startswith("/print/")
    html = client.get(preview).text
    assert "an earlier job" in html and 'value="2" selected' in html


def test_reprint_needs_a_finished_job_with_its_file(client):
    held = post_print(client, hold="true").json()
    assert client.post(f"/api/jobs/{held['id']}/reprint").status_code == 409
    done = wait_for(client, post_print(client).json()["id"])
    client.app.state.services._purge(client.app.state.services.db.get_job(done["id"]))
    assert client.post(f"/api/jobs/{done['id']}/reprint").status_code == 404
    assert "Print again" not in client.get(f"/jobs/{done['id']}").text


# --- presets ---------------------------------------------------------------------

def test_print_presets(client, printers):
    r = post_print(client, number_up="2", duplex="two-sided-long-edge", hold="true",
                   save_preset="Paper saver")
    assert r.status_code == 202
    [preset] = client.get("/api/print/presets").json()
    assert preset["name"] == "Paper saver" and preset["number_up"] == 2
    assert preset["hold"] is True and preset["printer"] == "Fake_Printer"
    assert post_print(client, save_preset="paper SAVER").status_code == 409

    # Using the preset: values come from it unless given.
    r = client.post("/api/print", files={"file": ("a.pdf", pdf_bytes(4))},
                    data={"preset": str(preset["id"]), "hold": "false"})
    job = wait_for(client, r.json()["id"])
    assert job["number_up"] == 2 and job["duplex"] == "two-sided-long-edge" and job["pages"] == 2

    html = client.get(f"/print?preset={preset['id']}").text
    assert 'value="2" selected' in html and 'name="hold" value="1" checked' in html
    assert "Paper saver" in html and "2 per sheet" in html

    assert client.delete(f"/api/print/presets/{preset['id']}").status_code == 204
    assert client.get("/api/print/presets").json() == []


def test_shared_print_presets(client):
    client.post("/api/users", json={"username": "bob", "password": "bob-pass-123"})
    r = client.post("/print", files={"file": ("a.pdf", pdf_bytes(1))},
                    data={"printer": "Fake_Printer", "save_preset": "1",
                          "preset_name": "Office default", "share_preset": "1",
                          "action": "preview"})
    assert r.status_code == 200
    [shared] = client.get("/api/print/presets").json()
    assert shared["shared"] is True
    with TestClient(client.app) as bob:
        login(bob, "bob", "bob-pass-123")
        assert [p["name"] for p in bob.get("/api/print/presets").json()] == ["Office default"]
        assert bob.delete(f"/api/print/presets/{shared['id']}").status_code == 403
        r = post_print(bob, save_preset="Mine", share_preset="true")
        assert r.status_code == 403
        assert post_print(bob, save_preset="Mine").status_code == 202
        assert len(bob.get("/api/print/presets").json()) == 2
    assert [p["name"] for p in client.get("/api/print/presets").json()] == ["Office default"]


# --- database --------------------------------------------------------------------

def test_migration_adds_printing_columns(tmp_path):
    if os.environ.get("PLATEN_TEST_DATABASE_URL"):
        pytest.skip("SQLite only")
    from sqlalchemy import inspect, text

    db = Database(f"sqlite:///{tmp_path / 'old.db'}")
    new = ("media", "orientation", "scaling", "number_up", "print_quality", "document_pages",
           "held_at", "reprint_of")
    with db.engine.begin() as conn:       # make it look like a v0.5 database
        for column in new:
            conn.execute(text(f"ALTER TABLE job DROP COLUMN {column}"))
        conn.execute(text("UPDATE schema_version SET version = 2"))
    db.engine.dispose()

    db = Database(f"sqlite:///{tmp_path / 'old.db'}")
    assert set(new) <= {c["name"] for c in inspect(db.engine).get_columns("job")}
    assert "print_preset" in inspect(db.engine).get_table_names()
