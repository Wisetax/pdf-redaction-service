# pdf-redaction-service

A small stateless HTTP service that reads the text layout of a PDF and applies true redactions to it, built on [PyMuPDF](https://github.com/pymupdf/PyMuPDF).

Nothing is stored between calls and nothing the service receives is logged.

## Licence

GNU Affero General Public License v3.0, see `LICENSE`. PyMuPDF is itself distributed under the AGPL-3.0.

## Run

```
docker build -t pdf-redaction-service .
docker run -p 8633:8633 pdf-redaction-service
```

## Test

```
pip install -r requirements.txt pytest httpx
pytest
```

## API

Coordinates are PDF points in the page's unrotated frame, origin at the top-left of the CropBox. Text offsets are Unicode code points.

### `POST /layout?max_pages=N`

Body: the PDF (`application/pdf`). `max_pages` is optional; above it the answer is 413.

Form fields and annotations are turned into page content, by `/layout` and `/redact` alike, so that redacting their text removes it.

```json
{
  "pages": [{"width": 595.0, "height": 842.0, "rotation": 0}],
  "text": "First line\nSecond line\n",
  "chars": [[0, 72.0, 89.4, 78.1, 104.5], null]
}
```

- `pages`: the size of each page as displayed (rotation applied) and its rotation in degrees, clockwise.
- `text`: the text of the document, lines and pages separated by `\n`.
- `chars`: one entry per character of `text`, `[page, x0, y0, x1, y1]`, or `null` for the line breaks the service adds.

400 when the PDF is unreadable or password-protected.

### `POST /redact`

```json
{
  "pdf": "<base64>",
  "boxes": [{"page": 0, "x0": 72.0, "y0": 89.4, "x1": 140.2, "y1": 104.5, "texts": ["[Person]", "[P.]"]}]
}
```

Answer: the redacted PDF (`application/pdf`). The text under each box is removed from the file, not painted over, and a black rectangle is drawn in its place. Images are not redacted. `texts` is optional: the first text that stays readable in the rectangle is written on it in white, else the one that fits largest, else nothing.

The file keeps only the entries that draw its pages, since only page content is redacted: the catalog keeps the page tree, the layer settings and the output intents (colour profiles), the page tree what pages inherit from it, pages their content, resources, boxes, rotation and transparency group, and images and forms the keys that draw them. Bookmarks, named destinations, page labels, actions and JavaScript, the structure tree, metadata, attached files, links, annotations, thumbnails, application data and image descriptions go. Page content itself is never rewritten.

Known limits, where text can remain in the file:

- Hidden layers: their content and the layers' names stay in the file, hidden as in the input. Annotations in a hidden layer are deleted; those tied to a group of layers are drawn on the page.
- Text drawn outside the page (beyond its CropBox): `/layout` does not give it, and it is not removed.
- Text drawn but not seen: clipped away, inside a tiling pattern, at a size of 0. `/layout` does not give it. Text inside a soft mask is given by `/layout`, but redacting it leaves it in the file.
- Replacement text and descriptions inside page content (`/ActualText`, `/Alt` on marked content).
- Resources shared between pages: a form redacted on one page stays as it was in the resources of the others.
- Names that are part of the drawing: font and glyph names, and the names given to resources.
- Extra entries in fonts, graphics states, patterns, shadings and colour spaces (a `/Metadata` stream for instance): only the catalog, the page tree, pages, images and forms are filtered.
- Data inside images, JPEG comment and EXIF segments for instance.

Each box is trimmed by 15 % at the top and at the bottom before redaction, so that a box taken from `/layout` does not remove the characters of the neighbouring lines.

400 when the PDF is unreadable, when `pdf` is not base64, or when a box names a page that does not exist.

### `GET /health`

`{"ok": true}`.
