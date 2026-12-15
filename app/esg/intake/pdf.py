"""Pages of an uploaded document: count, images, and the text layer with character boxes.

PDFium (``pypdfium2``) draws the pages; Pillow handles photos. Boxes are
returned normalised to the page, origin top-left: ``[x, y, w, h]`` in 0..1.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

MAX_PAGES = 10
PAGE_PX = 1400  # width of a page image: enough for the model to read small print, small enough to send


class Unreadable(Exception):
    """The file is not a document we can open."""


@dataclass
class TextLayer:
    page: int  # 1-based
    text: str
    boxes: list[tuple[float, float, float, float]]  # per character: left, bottom, right, top (PDF points)
    width: float
    height: float

    def bbox(self, i: int, j: int) -> list[float] | None:
        """Box around characters i..j-1, normalised, or None when they have no extent."""
        bs = [b for b in self.boxes[i:j] if b[2] > b[0] and b[3] > b[1]]
        if not bs:
            return None
        left, bottom, right, top = min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs)
        pad = 1.5
        left, bottom, right, top = left - pad, bottom - pad, right + pad, top + pad
        return [round(left / self.width, 4), round(1 - top / self.height, 4), round((right - left) / self.width, 4),
                round((top - bottom) / self.height, 4)]


def is_pdf(content: bytes, mime: str) -> bool:
    return mime == "application/pdf" or content[:5] == b"%PDF-"


def _pdf(content: bytes):
    import pypdfium2 as pdfium

    try:
        return pdfium.PdfDocument(content)
    except Exception as e:  # noqa: BLE001 - any parse failure means the same to the user
        raise Unreadable("The PDF could not be opened. It may be damaged or password-protected.") from e


def page_count(content: bytes, mime: str) -> int:
    if not is_pdf(content, mime):
        return 1
    pdf = _pdf(content)
    try:
        return len(pdf)
    finally:
        pdf.close()


def text_layers(content: bytes, mime: str, max_pages: int = MAX_PAGES) -> list[TextLayer]:
    """The printed text of each page with the position of every character. Photos have none."""
    if not is_pdf(content, mime):
        return []
    pdf = _pdf(content)
    out: list[TextLayer] = []
    try:
        for n in range(min(len(pdf), max_pages)):
            page = pdf[n]
            w, h = page.get_size()
            tp = page.get_textpage()
            count = tp.count_chars()
            text = tp.get_text_range(0, count) if count else ""
            if len(text) != count:  # rare: rebuild so text and boxes line up one to one
                text = "".join(tp.get_text_range(i, 1) or " " for i in range(count))
            boxes = [tp.get_charbox(i) for i in range(count)]
            out.append(TextLayer(n + 1, text, boxes, w, h))
            tp.close()
            page.close()
    finally:
        pdf.close()
    return out


def _png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_pages(content: bytes, mime: str, max_pages: int = MAX_PAGES, width_px: int = PAGE_PX) -> list[tuple[bytes, int, int]]:
    """PNG images of the first pages, ``width_px`` wide. A photo becomes one page, turned upright."""
    if is_pdf(content, mime):
        pdf = _pdf(content)
        out = []
        try:
            for n in range(min(len(pdf), max_pages)):
                page = pdf[n]
                w, _ = page.get_size()
                img = page.render(scale=width_px / w).to_pil().convert("RGB")
                out.append((_png(img), img.width, img.height))
                page.close()
        finally:
            pdf.close()
        return out
    from PIL import Image, ImageOps

    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(content))).convert("RGB")
    except Exception as e:  # noqa: BLE001
        raise Unreadable("The photo could not be opened. Take it again or upload a PDF.") from e
    if img.width > width_px:
        img = img.resize((width_px, round(img.height * width_px / img.width)))
    return [(_png(img), img.width, img.height)]
