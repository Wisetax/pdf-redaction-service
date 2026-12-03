"""Layout and true redaction, through the HTTP routes, on a PDF built in the test."""

import base64

import pymupdf
import pytest
from fastapi.testclient import TestClient

import server
from server import app

client = TestClient(app)
LINES = ["Agreement between Jane DOE and the company", "NORTHWIND WORKSHOPS, represented by its manager."]


def make_pdf(lines=LINES, pages=1) -> bytes:
    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page()
        for i, line in enumerate(lines):
            page.insert_text((72, 100 + 14 * i), line, fontsize=11)
    doc.set_metadata({"author": "Jane DOE", "title": "DOE agreement"})
    data = doc.tobytes()
    doc.close()
    return data


def layout(data: bytes, **params) -> dict:
    response = client.post("/layout", content=data, params=params)
    assert response.status_code == 200
    return response.json()


def box(chars: list, start: int, end: int, **more) -> dict:
    """One rectangle around text[start:end], which sits on a single line in these tests."""
    found = [c for c in chars[start:end] if c]
    return {"page": found[0][0], "x0": min(c[1] for c in found), "y0": min(c[2] for c in found),
            "x1": max(c[3] for c in found), "y1": max(c[4] for c in found), **more}


def redact(data: bytes, boxes: list[dict]) -> pymupdf.Document:
    response = client.post("/redact", json={"pdf": base64.b64encode(data).decode(), "boxes": boxes})
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    return pymupdf.open(stream=response.content, filetype="pdf")


def test_layout_gives_one_box_per_character():
    got = layout(make_pdf(pages=2))
    text, chars = got["text"], got["chars"]
    assert len(got["pages"]) == 2 and got["pages"][0]["rotation"] == 0
    assert len(text) == len(chars)
    assert text.split("\n")[:2] == LINES
    assert all((c is None) == (ch == "\n") for ch, c in zip(text, chars))
    assert chars[text.rindex("NORTHWIND")][0] == 1  # second page


def test_layout_refuses_too_many_pages_and_unreadable_files():
    assert client.post("/layout", content=make_pdf(pages=2), params={"max_pages": 1}).status_code == 413
    assert client.post("/layout", content=b"not a pdf").status_code == 400


def test_redact_removes_the_text_keeps_the_neighbours_and_writes_the_first_text_that_fits():
    data = make_pdf()
    got = layout(data)
    start = got["text"].index("Jane DOE")
    red = redact(data, [box(got["chars"], start, start + len("Jane DOE"), texts=["[Person]", "[P.]"])])
    content = red[0].get_text()
    assert "DOE" not in content and "Jane" not in content
    assert "[Person]" in content
    # Words on the same line and on the line below survive.
    assert "Agreement between" in content and "NORTHWIND WORKSHOPS" in content
    assert not any(red.metadata.get(k) for k in ("author", "title"))


def test_redact_falls_back_to_the_text_that_fits_a_narrow_rectangle():
    data = make_pdf()
    got = layout(data)
    start = got["text"].index("and")
    content = redact(data, [box(got["chars"], start, start + 3, texts=["[Date of birth]", "[X]"])])[0].get_text()
    assert "[X]" in content and "[Date of birth]" not in content


def test_redact_without_text_draws_black_only():
    data = make_pdf()
    got = layout(data)
    start = got["text"].index("NORTHWIND")
    content = redact(data, [box(got["chars"], start, start + 9)])[0].get_text()
    assert "NORTHWIND" not in content and "[" not in content


@pytest.mark.parametrize("payload", [
    {"pdf": "%%%", "boxes": []},
    {"pdf": base64.b64encode(make_pdf()).decode(), "boxes": [{"page": 3, "x0": 0, "y0": 0, "x1": 10, "y1": 10}]},
    {"pdf": base64.b64encode(b"not a pdf").decode(), "boxes": []},
])
def test_redact_rejects_bad_input(payload):
    assert client.post("/redact", json=payload).status_code == 400


def make_pdf_with_extras() -> bytes:
    """A PDF that names Jane DOE outside the page text too: bookmark, page label, form field, note,
    link, attached file and XMP metadata."""
    doc = pymupdf.open(stream=make_pdf(), filetype="pdf")
    page = doc[0]
    doc.set_toc([[1, "Jane DOE 11/2025", 1]])
    doc.set_page_labels([{"startpage": 0, "prefix": "DOE-", "style": "D"}])
    doc.set_xml_metadata("<x:xmpmeta xmlns:x='adobe:ns:meta/'>Jane DOE</x:xmpmeta>")
    for name, value, top in (("employee", "Jane DOE", 200), ("hours", "151.67", 230)):
        field = pymupdf.Widget()
        field.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        field.field_name, field.field_value = name, value
        field.rect = pymupdf.Rect(72, top, 300, top + 20)
        page.add_widget(field)
    page.add_text_annot((400, 100), "Checked with Jane DOE")
    link = {"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(72, 90, 300, 104), "uri": "mailto:jane.doe@example.com"}
    page.insert_link(link)
    doc.embfile_add("doe.txt", b"Jane DOE", filename="doe.txt")
    data = doc.tobytes()
    doc.close()
    return data


def test_redact_removes_bookmarks_fields_and_attachments():
    data = make_pdf_with_extras()
    got = layout(data)
    text, boxes = got["text"], []
    for start in (text.index("Jane DOE"), text.rindex("Jane DOE")):
        boxes.append(box(got["chars"], start, start + len("Jane DOE"), texts=["[Person]"]))
    red = redact(data, boxes)
    assert red.get_toc() == [] and red[0].get_label() == "" and red.get_xml_metadata() == ""
    assert red.embfile_count() == 0 and red[0].get_links() == []
    assert not list(red[0].annots()) and not list(red[0].widgets())
    assert b"DOE" not in red.tobytes(garbage=4, expand=255)
    # The value of the field that was not redacted stays readable on the page.
    assert "151.67" in red[0].get_text()


def make_damaged_pdf(damaged: int, annotated: bool = False) -> bytes:
    """A one-page PDF naming Jane DOE whose cross-reference table sends object `damaged` to a wrong place in the file,
    as some PDF writers do: 5 is the font of the text, 6 an object nothing uses, or the page's note when `annotated`."""
    content = b"BT /F1 11 Tf 72 700 Td (Agreement with Jane DOE) Tj ET"
    objects = {
        1: "<</Type/Catalog/Pages 2 0 R>>",
        2: "<</Type/Pages/Kids[3 0 R]/Count 1>>",
        3: "<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>"
           + ("/Annots[6 0 R]" if annotated else "") + ">>",
        4: f"<</Length {len(content)}>>\nstream\n{content.decode()}\nendstream",
        5: "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        6: "<</Type/Annot/Subtype/Text/Rect[400 700 420 720]/Contents(note)>>",
    }
    out, offsets = bytearray(b"%PDF-1.4\n"), {}
    for number, body in objects.items():
        offsets[number] = len(out)
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for number in objects:
        out += f"{3 if number == damaged else offsets[number]:010d} 00000 n \n".encode()
    out += f"trailer\n<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


@pytest.mark.parametrize("damaged, annotated", [(6, False), (6, True), (5, False)])
def test_redact_removes_the_text_of_a_damaged_pdf(damaged, annotated):
    # Rebuilt by MuPDF during the redaction, a damaged PDF can come back with the text still under the box.
    data = make_damaged_pdf(damaged, annotated)
    got = layout(data)
    start = got["text"].index("Jane DOE")
    content = redact(data, [box(got["chars"], start, start + len("Jane DOE"), texts=["[Person]"])])[0].get_text()
    assert "DOE" not in content and "Jane" not in content
    assert "Agreement with" in content and "[Person]" in content



def test_redact_refuses_a_file_rebuilt_during_the_redaction(monkeypatch):
    # Without the rewrite on opening, the damaged font is only met during the redaction: nothing must come back.
    monkeypatch.setattr(server, "open_pdf", lambda data: pymupdf.open(stream=data, filetype="pdf"))
    data = make_damaged_pdf(5)
    got = layout(data)
    start = got["text"].index("Jane DOE")
    payload = {"pdf": base64.b64encode(data).decode(), "boxes": [box(got["chars"], start, start + len("Jane DOE"))]}
    assert client.post("/redact", json=payload).status_code == 500


def test_each_call_logs_one_line_without_what_it_received(caplog):
    data = make_pdf()
    got = layout(data)
    start = got["text"].index("Jane DOE")
    redact(data, [box(got["chars"], start, start + len("Jane DOE"), texts=["[Person]"])])
    lines = [r.getMessage() for r in caplog.records if r.name == "pdf-redaction-service"]
    assert [line.split(":")[0] for line in lines] == ["layout 200", "redact 200"]
    assert "1 boxes" in lines[1]
    assert not any(word in line for line in lines for word in ("Jane", "DOE", "NORTHWIND", "Person"))


def test_an_unexpected_error_is_logged_by_its_type_only(caplog, monkeypatch):
    def fail(data, boxes):
        raise RuntimeError("cannot read Jane DOE")

    monkeypatch.setattr(server, "redact", fail)
    response = client.post("/redact", json={"pdf": base64.b64encode(make_pdf()).decode(), "boxes": []})
    assert response.status_code == 500 and "DOE" not in response.text
    [line] = [r.getMessage() for r in caplog.records if r.name == "pdf-redaction-service"]
    assert line.startswith("redact 500:") and "RuntimeError in fail" in line and "DOE" not in line
