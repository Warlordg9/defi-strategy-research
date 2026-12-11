"""Build the five-page course whitepaper from docs/whitepaper.md."""

import argparse
import re
from pathlib import Path
from xml.sax.saxutils import escape

from pypdf import PdfReader
from reportlab.graphics.shapes import Drawing, Line, Rect, String
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

INK = colors.HexColor("#192b3b")
MUTED = colors.HexColor("#526477")
TEAL = colors.HexColor("#17645e")
PALE = colors.HexColor("#eaf5f3")
RULE = colors.HexColor("#dce4e9")
FONT_PATH = Path("/usr/share/fonts/truetype/dejavu")
PDF_W, PDF_H = A4
MARGIN = 49
WIDTH = PDF_W - 2 * MARGIN


def register_fonts():
    for name, file in (("Paper", "DejaVuSans.ttf"), ("PaperBold", "DejaVuSans-Bold.ttf")):
        pdfmetrics.registerFont(TTFont(name, str(FONT_PATH / file)))
    pdfmetrics.registerFontFamily("Paper", normal="Paper", bold="PaperBold",
                                  italic="Paper", boldItalic="PaperBold")


def style(name, size, leading, color=INK, bold=False, before=0, after=0):
    return ParagraphStyle(
        name, fontName="PaperBold" if bold else "Paper", fontSize=size, leading=leading,
        alignment=TA_LEFT, textColor=color, spaceBefore=before, spaceAfter=after,
        splitLongWords=False,
    )


def markup(value):
    safe = escape(value.replace(chr(96), ""))
    safe = re.sub(r"\*\*(.*?)\*\*", r"<b>\1</b>", safe)
    return re.sub(r"(?<![='])(https://[^\s<>]+)",
                  lambda match: "<link color='#17645e' href='%s'>%s</link>" %
                  (match[0], match[0]), safe)


def data_table(lines):
    rows = []
    for line in lines:
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if all(re.fullmatch(r"[-: ]+", cell) for cell in cells):
            continue
        rows.append(cells)
    n = len(rows[0])
    leading_width = 0.30 if n == 2 else 0.43
    widths = [WIDTH * leading_width] + [WIDTH * (1 - leading_width) / (n - 1)] * (n - 1)
    body = style("Cell", 8.6, 12.5)
    heading = style("Header", 8.6, 12.5, bold=True)
    table = Table([[Paragraph(markup(cell), heading if i == 0 else body) for cell in row]
                   for i, row in enumerate(rows)], colWidths=widths, hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), PALE),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f5f8fa")]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, -1), 0.35, RULE),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    return table


def chart(encoded):
    unit, items = encoded.split(";", 1) if ";" in encoded else ("%", encoded)
    values = [(label, float(value)) for label, value in
              [pair.split("=", 1) for pair in items.split("|")]]
    height = 16 * len(values) + 10
    plot = Drawing(WIDTH, height)
    left = 95
    right = WIDTH - 70
    negative = any(value < 0 for _, value in values)
    zero = (left + right) / 2 if negative else left
    span = right - zero
    scale = span / max(1.0, max(abs(value) for _, value in values))
    plot.add(Line(zero, 5, zero, height - 2, strokeColor=RULE))
    for i, (label, value) in enumerate(values):
        y = height - 13 - i * 16
        plot.add(String(0, y, label, fontName="Paper", fontSize=8, fillColor=MUTED))
        bar = value * scale
        if bar:
            color = TEAL if value > 0 else colors.HexColor("#9a513f")
            plot.add(Rect(min(zero, zero + bar), y - 1, abs(bar), 7, fillColor=color, strokeColor=None))
        shown = f"{value:+.2f}" if unit != "%" else f"{value:.2f}"
        plot.add(String(right + 7, y, shown.replace(".", ",") + ("%" if unit == "%" else ""),
                        fontName="Paper", fontSize=8, fillColor=INK))
    return plot


def compose(source):
    title = style("Title", 25, 32, bold=True, after=13)
    section = style("Section", 13, 17, color=TEAL, bold=True, before=8, after=5)
    paragraph = style("Paragraph", 9.7, 14.6, after=8)
    fine = style("Fine", 8.4, 12, color=MUTED, after=4)
    callout = style("Callout", 10, 15, bold=True, after=9)
    callout.backColor = PALE
    callout.borderPadding = 7
    pages = source.split("<!-- page -->")
    if len(pages) != 5:
        raise ValueError("The whitepaper must contain exactly five source pages")
    story = []
    for page in pages:
        if story:
            story.append(PageBreak())
        lines = iter(page.strip().splitlines())
        pending = []
        for raw in lines:
            if raw.startswith("|"):
                pending.append(raw)
                continue
            if pending:
                story.extend((data_table(pending), Spacer(1, 8)))
                pending = []
            text = raw.strip()
            if not text:
                continue
            if text.startswith("<!-- chart ") and text.endswith(" -->"):
                story.append(chart(text[len("<!-- chart "):-len(" -->")]))
            elif text.startswith("# "):
                story.append(Paragraph(markup(text[2:]), title))
            elif text.startswith("## "):
                story.append(Paragraph(markup(text[3:]), section))
            elif text.startswith("> "):
                story.append(Paragraph(markup(text[2:]), callout))
            elif text.startswith("- "):
                story.append(Paragraph(markup("• " + text[2:]), paragraph))
            elif text.startswith("https://"):
                story.append(Paragraph(markup(text), fine))
            else:
                story.append(Paragraph(markup(text), paragraph))
        if pending:
            story.append(data_table(pending))
    return story


def decorate(canvas, doc):
    canvas.setStrokeColor(RULE)
    canvas.line(MARGIN, 43, PDF_W - MARGIN, 43)
    canvas.setFont("Paper", 8)
    canvas.setFillColor(MUTED)
    canvas.drawString(MARGIN, 29, "DEFI STRATEGY FACTORY")
    canvas.drawRightString(PDF_W - MARGIN, 29, f"{doc.page} / 5")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("pdf", type=Path)
    args = parser.parse_args()
    register_fonts()
    text = args.source.read_text(encoding="utf-8")
    document = SimpleDocTemplate(str(args.pdf), pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN,
                                 topMargin=46, bottomMargin=57, title="DeFi Strategy Factory",
                                 author="Даниил Дорошенко")
    document.build(compose(text), onFirstPage=decorate, onLaterPages=decorate)
    pdf = PdfReader(args.pdf)
    if len(pdf.pages) != 5 or any(len(page.extract_text() or "") < 350 for page in pdf.pages):
        raise SystemExit("PDF failed page count or readable text validation")
    if "DeFi Strategy Factory" not in pdf.pages[0].extract_text():
        raise SystemExit("PDF failed title validation")
    print("Five readable pages verified.")


if __name__ == "__main__":
    main()
