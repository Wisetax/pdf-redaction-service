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
PAGE_KEYS = {"Type", "Parent", "Contents", "Resources", "MediaBox", "CropBox", "BleedBox", "TrimBox", "ArtBox",
             "Rotate", "UserUnit", "Group"}
PAGE_TREE_KEYS = {"Type", "Parent", "Kids", "Count"}
# What an image or a form needs to be drawn: its description (/Alt), name and metadata go.
XOBJECT_KEYS = {"Type", "Subtype", "Length", "Filter", "DecodeParms", "Width", "Height", "ColorSpace",
                "BitsPerComponent", "Intent", "ImageMask", "Mask", "Decode", "Interpolate", "SMask", "SMaskInData",
                "Matte", "FormType", "BBox", "Matrix", "Resources", "Group", "OC"}
# What decides whether a layer is shown. Its name, which a reader may display, is replaced.
LAYER_KEYS = {"Type", "Name", "Intent", "Usage"}
LAYER_GROUP_KEYS = {"Type", "OCGs", "P", "VE"}
LAYER_STATE_KEYS = ("BaseState", "ON", "OFF", "Intent")
# Operators that mark content without drawing it, and can carry text: a replacement text (/ActualText), a
# description (/Alt). The markers of layers (/OC) are kept, as they decide what is shown.
MARKED_CONTENT = {b"BMC", b"BDC", b"EMC", b"MP", b"DP"}
# A content stream token other than a literal string: whitespace, comment, dictionary bracket, hex string, array
# bracket, name, or else a number or an operator.
TOKEN = re.compile(rb"\s+|%[^\r\n]*|<<|>>|<[0-9A-Fa-f\s]*>|[\[\]{}]|/[^\s()<>\[\]{}/%]*|[^\s()<>\[\]{}/%]+")
INLINE_IMAGE_DATA = re.compile(rb"\sID\s.*?\sEI(?=\s|$)", re.DOTALL)


def open_pdf(data: bytes, for_layout: bool) -> pymupdf.Document:
    """The PDF reduced to what draws its pages, with its form fields and annotations turned into page content, so
    that redacting their text removes it. /layout and /redact both open the PDF here, so the boxes found on the one
    match the page of the other. For /layout, layers switched off are shown, so that their text is found and can be
    redacted; for /redact, they stay hidden."""
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        raise HTTPException(400, "unreadable PDF")
    if doc.needs_pass:
        doc.close()
        raise HTTPException(400, "password-protected PDF")
    try:
        doc.bake()
        layers = doc.xref_get_key(doc.pdf_catalog(), "OCProperties")[0] != "null"
        keep_only_drawing(doc, keep_layers=not for_layout)
        if not for_layout:
            remove_marked_content(doc)
        elif layers:
            # Opened again: bake() may have made MuPDF read the layers, which it then keeps hiding once gone from the
            # file.
            data = doc.tobytes()
            doc.close()
            doc = pymupdf.open(stream=data, filetype="pdf")
        return doc
    except Exception:
        doc.close()
        raise


def keep_keys(doc: pymupdf.Document, xref: int, keys: set[str]):
    for key in doc.xref_get_keys(xref):
        if key not in keys:
            doc.xref_set_key(xref, key, "null")


def keep_only_drawing(doc: pymupdf.Document, keep_layers: bool):
    """Every object keeps only what draws the pages. The catalog keeps the page tree and, if asked, which layers are
    shown; the document information goes. Pages take in what they inherit from the page tree, which keeps its
    structure only. Images and forms keep their drawing keys, and layers only what decides whether they are shown."""
    catalog = doc.pdf_catalog()
    layers = doc.xref_get_key(catalog, "OCProperties/OCGs")
    state = [(key, doc.xref_get_key(catalog, f"OCProperties/D/{key}")) for key in LAYER_STATE_KEYS]
    keep_keys(doc, catalog, {"Type", "Pages"})
    if keep_layers and layers[0] != "null":
        state = " ".join(f"/{key} {value[1]}" for key, value in state if value[0] != "null")
        doc.xref_set_key(catalog, "OCProperties", f"<< /OCGs {layers[1]} /D << {state} >> >>")
    doc.xref_set_key(-1, "Info", "null")
    pdf = pymupdf._as_pdf_document(doc)
    pages = set()
    for page in doc:
        pymupdf.mupdf.pdf_flatten_inheritable_page_items(pymupdf.mupdf.pdf_load_object(pdf, page.xref))
        pages.add(page.xref)
    for xref in range(1, doc.xref_length()):
        kind = doc.xref_get_key(xref, "Type")[1]
        if xref in pages:
            keep_keys(doc, xref, PAGE_KEYS)
        elif kind == "/Pages":
            keep_keys(doc, xref, PAGE_TREE_KEYS)
        elif doc.xref_get_key(xref, "Subtype")[1] in ("/Image", "/Form"):
            keep_keys(doc, xref, XOBJECT_KEYS)
        elif kind == "/OCG":
            keep_keys(doc, xref, LAYER_KEYS)
            # Numbered, so that layers which would otherwise be identical are not merged when the file is written.
            doc.xref_set_key(xref, "Name", f"(Layer {xref})")
            view = doc.xref_get_key(xref, "Usage/View/ViewState")
            doc.xref_set_key(xref, "Usage", f"<< /View << /ViewState {view[1]} >> >>" if view[0] == "name" else "null")
        elif kind == "/OCMD":
            keep_keys(doc, xref, LAYER_GROUP_KEYS)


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


def strip_marked_content(stream: bytes) -> bytes | None:
    """The content stream without its marked-content operators and their operands, but for the markers of layers;
    the rest is copied as is. None when this would remove something after an inline image: where the image's data
    ends is only a guess, so the stream is better left as it is."""
    out = bytearray()
    start = i = 0
    first_operand = None
    open_markers = []  # whether each marked-content sequence still open is kept
    after_inline_image = False
    while i < len(stream):
        if stream[i] == ord("("):
            i = end_of_string(stream, i)
            first_operand = first_operand or b"("
            continue
        token = TOKEN.match(stream, i)
        if not token:  # a stray ")"
            i += 1
            continue
        i = token.end()
        word = token.group()
        if word[:1] in b"%/<>[]{}+-.0123456789" or word.isspace() or word in (b"true", b"false", b"null"):
            if not (word.isspace() or word[:1] == b"%"):
                first_operand = first_operand or word
            continue  # an operand
        if word == b"BI":  # an inline image, whose data runs to EI
            data = INLINE_IMAGE_DATA.search(stream, i)
            i = data.end() if data else len(stream)
            after_inline_image = True
        keep = word not in MARKED_CONTENT
        if word in (b"BDC", b"BMC"):
            keep = word == b"BDC" and first_operand == b"/OC"
            open_markers.append(keep)
        elif word == b"EMC":
            keep = open_markers.pop() if open_markers else False
        if keep:
            out += stream[start:i]
        elif after_inline_image:
            return None
        start = i
        first_operand = None
    return bytes(out + stream[start:])


def remove_marked_content(doc: pymupdf.Document):
    """Removes from the page content what marks it without drawing it (but for layers), and the /Properties resources
    that are not layers: both can carry text."""
    pdf = pymupdf._as_pdf_document(doc)
    streams = {xref for page in doc for xref in page.get_contents()}
    for xref in range(1, doc.xref_length()):
        if doc.xref_get_key(xref, "Subtype")[1] == "/Form" or doc.xref_get_key(xref, "PatternType")[1] == "1":
            streams.add(xref)
        properties = pymupdf.mupdf.pdf_dict_getp(pymupdf.mupdf.pdf_load_object(pdf, xref), "Resources/Properties")
        for n in reversed(range(pymupdf.mupdf.pdf_dict_len(properties))):
            kind = pymupdf.mupdf.pdf_dict_gets(pymupdf.mupdf.pdf_dict_get_val(properties, n), "Type")
            if pymupdf.mupdf.pdf_to_name(kind) not in ("OCG", "OCMD"):
                pymupdf.mupdf.pdf_dict_del(properties, pymupdf.mupdf.pdf_dict_get_key(properties, n))
    for xref in streams:
        stream = doc.xref_stream(xref)
        if stream and any(word in stream for word in MARKED_CONTENT):
            stripped = strip_marked_content(stream)
            if stripped is not None and stripped != stream:
                doc.update_stream(xref, stripped)


def off_page_text(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """The text that /layout leaves out because it is drawn outside the page, one rectangle per run of characters
    of a line. Pages whose text blocks all lie on the page are told apart without listing their characters."""
    everywhere = page.get_textpage(flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_MEDIABOX_CLIP,
                                   clip=pymupdf.INFINITE_RECT())
    # Characters are placed in the unrotated page, from the top-left corner of its CropBox.
    area = pymupdf.Rect(0, 0, page.cropbox.width, page.cropbox.height)
    if all(pymupdf.Rect(block[:4]) in area for block in everywhere.extractBLOCKS()):
        return []
    seen = {ch["bbox"] for block in page.get_text("rawdict")["blocks"] if block["type"] == 0
            for line in block["lines"] for span in line["spans"] for ch in span["chars"]}
    runs = []
    for block in everywhere.extractRAWDICT()["blocks"]:
        for line in block.get("lines", []):
            run = None
            for ch in (ch for span in line["spans"] for ch in span["chars"]):
                if ch["bbox"] in seen:
                    run = None
                elif run is None:
                    run = pymupdf.Rect(ch["bbox"])
                    runs.append(run)
                else:
                    run.include_rect(ch["bbox"])
    return runs


def layout(data: bytes, max_pages: int | None = None) -> dict:
    """The text rebuilt from `page.get_text("rawdict")` (lines and pages separated by "\\n") and, for each character
    text[i], its box [page, x0, y0, x1, y1] in PDF points, or None for the line breaks added here."""
    doc = open_pdf(data, for_layout=True)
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
    doc = open_pdf(data, for_layout=False)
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
            for rect in off_page_text(page):
                page.add_redact_annot(rect, fill=False)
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
