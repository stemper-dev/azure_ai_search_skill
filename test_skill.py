"""Run against the local stack with docker compose exec -T wrapper python - < test_skill.py."""

import base64
import io
import json
import os
import unittest
import urllib.error
import urllib.request
import zipfile

from PIL import Image, ImageDraw, ImageFont

URL = "http://127.0.0.1:8000/azure-search/docling"


def record(name, content, field="$content"):
    encoded = base64.b64encode(content).decode()
    data = {field: encoded} if field else encoded
    if field == "data":
        data["$type"] = "file"
    return {"recordId": name, "data": {"file_name": name, "file_data": data}}


def post(records):
    request = urllib.request.Request(
        URL,
        json.dumps({"values": records}).encode(),
        {"Content-Type": "application/json", "x-api-key": os.environ["WRAPPER_SECRET"]},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)["values"]


def archive(parts):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as file:
        for name, blob in parts.items():
            file.writestr(name, blob)
    return buf.getvalue()


class SkillTests(unittest.TestCase):
    def test_authentication_before_parsing(self):
        for headers in ({}, {"x-api-key": "invalid"}):
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(URL, b"broken", headers), timeout=5)
            with error.exception as response:
                self.assertEqual(response.code, 401)

    def test_batch_and_chunk_contract(self):
        records = [
            record("a.txt", b"Z" * 2500, None),
            record("b.pdf", b"invalid"),
            record("c.csv", b"Berlin,42", "base64"),
            record("d.txt", b"  ", "content"),
        ]
        rows = post(records)
        self.assertEqual([r["recordId"] for r in rows], [r["recordId"] for r in records])
        self.assertEqual(rows[0]["data"]["chunks"], [{"text": "Z" * 2000}, {"text": "Z" * 1000}])
        self.assertTrue(rows[1]["errors"])
        self.assertFalse(rows[1]["data"]["chunks"])
        self.assertEqual(rows[2]["data"]["chunks"], [{"text": "Berlin,42"}])
        self.assertTrue(rows[3]["warnings"])

    def test_office_text(self):
        paragraph = "<doc><p><r><t>Berlin</t></r></p></doc>"
        doc = {"word/document.xml": paragraph}
        deck = {"ppt/presentation.xml": "<p/>", "ppt/slides/slide1.xml": paragraph}
        book = {
            "xl/workbook.xml": "<book/>",
            "xl/sharedStrings.xml": "<sst><si><t>Berlin</t></si></sst>",
            "xl/worksheets/sheet1.xml": '<sheet><row><c t="s"><v>0</v></c></row></sheet>',
        }
        records = [
            record(name, archive(parts))
            for name, parts in [("a.docx", doc), ("b.pptx", deck), ("c.xlsx", book)]
        ]
        for row in post(records):
            self.assertFalse(row["errors"])
            self.assertEqual(row["data"]["chunks"], [{"text": "Berlin"}])

    def test_scanned_pdf(self):
        page = Image.new("RGB", (1100, 340), "white")
        draw = ImageDraw.Draw(page)
        draw.text(
            (40, 80),
            "Berlin Rechnung 7865",
            font=ImageFont.truetype("DejaVuSans.ttf", 62),
            fill="black",
        )
        pdf = io.BytesIO()
        page.save(pdf, "PDF", resolution=200)
        (result,) = post([record("scan.pdf", pdf.getvalue(), "data")])
        self.assertFalse(result["errors"])
        text = result["data"]["chunks"][0]["text"]
        self.assertIn("<image-content-ocr>", text)
        self.assertIn("7865", text)


if __name__ == "__main__":
    unittest.main()
