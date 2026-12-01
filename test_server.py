"""Layout and true redaction, through the HTTP routes, on a PDF built in the test."""

import base64

import pymupdf
import pytest
from fastapi.testclient import TestClient

from server import app, off_page_text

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


def add_object(doc: pymupdf.Document, source: str) -> int:
    xref = doc.get_new_xref()
    doc.update_object(xref, source)
    return xref


def name_in_named_destinations(doc):
    page, catalog = doc[0].xref, doc.pdf_catalog()
    doc.xref_set_key(catalog, "Dests", f"<< /JaneDOE [{page} 0 R /Fit] >>")
    tree = add_object(doc, f"<< /Names [(Jane DOE 11/2025) [{page} 0 R /Fit]] >>")
    doc.xref_set_key(catalog, "Names", f"<< /Dests {tree} 0 R >>")


def name_in_javascript_actions(doc):
    doc.xref_set_key(doc.pdf_catalog(), "OpenAction", "<< /S /JavaScript /JS (app.alert('Jane DOE')) >>")
    doc.xref_set_key(doc.pdf_catalog(), "AA", "<< /WC << /S /JavaScript /JS (console.println('Jane DOE')) >> >>")


def name_in_structure_tree(doc):
    root = add_object(doc, "<< /Type /StructTreeRoot >>")
    element = add_object(doc, f"<< /Type /StructElem /S /P /P {root} 0 R /Pg {doc[0].xref} 0 R /K 0"
                               " /Alt (Photo of Jane DOE) /ActualText (Jane DOE) /T (Jane DOE) /E (Jane DOE) >>")
    doc.xref_set_key(root, "K", f"[{element} 0 R]")
    doc.xref_set_key(doc.pdf_catalog(), "StructTreeRoot", f"{root} 0 R")


def name_in_image_description(doc):
    image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 4, 4), 0)
    xref = doc[0].insert_image(pymupdf.Rect(400, 500, 450, 550), pixmap=image)
    doc.xref_set_key(xref, "Alt", "(Photo of Jane DOE)")


def name_as_replacement_text(doc):
    """Initials drawn on the page and read as the full name: /layout gives the name, which is boxed, so the initials
    go."""
    xref = doc[0].get_contents()[-1]
    marked = b"\n/Span << /ActualText (Jane DOE) >> BDC BT /helv 11 Tf 72 400 Td (J. D.) Tj ET EMC\n"
    doc.update_stream(xref, doc.xref_stream(xref) + marked)


def name_of_a_layer(doc):
    layer = doc.add_ocg("Signed by Jane DOE")
    doc[0].insert_text((72, 300), "Signature", fontsize=11, oc=layer)


def name_in_private_application_data(doc):
    for xref in (doc.pdf_catalog(), doc[0].xref):
        doc.xref_set_key(xref, "PieceInfo", "<< /Editor << /LastModified (D:20251101) /Private (Jane DOE) >> >>")


def redact_every(data: bytes, name: str) -> pymupdf.Document:
    got = layout(data)
    starts = [i for i in range(len(got["text"])) if got["text"].startswith(name, i)]
    return redact(data, [box(got["chars"], i, i + len(name), texts=["[Person]"]) for i in starts])


def assert_nowhere(red: pymupdf.Document, word: bytes):
    """Not in the page text, nor anywhere in the file, as text or as hexadecimal."""
    assert word.decode() not in "".join(page.get_text() for page in red)
    data = red.tobytes(garbage=4, expand=255)
    assert not any(form in data for form in (word, word.hex().encode(), word.hex().upper().encode()))


@pytest.mark.parametrize("hide", [name_in_named_destinations, name_in_javascript_actions, name_in_structure_tree,
                                  name_in_image_description, name_as_replacement_text, name_of_a_layer,
                                  name_in_private_application_data])
def test_redact_keeps_only_what_draws_the_pages(hide):
    doc = pymupdf.open(stream=make_pdf(), filetype="pdf")
    hide(doc)
    data = doc.tobytes()
    red = redact_every(data, "Jane DOE")
    assert_nowhere(red, b"DOE")
    assert "NORTHWIND WORKSHOPS" in red[0].get_text()


def test_layout_sees_the_text_of_a_hidden_layer():
    doc = pymupdf.open(stream=make_pdf(), filetype="pdf")
    doc[0].insert_text((72, 300), "Initialled by Jane DOE", fontsize=11, oc=doc.add_ocg("Initials", on=False))
    data = doc.tobytes()
    assert "Initialled by Jane DOE" in layout(data)["text"]
    assert_nowhere(redact_every(data, "Jane DOE"), b"DOE")


def pixels(data: bytes) -> list[bytes]:
    return [page.get_pixmap(dpi=50).samples for page in pymupdf.open(stream=data, filetype="pdf")]


def test_redact_keeps_hidden_layers_hidden():
    """Layers are shown to /layout only: the output looks like the input, and the layers' names are gone."""
    doc = pymupdf.open(stream=make_pdf(), filetype="pdf")
    shown, hidden = doc.add_ocg("French", on=True), doc.add_ocg("English", on=False)
    doc[0].insert_text((72, 300), "Montant total", fontsize=14, oc=shown)
    doc[0].insert_text((72, 300), "Total amount", fontsize=14, oc=hidden)
    doc[0].draw_rect(pymupdf.Rect(50, 400, 545, 792), fill=(0.2, 0.2, 0.2), oc=hidden)
    data = doc.tobytes()
    response = client.post("/redact", json={"pdf": base64.b64encode(data).decode(), "boxes": []})
    assert pixels(response.content) == pixels(data)
    red = pymupdf.open(stream=response.content, filetype="pdf")
    assert_nowhere(red, b"French")
    assert_nowhere(red, b"English")


@pytest.mark.parametrize("inherited", [False, True])
def test_redact_leaves_no_copy_of_a_form_on_the_pages_that_do_not_draw_it(inherited):
    """A form drawn on the second page only, in resources shared by both pages or inherited from the page tree. The
    first page has nothing to redact."""
    doc = pymupdf.open(stream=make_pdf(lines=["NORTHWIND WORKSHOPS"], pages=2), filetype="pdf")
    font, name = doc[0].get_fonts()[0][0], doc[0].get_fonts()[0][4]
    fonts = f"<< /Font << /{name} {font} 0 R >> >>"
    form = add_object(doc, f"<< /Type /XObject /Subtype /Form /BBox [0 0 595 842] /Resources {fonts} >>")
    doc.update_stream(form, f"BT /{name} 11 Tf 72 500 Td (Client Jane DOE) Tj ET".encode())
    shared = add_object(doc, f"<< /Font << /{name} {font} 0 R >> /XObject << /Client {form} 0 R >> >>")
    for page in doc:
        doc.xref_set_key(page.xref, "Resources", "null" if inherited else f"{shared} 0 R")
    if inherited:
        doc.xref_set_key(int(doc.xref_get_key(doc.pdf_catalog(), "Pages")[1].split()[0]), "Resources", f"{shared} 0 R")
    xref = doc[1].get_contents()[-1]
    doc.update_stream(xref, doc.xref_stream(xref) + b"\nq /Client Do Q\n")
    assert "Jane DOE" in layout(doc.tobytes())["text"]
    assert_nowhere(redact_every(doc.tobytes(), "Jane DOE"), b"DOE")


def test_redact_leaves_the_content_alone_when_an_inline_image_hides_where_it_ends():
    """Image data that reads like the end of the image followed by an operator: removing that operator would damage
    the image, so the content stays as it is."""
    doc = pymupdf.open(stream=make_pdf(), filetype="pdf")
    data = bytes(range(60, 120)) + b"\nEI\n" + bytes(range(130, 160)) + b" EMC " + bytes(range(170, 230))
    image = b"q 200 0 0 20 72 600 cm BI /W %d /H 1 /CS /G /BPC 8 ID " % len(data) + data + b"\nEI Q"
    xref = doc[0].get_contents()[-1]
    doc.update_stream(xref, doc.xref_stream(xref) + b"\n" + image + b"\n/P << /MCID 0 >> BDC EMC\n")
    data = doc.tobytes()
    response = client.post("/redact", json={"pdf": base64.b64encode(data).decode(), "boxes": []})
    assert pixels(response.content) == pixels(data)


def test_off_page_text_is_redacted_one_run_of_characters_at_a_time():
    """One rectangle per run of characters, not per character: redaction time grows with the square of the number of
    rectangles."""
    doc = pymupdf.open()
    page = doc.new_page(width=842, height=595)
    for i in range(40):
        for x in (36, 456):
            page.insert_text((x, 40 + 12 * i), f"Line {i} for Jane DOE, amount 1 234.56 EUR", fontsize=9)
    page.set_cropbox(pymupdf.Rect(0, 0, 421, 595))
    assert len(off_page_text(page)) == 40


def test_redact_removes_the_text_outside_the_page():
    doc = pymupdf.open(stream=make_pdf(), filetype="pdf")
    doc[0].insert_text((72, 780), "Prepared for Jane DOE", fontsize=9)
    doc[0].set_cropbox(pymupdf.Rect(0, 0, 595, 700))
    data = doc.tobytes()
    assert "Prepared" not in layout(data)["text"]
    red = redact_every(data, "Jane DOE")
    assert_nowhere(red, b"Prepared")
    assert_nowhere(red, b"DOE")
