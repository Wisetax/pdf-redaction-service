"""PDF text layout and true redaction over HTTP, built on PyMuPDF.

POST /layout?max_pages=N  body: the PDF -> {"pages": [...], "text": "...", "chars": [...]}
POST /redact              {"pdf": base64, "boxes": [...]} -> the redacted PDF (application/pdf)

Stateless: the PDF comes with each call and nothing is kept or logged. The API is described in README.md.
"""

import base64
import binascii
import re

import orjson
import pymupdf
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel

app = FastAPI(title="pdf-redaction-service", docs_url=None, redoc_url=None, openapi_url=None)

# Character boxes of two neighbouring lines overlap by about 1 pt and MuPDF removes every character that touches the
# redaction rectangle: without a margin the bottom of the line above would go too. Trimming 15 % at the top and the
# bottom still covers the body of the letters.
VERTICAL_INSET = 0.15
FONT = "helv"
MIN_FONT_SIZE = 3

# What the pages need to be drawn. Everything else in the file goes: only page content is redacted, so text kept
# anywhere else (bookmarks, named destinations, actions, structure tree, metadata, attached files) would stay in clear.
# The catalog keeps its layers (/OCProperties) only when they could not be removed (see remove_hidden_layers).
CATALOG_KEYS = {"Type", "Pages", "OCProperties"}
PAGE_KEYS = {"Type", "Parent", "Contents", "Resources", "MediaBox", "CropBox", "BleedBox", "TrimBox", "ArtBox",
             "Rotate", "UserUnit", "Group"}
PAGE_TREE_KEYS = {"Type", "Parent", "Kids", "Count"}
# What an image or a form needs to be drawn: its description (/Alt), name and metadata go.
XOBJECT_KEYS = {"Type", "Subtype", "Length", "Filter", "DecodeParms", "Width", "Height", "ColorSpace",
                "BitsPerComponent", "Intent", "ImageMask", "Mask", "Decode", "Interpolate", "SMask", "SMaskInData",
                "Matte", "FormType", "BBox", "Matrix", "Resources", "Group", "OC"}
# A content stream token other than a literal string: whitespace, comment, dictionary bracket, hex string, array
# bracket, name, or else a number or an operator.
TOKEN = re.compile(rb"\s+|%[^\r\n]*|<<|>>|<[0-9A-Fa-f\s]*>|[\[\]{}]|/[^\s()<>\[\]{}/%]*|[^\s()<>\[\]{}/%]+")
INLINE_IMAGE_DATA = re.compile(rb"\sID\s.*?\sEI(?=\s|$)", re.DOTALL)
EMPTY_FORM = "<< /Type /XObject /Subtype /Form /BBox [0 0 0 0] >>"
mupdf = pymupdf.mupdf


def open_pdf(data: bytes) -> pymupdf.Document:
    """The PDF as it is displayed: what its layers hide is deleted, and its form fields and annotations are turned
    into page content, so that redacting their text removes it. /layout and /redact both open the PDF here, so the
    boxes found on the one match the page of the other."""
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        raise HTTPException(400, "unreadable PDF")
    if doc.needs_pass:
        doc.close()
        raise HTTPException(400, "password-protected PDF")
    try:
        remove_hidden_layers(doc)
        doc.bake()
        return doc
    except Exception:
        doc.close()
        raise


def keep_keys(doc: pymupdf.Document, xref: int, keys: set[str]):
    for key in doc.xref_get_keys(xref):
        if key not in keys:
            doc.xref_set_key(xref, key, "null")


def end_of_string(stream: bytes, i: int) -> int:
    """Where the literal string that starts at stream[i] ends, with its nested and escaped parentheses."""
    depth = 0
    while i < len(stream):
        if stream[i] == ord("\\"):
            i += 1
        elif stream[i] == ord("("):
            depth += 1
        elif stream[i] == ord(")"):
            depth -= 1
            if not depth:
                return i + 1
        i += 1
    return i


def edit_marked_content(stream: bytes, decide) -> bytes | None:
    """The content stream with some of its marked content removed; the rest is copied as is. For each marked-content
    operator, decide(operator, operands) says whether to keep the operator and whether to keep the content it marks
    (both go when the content goes), or None when it cannot tell. None when unsure: decide could not tell, the
    markers do not pair up, or something would be removed after an inline image, whose end is only a guess."""
    out = bytearray()
    start = i = 0
    operands = []
    open_markers = []  # for each marked-content sequence still open: (keep the operator, keep the content)
    removing = 0  # how many of the open sequences have their content removed
    after_inline_image = False
    while i < len(stream):
        if stream[i] == ord("("):
            j = end_of_string(stream, i)
            operands.append(stream[i:j])
            i = j
            continue
        token = TOKEN.match(stream, i)
        if not token:  # a stray ")"
            i += 1
            continue
        i = token.end()
        word = token.group()
        if word[:1] in b"%/<>[]{}+-.0123456789" or word.isspace() or word in (b"true", b"false", b"null"):
            if not (word.isspace() or word[:1] == b"%"):
                operands.append(word)
            continue  # an operand
        if word == b"BI":  # an inline image, whose data runs to EI
            data = INLINE_IMAGE_DATA.search(stream, i)
            i = data.end() if data else len(stream)
            after_inline_image = True
        keep = not removing
        if word in (b"BDC", b"BMC", b"MP", b"DP"):
            decision = (False, False) if removing else decide(word, operands)
            if decision is None:
                return None
            keep = keep and decision[0] and decision[1]
            if word in (b"BDC", b"BMC"):
                open_markers.append(decision)
                removing += not decision[1]
        elif word == b"EMC":
            if not open_markers:
                return None
            decision = open_markers.pop()
            removing -= not decision[1]
            keep = not removing and decision[0] and decision[1]
        if keep:
            out += stream[start:i]
        elif after_inline_image:
            return None
        start = i
        operands = []
    if removing:
        return None
    return bytes(out + stream[start:])


def content_streams(doc: pymupdf.Document):
    """Each page's content, its streams joined (a marked-content sequence may run from one to the next), then each
    form and tiling pattern: (the page or None, the xref of the object, its resources, its content)."""
    pdf = mupdf.PdfDocument(doc.this)
    for page in doc:
        content = b"\n".join(doc.xref_stream(xref) or b"" for xref in page.get_contents())
        page_object = mupdf.pdf_load_object(pdf, page.xref)
        yield page, page.xref, mupdf.pdf_dict_get_inheritable(page_object, mupdf.pdf_new_name("Resources")), content
    for xref in range(1, doc.xref_length()):
        if doc.xref_get_key(xref, "Subtype")[1] == "/Form" or doc.xref_get_key(xref, "PatternType")[1] == "1":
            yield None, xref, mupdf.pdf_dict_gets(mupdf.pdf_load_object(pdf, xref), "Resources"), doc.xref_stream(xref)


def set_content(doc: pymupdf.Document, page: pymupdf.Page | None, xref: int, content: bytes):
    if page is None:
        doc.update_stream(xref, content)
    else:  # one new stream, so that streams shared with other pages are left alone
        new = doc.get_new_xref()
        doc.update_object(new, "<<>>")
        doc.update_stream(new, content)
        doc.xref_set_key(page.xref, "Contents", f"{new} 0 R")


def remove_hidden_layers(doc: pymupdf.Document):
    """Deletes what layers hide in the default view, then the layers themselves, so that the file shows what it
    showed and nothing more. What MuPDF hides decides, nested layers and layer groups included. Hidden annotations
    are deleted first, before they are turned into page content without their layer. When some hidden content
    cannot be cut out with certainty, or sits where it is not looked for, the file keeps its layers as they
    are, hidden."""
    if doc.xref_get_key(doc.pdf_catalog(), "OCProperties")[0] == "null":
        return
    pdf = mupdf.PdfDocument(doc.this)

    def hidden(layer) -> bool:
        return bool(layer.m_internal) and mupdf.pdf_is_ocg_hidden(pdf, mupdf.PdfResourceStack(), "View", layer)

    for pno in range(doc.page_count):
        annots = mupdf.pdf_dict_gets(mupdf.pdf_load_object(pdf, doc.page_xref(pno)), "Annots")
        for n in reversed(range(mupdf.pdf_array_len(annots))):
            if hidden(mupdf.pdf_dict_gets(mupdf.pdf_array_get(annots, n), "OC")):
                mupdf.pdf_array_delete(annots, n)

    for xref in range(1, doc.xref_length()):
        # The glyphs of Type 3 fonts are not walked, so their layers could not be removed.
        glyph_layers = doc.xref_get_key(xref, "Resources/Properties")[0] != "null"
        if glyph_layers and doc.xref_get_key(xref, "Subtype")[1] == "/Type3":
            return
    edits = []
    for page, xref, resources, content in content_streams(doc):
        layers = mupdf.pdf_dict_gets(resources, "Properties")

        def decide(operator, operands):
            if operator != b"BDC" or operands[:1] != [b"/OC"]:
                return True, True
            if len(operands) != 2 or not operands[1].startswith(b"/"):
                return None
            layer = mupdf.pdf_dict_gets(layers, operands[1][1:].decode("latin-1"))
            return False, not hidden(layer)

        edited = edit_marked_content(content, decide) if content and b"/OC" in content else content
        if edited is None:
            return
        if edited != content:
            edits.append((page, xref, edited))
    # Every layer marker is gone from the content: what remains was shown.
    for page, xref, edited in edits:
        set_content(doc, page, xref, edited)
    for xref in range(1, doc.xref_length()):
        obj = mupdf.pdf_load_object(pdf, xref)
        if hidden(mupdf.pdf_dict_gets(obj, "OC")):  # a hidden image or form
            doc.update_object(xref, EMPTY_FORM)
            doc.update_stream(xref, b"")
        elif doc.xref_get_key(xref, "OC")[0] != "null":
            doc.xref_set_key(xref, "OC", "null")
        drop_properties(obj, layers=True)
    doc.xref_set_key(doc.pdf_catalog(), "OCProperties", "null")


def drop_properties(obj, layers: bool):
    """Removes from the resources of obj the marked-content properties that are layers, or that are not."""
    properties = mupdf.pdf_dict_getp(obj, "Resources/Properties")
    for n in reversed(range(mupdf.pdf_dict_len(properties))):
        kind = mupdf.pdf_to_name(mupdf.pdf_dict_gets(mupdf.pdf_dict_get_val(properties, n), "Type"))
        if (kind in ("OCG", "OCMD")) == layers:
            mupdf.pdf_dict_del(properties, mupdf.pdf_dict_get_key(properties, n))


def keep_only_drawing(doc: pymupdf.Document):
    """Every object keeps only what draws the pages: the catalog the page tree, pages what draws them and the page
    tree its structure, images and forms their drawing keys. The document information goes. Marked content goes
    too (but for the markers of layers that could not be removed), with the properties it refers to: it draws
    nothing and can carry text, a replacement text (/ActualText) or a description (/Alt)."""
    doc.select(range(doc.page_count))  # pages take in what they inherit from the page tree
    keep_keys(doc, doc.pdf_catalog(), CATALOG_KEYS)
    doc.xref_set_key(-1, "Info", "null")
    pdf = mupdf.PdfDocument(doc.this)
    pages = {page.xref for page in doc}
    for xref in range(1, doc.xref_length()):
        if xref in pages:
            keep_keys(doc, xref, PAGE_KEYS)
        elif doc.xref_get_key(xref, "Type")[1] == "/Pages":
            keep_keys(doc, xref, PAGE_TREE_KEYS)
        elif doc.xref_get_key(xref, "Subtype")[1] in ("/Image", "/Form"):
            keep_keys(doc, xref, XOBJECT_KEYS)
        drop_properties(mupdf.pdf_load_object(pdf, xref), layers=False)

    def decide(operator, operands):
        return operator == b"BDC" and operands[:1] == [b"/OC"], True

    for page, xref, resources, content in content_streams(doc):
        if content and any(word in content for word in (b"BMC", b"BDC", b"MP", b"DP")):
            edited = edit_marked_content(content, decide)
            if edited is not None and edited != content:
                set_content(doc, page, xref, edited)


def layout(data: bytes, max_pages: int | None = None) -> dict:
    """The text rebuilt from `page.get_text("rawdict")` (lines and pages separated by "\\n") and, for each character
    text[i], its box [page, x0, y0, x1, y1] in PDF points, or None for the line breaks added here."""
    doc = open_pdf(data)
    try:
        if max_pages is not None and doc.page_count > max_pages:
            raise HTTPException(413, f"more than {max_pages} pages")
        parts: list[str] = []
        chars: list[list | None] = []
        for pno, page in enumerate(doc):
            if pno:
                parts.append("\n")
                chars.append(None)
            for block in page.get_text("rawdict")["blocks"]:
                if block["type"] != 0:
                    continue
                for line in block["lines"]:
                    for span in line["spans"]:
                        for ch in span["chars"]:
                            parts.append(ch["c"])
                            chars.append([pno, *(round(v, 2) for v in ch["bbox"])])
                    parts.append("\n")
                    chars.append(None)
        pages = [{"width": p.rect.width, "height": p.rect.height, "rotation": p.rotation} for p in doc]
    finally:
        doc.close()
    return {"pages": pages, "text": "".join(parts), "chars": chars}


class Box(BaseModel):
    page: int
    x0: float
    y0: float
    x1: float
    y1: float
    # Texts that may be written on the rectangle, in order of preference ("[Person]", then "[P.]").
    texts: list[str] = []


class RedactRequest(BaseModel):
    pdf: str
    boxes: list[Box]


def fit(texts: list[str], rect: pymupdf.Rect) -> tuple[str | None, float]:
    """The first text that stays readable in the rectangle and its font size, else the one that fits largest, or
    (None, 0) when none fits."""
    target = rect.height * 0.85
    fitted = []
    for text in filter(None, texts):
        size = min(target, 0.95 * rect.width / pymupdf.get_text_length(text, fontname=FONT, fontsize=1))
        if size >= max(MIN_FONT_SIZE, 0.6 * target):
            return text, size
        fitted.append((text, size))
    text, size = max(fitted, key=lambda f: f[1], default=(None, 0))
    return (text, size) if size >= MIN_FONT_SIZE else (None, 0)


def redact(data: bytes, boxes: list[Box]) -> bytes:
    """The text under each rectangle is removed from the file (not just painted over) and a black rectangle is drawn
    in its place, with one of the box's texts on it when it fits. The file keeps nothing but what draws its pages."""
    doc = open_pdf(data)
    try:
        keep_only_drawing(doc)
        labels = []
        for b in boxes:
            if not 0 <= b.page < doc.page_count:
                raise HTTPException(400, f"page {b.page} does not exist")
            inset = VERTICAL_INSET * (b.y1 - b.y0)
            rect = pymupdf.Rect(b.x0, b.y0 + inset, b.x1, b.y1 - inset)
            doc[b.page].add_redact_annot(rect, fill=(0, 0, 0))
            # Written after the redaction as real (extractable) text, white on black, because MuPDF does not write
            # an annotation's text under ~7 pt of rectangle height, i.e. most table rows.
            text, size = fit(b.texts, rect)
            if text:
                labels.append((b.page, rect, text, size))
        for page in doc:
            if page.first_annot:
                page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)
            else:
                # Rewritten as apply_redactions() does, so that the page keeps only the resources it uses: a form
                # redacted on another page must not stay here as it was.
                page.clean_contents()
        for pno, rect, text, size in labels:
            width = pymupdf.get_text_length(text, fontname=FONT, fontsize=size)
            # Centred; baseline at mid-height plus a third of the size (cap height).
            origin = pymupdf.Point((rect.x0 + rect.x1 - width) / 2, (rect.y0 + rect.y1) / 2 + size * 0.35)
            doc[pno].insert_text(origin, text, fontname=FONT, fontsize=size, color=(1, 1, 1))
        return doc.tobytes(garbage=4, deflate=True)
    finally:
        doc.close()


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/layout")
async def layout_route(request: Request, max_pages: int | None = None):
    result = await run_in_threadpool(layout, await request.body(), max_pages)
    return Response(orjson.dumps(result), media_type="application/json")


@app.post("/redact")
def redact_route(request: RedactRequest):
    try:
        data = base64.b64decode(request.pdf, validate=True)
    except binascii.Error:
        raise HTTPException(400, "pdf must be base64-encoded")
    return Response(redact(data, request.boxes), media_type="application/pdf")
