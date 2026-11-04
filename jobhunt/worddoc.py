"""Word copies of a package's resume and cover letter (the job page's "Make Word copies").

Made from resume.html / cover_letter.html (the same source the PDFs come from, hand edits included) by
plain code: no AI, no tokens. The PDFs stay what JobHunt sends: Approve & apply always attaches the PDF,
Rebuild PDFs never reads or changes a Word copy, and what you change in Word stays in Word. Word lays the page
out itself, so a copy can break lines or pages a little differently from the PDF.

The HTML is read the way the templates in documents/ write it (h1 name, .contact line, h2 section headings,
.row lines with a right-hand date, bullet lists, the letter's .sender / .date / .recipient / .sign blocks);
anything else becomes plain paragraphs, so a hand-edited file still converts.
"""
import re
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString, Tag
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor

from .extract import clean_whitespace

DOCS = ("resume", "cover_letter")  # what a Word copy is made of: <name>.html -> <name>.docx
WARNING = ("Word copies are for sending or editing yourself. JobHunt itself always sends the PDFs, and changes you "
           "make in Word don't reach them (nor does Rebuild PDFs change the Word copies). Word lays the page out "
           "itself, so check a copy looks right before you send it: lines and pages can break a little differently.")

_BLOCK = {"p", "div", "section", "header", "footer", "article", "main", "body", "ul", "ol", "li", "h1", "h2", "h3",
          "h4", "h5", "h6", "table", "tr", "blockquote"}
_A4 = (Mm(210), Mm(297))


def _style_of(html: str) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    return "\n".join(s.get_text() for s in soup.find_all("style"))


def _margins(css: str) -> tuple[float, float]:
    """@page { margin: 16mm 17mm } -> (16, 17) in mm (top/bottom, left/right); 20 mm when it doesn't say."""
    m = re.search(r"@page\s*\{[^}]*margin\s*:\s*([\d.]+)mm(?:\s+([\d.]+)mm)?", css)
    if not m:
        return 20.0, 20.0
    v = float(m.group(1))
    return v, float(m.group(2) or v)


def _body_font(css: str) -> tuple[str, float]:
    """The body's first font and its size in points ("Times New Roman", 10.8)."""
    m = re.search(r"\bbody\s*\{([^}]*)\}", css)
    rule = m.group(1) if m else ""
    fam = re.search(r"font-family\s*:\s*([^;]+)", rule)
    size = re.search(r"font-size\s*:\s*([\d.]+)pt", rule)
    family = fam.group(1).split(",")[0].strip().strip("\"'") if fam else "Times New Roman"
    return family or "Times New Roman", float(size.group(1)) if size else 11.0


def _classes(tag: Tag) -> set:
    return set(tag.get("class") or [])


def _has_block_child(tag: Tag) -> bool:
    return any(isinstance(c, Tag) and c.name in _BLOCK for c in tag.children)


def _bottom_border(paragraph) -> None:
    """The thin rule under a resume section heading."""
    p_pr = paragraph._p.get_or_add_pPr()
    borders = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    for k, v in (("w:val", "single"), ("w:sz", "6"), ("w:space", "1"), ("w:color", "000000")):
        bottom.set(qn(k), v)
    borders.append(bottom)
    p_pr.append(borders)


def _space(paragraph, before: float = 0, after: float = 0, line: float | None = None) -> None:
    pf = paragraph.paragraph_format
    pf.space_before, pf.space_after = Pt(before), Pt(after)
    if line:
        pf.line_spacing = line


class _Writer:
    def __init__(self, doc, kind: str, size: float, width_mm: float):
        self.doc, self.kind, self.size, self.width = doc, kind, size, Mm(width_mm)

    # inline text ---------------------------------------------------------
    def runs(self, paragraph, node, bold=False, italic=False, size=None, color=None, upper=False) -> None:
        """Pour a node's inline content into a paragraph: <strong>/<b> bold, <em>/<i> italic, <br> a line break."""
        for child in node.children if isinstance(node, Tag) else [node]:
            if isinstance(child, NavigableString):
                text = re.sub(r"\s+", " ", str(child))
                if not text.strip() and not paragraph.text:
                    continue
                run = paragraph.add_run(text.upper() if upper else text)
                run.bold, run.italic = bold or None, italic or None
                if size:
                    run.font.size = Pt(size)
                if color:
                    run.font.color.rgb = color
            elif isinstance(child, Tag):
                if child.name == "br":
                    paragraph.add_run().add_break()
                elif child.name in ("script", "style"):
                    continue
                else:
                    self.runs(paragraph, child, bold or child.name in ("strong", "b"),
                              italic or child.name in ("em", "i"), size, color, upper)
        # a paragraph's text never starts or ends with the HTML's own line breaks and indents
        if paragraph.runs:
            paragraph.runs[0].text = paragraph.runs[0].text.lstrip(" ")
            paragraph.runs[-1].text = paragraph.runs[-1].text.rstrip(" ")

    def para(self, node=None, align=None, after=4, **kw):
        p = self.doc.add_paragraph()
        _space(p, after=after)
        if align:
            p.alignment = align
        if node is not None:
            self.runs(p, node, **kw)
        return p

    # blocks --------------------------------------------------------------
    def block(self, tag: Tag) -> None:
        cls = _classes(tag)
        name = tag.name
        if name in ("script", "style", "title", "head", "meta"):
            return
        if name == "h1":
            self.para(tag, WD_ALIGN_PARAGRAPH.CENTER, after=2, bold=True, size=self.size + 6, upper=True)
        elif name in ("h2", "h3", "h4"):
            p = self.para(tag, after=3, bold=True, size=self.size + 0.5, upper=self.kind == "resume")
            _space(p, before=10, after=4)
            if self.kind == "resume":
                _bottom_border(p)
        elif "contact" in cls:  # the resume's contact line: its spans are joined with " | " by CSS
            parts = [clean_whitespace(s.get_text(" ")) for s in tag.find_all("span", recursive=False)]
            p = self.para(None, WD_ALIGN_PARAGRAPH.CENTER, after=2)
            p.add_run(" | ".join(x for x in parts if x) or clean_whitespace(tag.get_text(" "))).font.size = Pt(self.size - 0.5)
        elif "summary" in cls:
            self.para(tag, WD_ALIGN_PARAGRAPH.CENTER, after=6, italic=True)
        elif "row" in cls:  # left text, right-aligned date or place on the same line
            spans = [c for c in tag.children if isinstance(c, Tag)]
            sub = "sub" in cls
            p = self.para(None, after=0)
            p.paragraph_format.tab_stops.add_tab_stop(self.width, WD_TAB_ALIGNMENT.RIGHT)
            if spans:
                self.runs(p, spans[0], bold=not sub, italic=sub)
            for s in spans[1:]:
                p.add_run("\t")
                self.runs(p, s, bold=not sub, italic=sub)
        elif "name" in cls and self.kind == "cover_letter":
            self.para(tag, after=0, bold=True, size=self.size + 4)
        elif "meta" in cls:
            self.para(tag, after=16, size=self.size - 1.5, color=RGBColor(0x55, 0x55, 0x55))
        elif cls & {"date", "recipient"}:
            self.para(tag, after=14)
        elif "sign" in cls:
            p = self.para(tag, after=0)
            _space(p, before=14)
        elif name in ("ul", "ol"):
            style = "List Bullet" if name == "ul" else "List Number"
            for li in tag.find_all("li", recursive=False):
                p = self.doc.add_paragraph(style=style)
                _space(p, after=1)
                self.runs(p, li)
        elif "entry" in cls or _has_block_child(tag) or name in ("body", "section", "header", "main"):
            for child in tag.children:
                if isinstance(child, Tag):
                    self.block(child)
                elif clean_whitespace(str(child)):
                    self.para(child)
            if "entry" in cls and self.doc.paragraphs:
                _space(self.doc.paragraphs[-1], after=6)
        elif clean_whitespace(tag.get_text(" ")):
            self.para(tag, after=8 if self.kind == "cover_letter" else 2)


def html_to_docx(html: str, out_path: Path, kind: str = "resume") -> Path:
    """One of JobHunt's resume or cover-letter pages -> a .docx file at out_path."""
    css = _style_of(html)
    (top, side), (font, size) = _margins(css), _body_font(css)
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = _A4
    sec.top_margin = sec.bottom_margin = Mm(top)
    sec.left_margin = sec.right_margin = Mm(side)
    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size = font, Pt(size)
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), font)  # Word's own fallback font otherwise
    _space(normal, after=0)
    normal.paragraph_format.line_spacing = 1.1 if kind == "resume" else 1.3
    soup = BeautifulSoup(html or "", "html.parser")
    title = soup.title.get_text(" ").strip() if soup.title else ""
    if title:
        doc.core_properties.title = title
    doc.core_properties.author = title.split(" - ")[0] if " - " in title else ""
    doc.core_properties.comments = "Word copy made by JobHunt from the same file as the PDF."
    body = soup.body or soup
    _Writer(doc, kind, size, 210 - 2 * side).block(body if isinstance(body, Tag) else soup)
    while doc.paragraphs and not doc.paragraphs[0].text.strip():  # python-docx starts with no paragraph; be safe
        doc.paragraphs[0]._element.getparent().remove(doc.paragraphs[0]._element)
    doc.save(str(out_path))
    return out_path


def make_copies(folder: Path) -> list[str]:
    """resume.docx and cover_letter.docx next to their HTML (replacing older copies). Returns the files made."""
    made = []
    for name in DOCS:
        src = folder / f"{name}.html"
        if not src.is_file():
            continue
        tmp = folder / f"{name}.new.docx"
        try:
            html_to_docx(src.read_text(encoding="utf-8"), tmp, kind=name)
            tmp.replace(folder / f"{name}.docx")  # an older copy stays whole until the new one is
        finally:
            tmp.unlink(missing_ok=True)
        made.append(f"{name}.docx")
    return made


def copies(folder: Path) -> dict:
    """For the job page: {"files": [{"name", "label", "version"}], "stale": a Word copy is older than the
    HTML it was made from (Rebuild PDFs or a hand edit came after it), "missing": an HTML has no Word copy}."""
    out = {"files": [], "stale": False, "missing": False}
    if not folder or not folder.is_dir():
        return out
    for name in DOCS:
        html, docx = folder / f"{name}.html", folder / f"{name}.docx"
        if docx.is_file():
            st = docx.stat()
            out["files"].append({"name": docx.name, "label": "Resume" if name == "resume" else "Cover letter",
                                 "version": st.st_mtime_ns})
            if html.is_file() and html.stat().st_mtime_ns > st.st_mtime_ns:
                out["stale"] = True
        elif html.is_file():
            out["missing"] = True
    return out


def download_name(job: dict, file_name: str) -> str:
    """What the browser saves a Word copy as: 'Alex Tan - Resume - Lumen Analytics.docx'."""
    from . import profile
    who = (profile.load_contact().get("name") or "").strip()
    what = "Resume" if file_name.startswith("resume") else "Cover letter"
    company = re.sub(r'[\\/:*?"<>|]+', " ", job.get("company") or "").strip()
    parts = [p for p in (who, what, company) if p]
    return re.sub(r"\s+", " ", " - ".join(parts))[:150] + ".docx"
