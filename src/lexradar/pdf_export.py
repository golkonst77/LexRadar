"""Small offline Unicode PDF export using pypdf and an installed TrueType font."""

import os
import struct
import textwrap
from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)


def _dict(**values):
    return DictionaryObject({NameObject("/" + k): v for k, v in values.items()})


def _glyph_map(font):
    """Read a Windows BMP cmap (format 4); reject unsupported fonts explicitly."""
    tables = {}
    for i in range(struct.unpack_from(">H", font, 4)[0]):
        tag, _, offset, size = struct.unpack_from(">4sIII", font, 12 + 16 * i)
        tables[tag] = (offset, size)
    cmap = tables[b"cmap"][0]
    for i in range(struct.unpack_from(">H", font, cmap + 2)[0]):
        platform, encoding, offset = struct.unpack_from(">HHI", font, cmap + 4 + i * 8)
        base = cmap + offset
        if platform == 3 and encoding == 1 and struct.unpack_from(">H", font, base)[0] == 4:
            break
    else:
        raise ValueError("Font requires Windows BMP cmap format 4")
    count = struct.unpack_from(">H", font, base + 6)[0] // 2
    ends = base + 14
    starts = ends + 2 * count + 2
    deltas = starts + 2 * count
    ranges = deltas + 2 * count
    mapping = bytearray(131072)
    for i in range(count):
        end = struct.unpack_from(">H", font, ends + 2 * i)[0]
        start = struct.unpack_from(">H", font, starts + 2 * i)[0]
        delta = struct.unpack_from(">h", font, deltas + 2 * i)[0]
        distance = struct.unpack_from(">H", font, ranges + 2 * i)[0]
        for code in range(start, end + 1):
            glyph = code
            if distance:
                glyph = struct.unpack_from(
                    ">H", font, ranges + 2 * i + distance + 2 * (code - start)
                )[0]
            if glyph or not distance:
                glyph = (glyph + delta) & 65535
            struct.pack_into(">H", mapping, 2 * code, glyph)
    return bytes(mapping)


def write_pdf(lines, output: Path, *, font_path: Path | None = None, proof_mark: tuple[str, str] | None = None):
    """Export plain text with embedded Cyrillic font; no browser, URLs or JavaScript."""
    font_path = font_path or Path("/usr/share/fonts/truetype/freefont/FreeMono.ttf")
    font_bytes = font_path.read_bytes()
    glyphs = _glyph_map(font_bytes)
    if proof_mark:
        pages = []
        for section in lines:
            wrapped = [
                (style, part)
                for style, line in section
                for part in (textwrap.wrap(line, width=88 if style != "heading" else 61) or [""])
            ]
            pages.extend(wrapped[i : i + 43] for i in range(0, len(wrapped), 43))
    else:
        text_lines = []
        for line in lines:
            text_lines.extend(textwrap.wrap(str(line), width=88) or [""])
        pages = [[("plain", line) for line in text_lines[i : i + 54]]
                 for i in range(0, len(text_lines), 54)]
    for char in "".join(line for page in pages for _, line in page) + "".join(proof_mark or ()):
        code = ord(char)
        if code > 65535 or (not char.isspace() and glyphs[code * 2 : code * 2 + 2] == b"\0\0"):
            raise ValueError(f"PDF font does not cover U+{code:04X}")
    writer = PdfWriter()

    def stream(data):
        obj = DecodedStreamObject()
        obj.set_data(data)
        return writer._add_object(obj)

    descriptor = writer._add_object(
        _dict(
            Type=NameObject("/FontDescriptor"),
            FontName=NameObject("/FreeMono"),
            Flags=NumberObject(33),
            FontBBox=ArrayObject([NumberObject(x) for x in [-1000, -500, 2000, 1500]]),
            ItalicAngle=NumberObject(0),
            Ascent=NumberObject(800),
            Descent=NumberObject(-200),
            CapHeight=NumberObject(700),
            StemV=NumberObject(80),
            FontFile2=stream(font_bytes),
        )
    )
    descendant = writer._add_object(
        _dict(
            Type=NameObject("/Font"),
            Subtype=NameObject("/CIDFontType2"),
            BaseFont=NameObject("/FreeMono"),
            FontDescriptor=descriptor,
            CIDSystemInfo=_dict(
                Registry=TextStringObject("Adobe"),
                Ordering=TextStringObject("Identity"),
                Supplement=NumberObject(0),
            ),
            DW=NumberObject(600),
            CIDToGIDMap=stream(glyphs),
        )
    )
    unicode_map = b"""/CIDInit /ProcSet findresource begin
12 dict begin begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /Adobe-Identity-UCS def /CMapType 2 def
1 begincodespacerange <0000> <FFFF> endcodespacerange
1 beginbfrange <0000> <FFFF> <0000> endbfrange
endcmap CMapName currentdict /CMap defineresource pop end end"""
    font = writer._add_object(
        _dict(
            Type=NameObject("/Font"),
            Subtype=NameObject("/Type0"),
            BaseFont=NameObject("/FreeMono"),
            Encoding=NameObject("/Identity-H"),
            DescendantFonts=ArrayObject([descendant]),
            ToUnicode=stream(unicode_map),
        )
    )
    def text(line):
        return "<" + line.encode("utf-16-be").hex() + "> Tj"

    for number, lines_on_page in enumerate(pages, start=1):
        page = writer.add_blank_page(width=595, height=842)
        page[NameObject("/Resources")] = _dict(Font=_dict(F1=font))
        if proof_mark:
            content = [
                "0.706 0.137 0.094 RG 2 w 36 779 m 559 779 l S",
                "BT /F1 20 Tf 0.706 0.137 0.094 rg 36 790 Td " + text("LexRadar") + " ET",
                "BT /F1 10 Tf 0.392 0.455 0.545 rg 350 792 Td "
                + text("Правовой стресс-тест") + " ET",
                "0.886 0.910 0.941 RG 0.8 w 36 65 m 559 65 l S",
                "BT /F1 9 Tf 11 TL 0.392 0.455 0.545 rg 36 51 Td "
                + text(proof_mark[0]) + " T* " + text(proof_mark[1]) + " ET",
                f"BT /F1 10 Tf 545 40 Td {text(str(number))} ET",
                "BT 15 TL 36 751 Td",
            ]
            for style, line in lines_on_page:
                color = "0.706 0.137 0.094" if style == "risk" else "0.118 0.161 0.231"
                size = 14 if style == "heading" else 9.8
                content.append(f"/F1 {size} Tf {color} rg {text(line)} T*")
        else:
            content = ["BT /F1 10 Tf 13 TL 32 804 Td"]
            content.extend(text(line) + " T*" for _, line in lines_on_page)
        content.append("ET")
        page[NameObject("/Contents")] = stream("\n".join(content).encode("ascii"))
    with output.open("xb") as target:
        writer.write(target)


def write_html_pdf(html: str, output: Path, *, proposal_print_style: bool = True, stress_test: bool = False):
    """Client PDF from the same HTML/CSS, with all external requests disabled."""
    from playwright.sync_api import sync_playwright

    if output.exists():
        raise FileExistsError(output)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("LEXRADAR_CHROMIUM_PATH"),
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        try:
            context = browser.new_context(java_script_enabled=False, offline=True)
            context.route("**/*", lambda route: route.abort())
            page = context.new_page()
            # Word's named page and keep-together containers can emit a blank first sheet.
            print_style = """<style>@media print {
                .WordSection1 { page: auto !important; }
                .paper, .section { break-inside: auto !important; }
                h2, h3 { break-after: avoid !important; }
                .motivation-block { break-inside: avoid; }
                div[style*="border:solid #F7C6C1"] { break-inside: avoid; }
            }</style>"""
            if proposal_print_style:
                html = html.replace("</head>", print_style + "</head>", 1)
            options = {}
            if stress_test:
                # Render the approved footer in Chromium's reserved page margin.
                before, opening, rest = html.partition("<footer>")
                footer, closing, after = rest.partition("</footer>")
                if not opening or not closing or not footer.strip():
                    raise ValueError("Approved stress-test footer missing")
                html = before + after
                options = dict(display_header_footer=True, header_template="<span></span>",
                               footer_template=('<div style="width:100%;margin:0 16mm 6mm;'
                                                'border-top:1px solid #d4dce6;padding-top:4pt;'
                                                "font:8pt Arial,'DejaVu Sans',sans-serif;"
                                                'color:#536174">' + footer + '</div>'))
            page.set_content(html, wait_until="domcontentloaded")
            if stress_test and '<script id="complaint-print-layout">' in html:
                # Evaluate only the layout code from the local approved template.
                template = (
                    Path(__file__).resolve().parents[2]
                    / "approved-templates" / "Legal_Complaint_Visual_v3.html"
                )
                script = template.read_text(encoding="utf-8").split(
                    '<script id="complaint-print-layout">', 1
                )[1].split("</script>", 1)[0]
                page.emulate_media(media="print")
                page.evaluate(f"() => {{ {script}\nfitComplaintPrintPage(); }}")
            content = page.pdf(format="A4", print_background=True, prefer_css_page_size=True, **options)
        finally:
            browser.close()
    with output.open("xb") as target:
        target.write(content)
