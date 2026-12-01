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

`/layout` and `/redact` read the PDF as it is displayed. What its layers (optional content) hide is deleted, then the layers themselves, so the page shows what it showed. Form fields and annotations are turned into page content, so that redacting their text removes it.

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

The file keeps nothing but what draws its pages, since only page content is redacted. The catalog keeps the page tree alone, so bookmarks, named destinations, page labels, actions and JavaScript, the structure tree, metadata and attached files go. Pages keep their content, resources, boxes, rotation and transparency group, and take in what they inherited from the page tree, so links, annotations, thumbnails and application data go. Each page keeps only the resources its content uses. Images and forms keep only the keys that draw them (their descriptions, names and metadata go). Marked-content operators are removed from content streams with what they carry (replacement text, descriptions).

Known limits, where text can still remain in the file:

- Text drawn outside the page (beyond its CropBox): `/layout` does not give it, and it is not removed.
- Text that is drawn but cannot be seen: clipped away, inside a tiling pattern, at a font size or a horizontal scale of 0. `/layout` does not give it, and it is not removed. Text inside a soft mask is given by `/layout`, but redacting it leaves it in the file.
- Names that are part of the drawing: font and glyph names, and the names given to resources in the page content.
- What fonts, graphics states, shadings and colour profiles carry beyond what draws them: they are kept as they are, and so is marked content inside the glyphs of Type 3 fonts.
- Data inside images, JPEG comment and EXIF segments for instance: images are copied as they are.
- A content stream whose marked content comes after an inline image is left as it is, marked content included: where the image's data ends can only be guessed, and a wrong guess would damage the image.
- For the same reason, a file whose hidden layer content cannot be cut out with certainty (after an inline image, or with markers that do not pair up) keeps its layers as they are, still hidden, names included.

Deleting hidden layers keeps what the default view shows: content shown only in print disappears, and content hidden only in print now prints. Which layers are hidden is decided as MuPDF reads them.

Each box is trimmed by 15 % at the top and at the bottom before redaction, so that a box taken from `/layout` does not remove the characters of the neighbouring lines.

400 when the PDF is unreadable, when `pdf` is not base64, or when a box names a page that does not exist.

### `GET /health`

`{"ok": true}`.
