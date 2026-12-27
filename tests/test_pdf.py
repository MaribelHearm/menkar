"""Direct fetch extracts text from PDFs locally."""
import unittest

import httpx

from menkar.backends import Backends
from menkar.config import Settings

PUBLIC = "https://93.184.215.14/paper.pdf"


def tiny_pdf(text: str) -> bytes:
    """Single-page PDF with a real text layer, offsets computed so the xref is valid."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Title (Tiny Paper) >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info 6 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


class PdfTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_layer_is_extracted(self):
        body = tiny_pdf("Retry-After handling is described in section four of this document.")
        b = Backends(Settings(), transport=httpx.MockTransport(
            lambda r: httpx.Response(200, content=body, headers={"content-type": "application/pdf"})))
        content, error, final_url, content_type, title = await b.fetch_direct(PUBLIC)
        self.assertIsNone(error)
        self.assertIn("[page 1]", content)
        self.assertIn("Retry-After handling", content)
        self.assertEqual((content_type, title), ("application/pdf", "Tiny Paper"))

    async def test_pdf_without_text_falls_through(self):
        body = tiny_pdf("")
        b = Backends(Settings(), transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))
        content, error, *_ = await b.fetch_direct(PUBLIC)
        self.assertEqual(content, "")
        self.assertIn("pdf_without_text_layer", error)


if __name__ == "__main__":
    unittest.main()
