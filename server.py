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
# anywhere else (bookmarks, named destinations, actions, structure tree, layer names, metadata, attached files) would
# stay in clear.
PAGE_KEYS = {"Type", "Parent", "Kids", "Count", "Contents", "Resources", "MediaBox", "CropBox", "BleedBox", "TrimBox",
             "ArtBox", "Rotate", "UserUnit", "Group"}
# What an image or a form needs to be drawn: its description (/Alt), name, metadata or layer go.
XOBJECT_KEYS = {"Type", "Subtype", "Length", "Filter", "DecodeParms", "Width", "Height", "ColorSpace",
                "BitsPerComponent", "Intent", "ImageMask", "Mask", "Decode", "Interpolate", "SMask", "SMaskInData",
                "Matte", "FormType", "BBox", "Matrix", "Resources", "Group"}
# Operators that mark content without drawing it, and can carry text: a replacement text (/ActualText), a
# description (/Alt), a layer.
MARKED_CONTENT = {b"BMC", b"BDC", b"EMC", b"MP", b"DP"}
# A content stream token other than a literal string: whitespace, comment, dictionary bracket, hex string, array
# bracket, name, or else a number or an operator.
TOKEN = re.compile(rb"\s+|%[^\r\n]*|<<|>>|<[^>]*>|[\[\]{}]|/[^\s()<>\[\]{}/%]*|[^\s()<>\[\]{}/%]+")
INLINE_IMAGE_DATA = re.compile(rb"\sID\s.*?\sEI(?=\s|$)", re.DOTALL)


def open_pdf(data: bytes) -> pymupdf.Document:
    """The PDF reduced to its pages, with its form fields and annotations turned into page content, so that
    redacting their text removes it. /layout and /redact both open the PDF here, so the boxes found on the one match
    the page of the other."""
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        raise HTTPException(400, "unreadable PDF")
    if doc.needs_pass:
        doc.close()
        raise HTTPException(400, "password-protected PDF")
    try:
        doc.bake()
        keep_only_pages(doc)
        # Opened again: bake() may have made MuPDF read the layers, which it then keeps hiding once gone from the file.
        data = doc.tobytes()
    finally:
        doc.close()
    return pymupdf.open(stream=data, filetype="pdf")


def keep_keys(doc: pymupdf.Document, xref: int, keys: set[str]):
    for key in doc.xref_get_keys(xref):
        if key not in keys:
            doc.xref_set_key(xref, key, "null")


def keep_only_pages(doc: pymupdf.Document):
    """The catalog keeps the page tree only, the document information goes, and pages keep what draws them. Layers
    go with the catalog, so the content of a layer switched off is shown: /layout sees its text, which can then be
    redacted."""
    keep_keys(doc, doc.pdf_catalog(), {"Type", "Pages"})
    doc.xref_set_key(-1, "Info", "null")
    pages = {page.xref for page in doc}
    for xref in range(1, doc.xref_length()):
        if xref in pages or doc.xref_get_key(xref, "Type")[1] == "/Pages":
            keep_keys(doc, xref, PAGE_KEYS)


def char_boxes(page: pymupdf.Page, **options) -> list[tuple]:
    return [ch["bbox"] for block in page.get_text("rawdict", **options)["blocks"] if block["type"] == 0
            for line in block["lines"] for span in line["spans"] for ch in span["chars"]]


def unseen_chars(page: pymupdf.Page) -> list[tuple]:
    """The boxes of the characters that /layout leaves out because they are drawn outside the page."""
    seen = set(char_boxes(page))
    everywhere = char_boxes(page, flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_MEDIABOX_CLIP,
                            clip=pymupdf.INFINITE_RECT())
    return [box for box in everywhere if box not in seen]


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


def strip_marked_content(stream: bytes) -> bytes:
    """The content stream without its marked-content operators and their operands; the rest is copied as is."""
    out = bytearray()
    start = i = 0
    while i < len(stream):
        if stream[i] == ord("("):
            i = end_of_string(stream, i)
            continue
        token = TOKEN.match(stream, i)
        if not token:  # a stray ")"
            i += 1
            continue
        i = token.end()
        word = token.group()
        if word[:1] in b"%/<>[]{}+-.0123456789" or word.isspace() or word in (b"true", b"false", b"null"):
            continue  # an operand
        if word == b"BI":  # an inline image, whose data runs to EI
            data = INLINE_IMAGE_DATA.search(stream, i)
            i = data.end() if data else len(stream)
        if word not in MARKED_CONTENT:
            out += stream[start:i]
        start = i
    return bytes(out + stream[start:])


def keep_only_drawing(doc: pymupdf.Document):
    """Removes from the pages what draws nothing: marked content and the /Properties resources it refers to, and the
    keys of images and forms that are not needed to draw them."""
    streams = {xref for page in doc for xref in page.get_contents()}
    for xref in range(1, doc.xref_length()):
        subtype = doc.xref_get_key(xref, "Subtype")[1]
        if subtype in ("/Image", "/Form"):
            keep_keys(doc, xref, XOBJECT_KEYS)
        if subtype == "/Form" or doc.xref_get_key(xref, "PatternType")[1] == "1":
            streams.add(xref)
        # Resources sit either inside the object that uses them or in an object of their own.
        for key in ("Resources/Properties", "Properties"):
            if doc.xref_get_key(xref, key)[0] != "null":
                doc.xref_set_key(xref, key, "null")
    for xref in streams:
        stream = doc.xref_stream(xref)
        if stream:  # None when empty
            doc.update_stream(xref, strip_marked_content(stream))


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
    in its place, with one of the box's texts on it when it fits. Text drawn outside the page is removed too, and
    the file keeps nothing but what draws its pages."""
    doc = open_pdf(data)
    try:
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
            for box in unseen_chars(page):
                page.add_redact_annot(box, fill=False)
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)
        for pno, rect, text, size in labels:
            width = pymupdf.get_text_length(text, fontname=FONT, fontsize=size)
            # Centred; baseline at mid-height plus a third of the size (cap height).
            origin = pymupdf.Point((rect.x0 + rect.x1 - width) / 2, (rect.y0 + rect.y1) / 2 + size * 0.35)
            doc[pno].insert_text(origin, text, fontname=FONT, fontsize=size, color=(1, 1, 1))
        keep_only_drawing(doc)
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
