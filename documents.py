"""One document per worker. Only the validated extension enters argv."""

import io
import math
import os
import re
import resource
import subprocess
import sys
import zipfile
from collections import Counter
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath

from defusedxml import ElementTree
from PIL import Image, ImageOps

MAX_PIXELS = 12_000_000
MAX_PAGES = 100
MAX_TEXT = 500_000
Image.MAX_IMAGE_PIXELS = MAX_PIXELS
IMAGE_TYPES = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".tif": "TIFF", ".tiff": "TIFF"}


def check(condition):
    if not condition:
        raise OverflowError


def recognize(image, *, sparse=False):
    """Use stdin for pixels only. Never pass a document path, URL or options from a request."""
    check(image.width * image.height <= MAX_PIXELS)
    png = io.BytesIO()
    image.convert("L").save(png, "PNG", compress_level=1)
    result = subprocess.run(
        [
            "tesseract",
            "stdin",
            "stdout",
            "-l",
            "deu+eng",
            "--oem",
            "1",
            "--dpi",
            "300",
            "--psm",
            "11" if sparse else "3",
        ],
        input=png.getvalue(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=True,
    )
    text = result.stdout.decode("utf-8").strip()
    return f"<image-content-ocr>\n{text}\n</image-content-ocr>" if text else ""


def images(raw, suffix):
    with Image.open(io.BytesIO(raw), formats=[IMAGE_TYPES[suffix]]) as image:
        check(image.n_frames <= MAX_PAGES)
        for index in range(image.n_frames):
            image.seek(index)
            check(image.width * image.height <= MAX_PIXELS)
            yield recognize(ImageOps.exif_transpose(image))


def pdf_pages(raw):
    import pypdfium2 as pdf

    with pdf.PdfDocument(raw) as document:
        check(0 < len(document) <= MAX_PAGES)
        for index in range(len(document)):
            with closing(document[index]) as page:
                with closing(page.get_textpage()) as layer:
                    check(layer.count_chars() <= MAX_TEXT)
                    text = layer.get_text_bounded().replace("\r", "").strip()
                    # CAD exports can contain thousands of glyphs with a broken Unicode map.
                    clean = re.sub(r"[\x00-\x08\x0b-\x1f\ufffd]", "", text)
                    broken = len(text) - len(clean) > 0.05 * len(text)
                    rotation = 0
                    if broken:
                        angles = Counter(
                            round(math.degrees(pdf.raw.FPDFText_GetCharAngle(layer, i)))
                            for i in range(min(layer.count_chars(), 512))
                        )
                        angle = angles.most_common(1)[0][0]
                        rotation = (-round(angle / 90) * 90 - page.get_rotation()) % 360
                    text = "" if broken else clean
                if text:
                    yield text
                # A page can contain digital text and a scanned floor plan together.
                # Render once, then crop large pictures to avoid duplicating page text.
                width, height = page.get_size()
                check(width > 0 and height > 0)
                scale = min(
                    400 / 72 if broken else 300 / 72,
                    math.sqrt(11_500_000 / (width * height)),
                    5000 / max(width, height),
                )
                regions = []
                if text:
                    for obj in page.get_objects(filter=[pdf.raw.FPDF_PAGEOBJ_IMAGE], max_depth=1):
                        left, bottom, right, top = obj.get_bounds()
                        if (right - left) * (top - bottom) >= width * height * 0.03:
                            regions.append((left, bottom, right, top))
                            check(len(regions) <= 16)
                    if not regions:
                        continue
                with closing(page.render(scale=scale, rotation=rotation, grayscale=True)) as bitmap:
                    image = bitmap.to_pil()
                    if not text:
                        yield recognize(image, sparse=broken)
                        continue
                    coords = bitmap.get_posconv(page)
                    for left, bottom, right, top in regions:
                        x1, y1 = coords.to_bitmap(left, top)
                        x2, y2 = coords.to_bitmap(right, bottom)
                        x1, x2 = max(0, min(x1, x2)), min(image.width, max(x1, x2))
                        y1, y2 = max(0, min(y1, y2)), min(image.height, max(y1, y2))
                        if x2 > x1 and y2 > y1:
                            yield recognize(image.crop((x1, y1, x2, y2)))


def office(raw, suffix):
    """Read only document text and embedded raster images. No extraction to disk."""
    main = {
        ".docx": "word/document.xml",
        ".pptx": "ppt/presentation.xml",
        ".xlsx": "xl/workbook.xml",
    }[suffix]
    folder = main.split("/")[0]
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        parts = archive.infolist()
        check(len(parts) <= 1500 and sum(p.file_size for p in parts) <= 48 * 1024**2)
        names = archive.namelist()
        if main not in names or any(n.lower().endswith("vbaproject.bin") for n in names):
            raise ValueError

        def xml(name):
            check(archive.getinfo(name).file_size <= 12 * 1024**2)
            return ElementTree.fromstring(archive.read(name), forbid_dtd=True)

        def runs(node):
            return "".join(t.text or "" for t in node.iterfind(".//{*}t"))

        if suffix == ".xlsx":
            shared = (
                [runs(s) for s in xml("xl/sharedStrings.xml")]
                if "xl/sharedStrings.xml" in names
                else []
            )
            for name in sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)):
                for row in xml(name).iterfind(".//{*}row"):
                    values = []
                    for cell in row.findall("{*}c"):
                        value = cell.findtext("{*}v", "")
                        if cell.get("t") == "s" and value:
                            value = shared[int(value)]
                        elif cell.get("t") == "inlineStr":
                            value = runs(cell)
                        values.append(value)
                    yield "\t".join(values)
        else:
            files = (
                [main]
                if suffix == ".docx"
                else sorted(
                    (n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                    key=lambda n: int(re.search(r"\d+", n).group()),
                )
            )
            for name in files:
                for paragraph in xml(name).iterfind(".//{*}p"):
                    yield runs(paragraph)
        for name in names:
            ext = PurePosixPath(name).suffix.lower()
            if name.startswith(folder + "/media/") and ext in IMAGE_TYPES:
                yield from images(archive.read(name), ext)


class HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        if not self.cdata_elem:
            self.parts.append(data)


def extract(raw, suffix):
    if suffix == ".pdf":
        parts = pdf_pages(raw)
    elif suffix in IMAGE_TYPES:
        parts = images(raw, suffix)
    elif suffix in {".docx", ".pptx", ".xlsx"}:
        parts = office(raw, suffix)
    else:
        text = raw.decode("utf-8-sig")
        if "\0" in text:
            raise ValueError
        if suffix == ".html":
            html = HTMLText()
            html.feed(text)
            html.close()
            text = "\n".join(html.parts)
        parts = [text]
    out = io.StringIO()
    for part in parts:
        if part.strip():
            out.write(part + "\n\n")
            check(out.tell() <= MAX_TEXT)
    return out.getvalue().strip()


if __name__ == "__main__":
    if sys.platform == "linux":
        # Bound worker growth above existing mappings, including architecture emulation.
        mapped = int(Path("/proc/self/statm").read_text().split()[0]) * os.sysconf("SC_PAGE_SIZE")
        resource.setrlimit(resource.RLIMIT_AS, (mapped + 384 * 1024**2,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (180, 180))
    try:
        suffix = sys.argv[1]
        source = sys.stdin.buffer if suffix == ".pdf" else sys.stdin.buffer.read()
        text = extract(source, suffix)
        sys.stdout.buffer.write(text.encode("utf-8"))
    except MemoryError, OverflowError, Image.DecompressionBombError:
        sys.exit(3)
    except subprocess.TimeoutExpired:
        sys.exit(4)
    except subprocess.CalledProcessError:
        sys.exit(5)
    except Exception:  # noqa: BLE001 - sanitize every parser failure at the worker boundary
        # Native library and parser errors can contain document content.
        sys.exit(2)
