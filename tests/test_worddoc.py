"""Word copies of a package's resume and cover letter: made by code from the HTML, only when you ask."""
import os
import time

import docx
import pytest
from fastapi.testclient import TestClient

from jobhunt import db, paths, profile, render, worddoc
from jobhunt.web.app import create_app

from conftest import TAILOR_REPLY

SAME_ORIGIN = {"origin": "http://127.0.0.1:8765"}


def _html(candidate_contact=None):
    contact = candidate_contact or profile.load_contact()
    data = render.normalise_tailor(TAILOR_REPLY)
    return (render.resume_html(contact, data["resume"]),
            render.cover_letter_html(contact, "Lumen Analytics", "Backend Engineer", data["cover_letter"]))


def _texts(path):
    d = docx.Document(str(path))
    return [(p.style.name, p.text) for p in d.paragraphs]


def test_resume_keeps_its_layout(candidate, tmp_path):
    resume, _ = _html()
    out = worddoc.html_to_docx(resume, tmp_path / "r.docx", "resume")
    paras = _texts(out)
    text = [t for _, t in paras]
    assert text[0] == "ALEX TAN"
    assert "alex.tan.test@example.com" in text[1] and " | " in text[1]
    assert "EXPERIENCE" in text and "EDUCATION" in text
    assert "Shipwise Pte Ltd\tSingapore" in text  # employer left, place right (a right tab stop)
    assert "Senior Backend Engineer\tMar 2023 - Present" in text
    bullets = [t for s, t in paras if s == "List Bullet"]
    assert any("1.8M events/day" in b for b in bullets)
    assert any(t.startswith("Technical: Python") for t in text)
    d = docx.Document(str(out))
    sec = d.sections[0]
    assert round(sec.page_width.mm) == 210 and round(sec.left_margin.mm) == 17  # A4, the template's margins
    assert d.styles["Normal"].font.name == "Times New Roman"


def test_cover_letter_keeps_its_blocks(candidate, tmp_path):
    _, letter = _html()
    text = [t for _, t in _texts(worddoc.html_to_docx(letter, tmp_path / "c.docx", "cover_letter"))]
    assert text[0] == "Alex Tan"
    assert text[3] == "Hiring Team\nLumen Analytics\nRe: Backend Engineer"
    assert "Dear Hiring Team," in text
    assert text[-1].startswith("Sincerely,") and text[-1].endswith("Alex Tan")


def test_a_hand_edited_file_still_converts(tmp_path):
    html = "<html><body><h2>Extra</h2><p>A <b>bold</b> and <i>italic</i> line.</p><div><span>loose</span></div></body></html>"
    d = docx.Document(str(worddoc.html_to_docx(html, tmp_path / "x.docx", "resume")))
    assert [p.text for p in d.paragraphs] == ["EXTRA", "A bold and italic line.", "loose"]
    runs = {r.text: (r.bold, r.italic) for r in d.paragraphs[1].runs}
    assert runs["bold"] == (True, None) and runs["italic"] == (None, True)


def _package():
    resume, letter = _html()
    folder = render.make_job_folder("Lumen Analytics", "Backend Engineer")
    (folder / "resume.html").write_text(resume, encoding="utf-8")
    (folder / "cover_letter.html").write_text(letter, encoding="utf-8")
    (folder / "resume.pdf").write_bytes(b"%PDF-1.4 stand-in")
    job_id = db.add_job(source="demo", url="https://x/1", company="Lumen Analytics", role="Backend Engineer",
                        folder=folder.name, state="Ready")
    return job_id, folder


def test_copies_are_made_replaced_and_marked_out_of_date(candidate):
    _, folder = _package()
    assert worddoc.copies(folder) == {"files": [], "stale": False, "missing": True}
    assert worddoc.make_copies(folder) == ["resume.docx", "cover_letter.docx"]
    info = worddoc.copies(folder)
    assert [f["name"] for f in info["files"]] == ["resume.docx", "cover_letter.docx"] and not info["stale"]
    assert not list(folder.glob("*.new.docx"))
    earlier = time.time() - 60  # Rebuild PDFs (or a hand edit) rewrote the HTML after the copy was made
    os.utime(folder / "resume.docx", (earlier, earlier))
    assert worddoc.copies(folder)["stale"]
    worddoc.make_copies(folder)
    assert not worddoc.copies(folder)["stale"]


def test_download_name_says_whose_and_for_what(candidate):
    job = {"company": 'Lumen/Analytics: "SG"'}
    assert worddoc.download_name(job, "resume.docx") == "Alex Tan - Resume - Lumen Analytics SG .docx".replace(" .", ".")
    assert worddoc.download_name(job, "cover_letter.docx").startswith("Alex Tan - Cover letter - ")


@pytest.fixture
def client(data_dir):
    with TestClient(create_app(8765), base_url="http://127.0.0.1:8765") as c:
        yield c


def test_job_page_offers_word_copies_with_the_warning(client, candidate):
    job_id, _ = _package()
    page = client.get(f"/jobs/{job_id}").text
    assert f'action="/jobs/{job_id}/word"' in page and "Make Word copies" in page
    assert "JobHunt itself always sends the PDFs" in page


def test_making_and_downloading_word_copies(client, candidate):
    job_id, folder = _package()
    r = client.post(f"/jobs/{job_id}/word", headers=SAME_ORIGIN, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert (folder / "resume.docx").is_file() and (folder / "cover_letter.docx").is_file()
    assert "Made Word copies" in db.get_job(job_id)["history"]
    page = client.get(f"/jobs/{job_id}").text
    assert f"/files/{job_id}/resume.docx" in page and "Make them again" in page
    got = client.get(f"/files/{job_id}/resume.docx")
    assert got.status_code == 200 and got.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "attachment" in got.headers["content-disposition"] and "Alex%20Tan" in got.headers["content-disposition"] \
        or "Alex Tan" in got.headers["content-disposition"]
    assert got.content[:2] == b"PK"  # a real .docx (a zip)


def test_no_word_copies_without_a_resume(client, candidate):
    job_id = db.add_job(source="demo", url="https://x/2", company="Acme", role="Engineer", state="Ready")
    r = client.post(f"/jobs/{job_id}/word", headers=SAME_ORIGIN, follow_redirects=False)
    assert "err=" in r.headers["location"]
