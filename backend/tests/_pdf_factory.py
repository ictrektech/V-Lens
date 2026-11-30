"""Minimal hand-written PDF fixtures for document parser tests.

Keeping the PDF syntax local avoids adding reportlab/fpdf as test dependencies.
The files are valid PDF 1.4 with one page, one Helvetica font and a raw content
stream; pdfplumber reads them like any other digital PDF.
"""

from __future__ import annotations

from io import BytesIO


def _build_pdf(stream: bytes, width: int = 612, height: int = 792) -> bytes:
    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        (
            f"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n"
        ).encode("ascii"),
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        (
            f"5 0 obj << /Length {len(stream)} >> stream\n".encode("ascii")
            + stream
            + b"endstream endobj\n"
        ),
    ]

    out = BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for obj in objects:
        offsets.append(out.tell())
        out.write(obj)

    xref_pos = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.write(
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return out.getvalue()


def make_table_pdf() -> bytes:
    """One page with a title, a body line and a 3x3 ruled table."""
    stream = b"""
0.7 w
72 640 m 372 640 l S
72 610 m 372 610 l S
72 580 m 372 580 l S
72 550 m 372 550 l S
72 640 m 72 550 l S
172 640 m 172 550 l S
272 640 m 272 550 l S
372 640 m 372 550 l S
BT
/F1 18 Tf
72 720 Td (Annual Report 2026) Tj
ET
BT
/F1 10 Tf
72 700 Td (This is a simple document.) Tj
ET
BT
/F1 10 Tf
80 620 Td (Item) Tj
100 0 Td (Qty) Tj
100 0 Td (Price) Tj
-200 -30 Td (Monitor) Tj
100 0 Td (10) Tj
100 0 Td (1200.00) Tj
-200 -30 Td (Keyboard) Tj
100 0 Td (20) Tj
100 0 Td (150.00) Tj
ET
"""
    return _build_pdf(stream)


def make_blank_pdf() -> bytes:
    """One page with no text layer, used to exercise the OCR fallback."""
    return _build_pdf(b"\n")


def make_rotated_pdf() -> bytes:
    """One normal text line plus a rotated page header that must be ignored."""
    stream = b"""
BT
/F1 12 Tf
72 700 Td (Normal line with enough text for the text layer.) Tj
ET
BT
/F1 12 Tf
0 1 -1 0 40 400 Tm
(ROTATED HEADER) Tj
ET
"""
    return _build_pdf(stream)
