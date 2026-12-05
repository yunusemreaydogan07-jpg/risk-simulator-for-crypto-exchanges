"""Generate canonical SVG architecture and flow diagrams for DemoBorsa.

Usage:
    python3 docs/diagrams/generate.py docs/diagrams

Produces:
    - mimari.svg: 12-component topology with 2-band Redis Streams (8 streams) and 27 edges
    - akislar.svg: Flow A (price drop), Flow B (withdrawal / LCR), Flow C (FTX overdue / HITL)
"""

from __future__ import annotations

import html
import os
import sys
from typing import Iterable

INK = "#1f2937"
GREY = "#6b7280"
SLATE = "#475569"
BORDER = "#94a3b8"
PROC = "#f3f4f6"
TRUTH = "#fde68a"
TRUTH_STROKE = "#92400e"
STREAM = "#e0f2fe"
STREAM_STROKE = "#0369a1"
BAND_BG = "#f0f9ff"
CRISIS_BG = "#fef2f2"
CRISIS_STROKE = "#b91c1c"
FONT = "font-family='Inter,Segoe UI,Helvetica,Arial,sans-serif'"

# Slightly conservative char width estimate so wrapped text never overflows in Chrome/SVG
BASE_CW = 7.2


def _char_width(size: float, bold: bool) -> float:
    return BASE_CW * (size / 13.0) * (1.08 if bold else 1.0)


def _wrap_paragraph(para: str, max_px: float, size: float, bold: bool) -> list[str]:
    cw = _char_width(size, bold)
    words = para.split(" ")
    lines: list[str] = []
    line = ""
    for word in words:
        candidate = (line + " " + word).strip()
        if len(candidate) * cw > max_px and line:
            lines.append(line)
            line = word
        else:
            line = candidate
    if line:
        lines.append(line)
    return lines


def _parse_block(text: str, inner_w: float, size: float) -> tuple[list[tuple[str, bool, float]], float]:
    """Parse markdown-bold headings and wrap all paragraphs within inner_w."""
    lines: list[tuple[str, bool, float]] = []
    for para in text.split("\n"):
        if para.startswith("**") and "**" in para[2:]:
            head, rest = para[2:].split("**", 1)
            combined = (head + rest).strip()
            for wrapped in _wrap_paragraph(combined, inner_w, size, bold=True):
                lines.append((wrapped, True, size))
        else:
            for wrapped in _wrap_paragraph(para, inner_w, size, bold=False):
                lines.append((wrapped, False, size))
    line_height = size * 1.38
    return lines, line_height


def _segment_intersects_rect(
    p1: tuple[float, float],
    p2: tuple[float, float],
    rect: tuple[float, float, float, float],
) -> bool:
    """Return True if an axis-aligned segment passes strictly inside rect (inset by 2px)."""
    rx, ry, rw, rh = rect
    x_min, x_max = rx + 2.0, rx + rw - 2.0
    y_min, y_max = ry + 2.0, ry + rh - 2.0
    if x_min >= x_max or y_min >= y_max:
        return False

    x1, y1 = p1
    x2, y2 = p2
    if abs(x1 - x2) < 1e-6:  # vertical
        sy1, sy2 = min(y1, y2), max(y1, y2)
        return (x_min < x1 < x_max) and (sy2 > y_min and sy1 < y_max)
    if abs(y1 - y2) < 1e-6:  # horizontal
        sx1, sx2 = min(x1, x2), max(x1, x2)
        return (y_min < y1 < y_max) and (sx2 > x_min and sx1 < x_max)
    return False


class SVG:
    def __init__(self, width: int, height: int) -> None:
        self.w = width
        self.h = height
        self.parts: list[str] = []
        self.node_boxes: list[tuple[str, float, float, float, float]] = []

    def add(self, raw: str) -> None:
        self.parts.append(raw)

    def _register_box(self, name: str, x: float, y: float, w: float, h: float) -> None:
        self.node_boxes.append((name, x, y, w, h))

    def text(
        self,
        x: float,
        y: float,
        content: str,
        size: float = 13,
        bold: bool = False,
        anchor: str = "start",
        color: str = INK,
    ) -> None:
        weight = " font-weight='700'" if bold else ""
        self.add(
            f"<text x='{x:.1f}' y='{y:.1f}' font-size='{size}' {FONT} "
            f"fill='{color}' text-anchor='{anchor}'{weight}>{html.escape(content)}</text>"
        )

    def block_text(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        content: str,
        size: float = 12.5,
        align: str = "center",
        pad_x: float = 12.0,
        pad_y: float = 8.0,
        color: str = INK,
        label_for_assert: str = "",
    ) -> None:
        inner_w = w - 2 * pad_x
        inner_h = h - 2 * pad_y
        assert inner_w > 0 and inner_h > 0, f"Box too small: {label_for_assert or content}"

        lines, lh = _parse_block(content, inner_w, size)
        total_h = len(lines) * lh
        assert total_h <= inner_h + 1.0, (
            f"Vertical text overflow in '{label_for_assert or content}': "
            f"needed {total_h:.1f}px > available {inner_h:.1f}px ({len(lines)} lines)"
        )
        for line_txt, is_bold, lsize in lines:
            est_w = len(line_txt) * _char_width(lsize, is_bold)
            assert est_w <= inner_w + 4.0, (
                f"Horizontal text overflow in '{label_for_assert or content}': "
                f"line '{line_txt}' est {est_w:.1f}px > available {inner_w:.1f}px"
            )

        top = y + h / 2.0 - total_h / 2.0 + size * 0.96
        for idx, (line_txt, is_bold, lsize) in enumerate(lines):
            ly = top + idx * lh
            if align == "center":
                self.text(x + w / 2.0, ly, line_txt, lsize, is_bold, "middle", color)
            else:
                self.text(x + pad_x, ly, line_txt, lsize, is_bold, "start", color)

    def rounded(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        content: str,
        fill: str = PROC,
        stroke: str = GREY,
        dash: bool = False,
        align: str = "center",
        size: float = 12.5,
        pad_x: float = 12.0,
        pad_y: float = 8.0,
        track_collision: bool = True,
    ) -> None:
        dash_attr = " stroke-dasharray='6 4'" if dash else ""
        self.add(
            f"<rect x='{x:.1f}' y='{y:.1f}' width='{w:.1f}' height='{h:.1f}' "
            f"rx='12' fill='{fill}' stroke='{stroke}' stroke-width='1.5'{dash_attr}/>"
        )
        self.block_text(x, y, w, h, content, size=size, align=align, pad_x=pad_x, pad_y=pad_y)
        if track_collision:
            self._register_box(content.split("\n")[0], x, y, w, h)

    def queue(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        content: str,
        size: float = 12.0,
    ) -> None:
        self.add(
            f"<rect x='{x:.1f}' y='{y:.1f}' width='{w:.1f}' height='{h:.1f}' "
            f"rx='6' fill='{STREAM}' stroke='{STREAM_STROKE}' stroke-width='1.5'/>"
        )
        self.add(
            f"<line x1='{x + 10:.1f}' y1='{y:.1f}' x2='{x + 10:.1f}' y2='{y + h:.1f}' "
            f"stroke='{STREAM_STROKE}' stroke-width='1.2'/>"
        )
        self.add(
            f"<line x1='{x + w - 10:.1f}' y1='{y:.1f}' x2='{x + w - 10:.1f}' y2='{y + h:.1f}' "
            f"stroke='{STREAM_STROKE}' stroke-width='1.2'/>"
        )
        self.block_text(x + 10, y, w - 20, h, content, size=size, align="center", pad_x=8.0, pad_y=6.0)
        self._register_box(content.split("\n")[0], x, y, w, h)

    def db(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        content: str,
        fill: str,
        stroke: str = GREY,
        dash: bool = False,
        size: float = 12.0,
    ) -> None:
        ry = 11.0
        dash_attr = " stroke-dasharray='6 4'" if dash else ""
        self.add(
            f"<path d='M{x:.1f},{y + ry:.1f} L{x:.1f},{y + h - ry:.1f} "
            f"A{w / 2:.1f},{ry:.1f} 0 0 0 {x + w:.1f},{y + h - ry:.1f} "
            f"L{x + w:.1f},{y + ry:.1f}' fill='{fill}' stroke='{stroke}' stroke-width='1.6'{dash_attr}/>"
        )
        self.add(
            f"<ellipse cx='{x + w / 2:.1f}' cy='{y + ry:.1f}' rx='{w / 2:.1f}' ry='{ry:.1f}' "
            f"fill='{fill}' stroke='{stroke}' stroke-width='1.6'{dash_attr}/>"
        )
        self.block_text(
            x,
            y + 2 * ry,
            w,
            h - 3 * ry,
            content,
            size=size,
            align="center",
            pad_x=14.0,
            pad_y=4.0,
        )
        self._register_box(content.split("\n")[0], x, y, w, h)

    def cloud(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        content: str,
        size: float = 12.5,
    ) -> None:
        self.add(
            f"<rect x='{x:.1f}' y='{y:.1f}' width='{w:.1f}' height='{h:.1f}' "
            f"rx='{h / 2:.1f}' fill='#ffffff' stroke='{INK}' stroke-width='1.5' stroke-dasharray='6 4'/>"
        )
        self.block_text(x, y, w, h, content, size=size, align="center", pad_x=16.0, pad_y=8.0)
        self._register_box(content.split("\n")[0], x, y, w, h)

    def frame(self, x: float, y: float, w: float, h: float, title: str, size: float = 18) -> None:
        self.add(
            f"<rect x='{x:.1f}' y='{y:.1f}' width='{w:.1f}' height='{h:.1f}' "
            f"rx='14' fill='#ffffff' stroke='#d1d5db' stroke-width='1.5'/>"
        )
        self.text(x + 4, y - 10, title, size=size, bold=True)

    def arrow(
        self,
        pts: Iterable[tuple[float, float]],
        dash: bool = False,
        both: bool = False,
        label: str | None = None,
        lpos: tuple[float, float] | None = None,
        color: str = INK,
        stroke_width: float = 1.6,
        check_collision: bool = True,
    ) -> None:
        pt_list = list(pts)
        if check_collision:
            for idx in range(len(pt_list) - 1):
                p1, p2 = pt_list[idx], pt_list[idx + 1]
                for bname, bx, by, bw, bh in self.node_boxes:
                    assert not _segment_intersects_rect(p1, p2, (bx, by, bw, bh)), (
                        f"Arrow segment {p1}->{p2} passes through node '{bname}' ({bx},{by},{bw},{bh})"
                    )

        d = "M" + " L".join(f"{px:.1f},{py:.1f}" for px, py in pt_list)
        dash_attr = " stroke-dasharray='6 5'" if dash else ""
        start_attr = " marker-start='url(#hs)'" if both else ""
        self.add(
            f"<path d='{d}' fill='none' stroke='{color}' stroke-width='{stroke_width}'{dash_attr} "
            f"marker-end='url(#h)'{start_attr}/>"
        )
        if label:
            assert lpos is not None, f"Label '{label}' requires lpos"
            lx, ly = lpos
            label_lines = label.split("\n")
            max_len = max(len(ln) for ln in label_lines)
            tw = max_len * 6.4 + 12
            lh = 14.0
            th = len(label_lines) * lh + 4
            top_y = ly - th + 4
            self.add(
                f"<rect x='{lx - tw / 2:.1f}' y='{top_y:.1f}' width='{tw:.1f}' height='{th:.1f}' "
                f"rx='4' fill='#ffffff' fill-opacity='0.96'/>"
            )
            for lidx, ln in enumerate(label_lines):
                self.text(lx, top_y + 13.0 + lidx * lh, ln, size=11.0, bold=False, anchor="middle", color=SLATE)

    def save(self, path: str) -> None:
        head = (
            f"<svg xmlns='http://www.w3.org/2000/svg' width='{self.w}' height='{self.h}' "
            f"viewBox='0 0 {self.w} {self.h}'>"
            f"<defs>"
            f"<marker id='h' viewBox='0 0 10 10' refX='9' refY='5' markerWidth='7.5' "
            f"markerHeight='7.5' orient='auto'><path d='M0,0 L10,5 L0,10 z' fill='{INK}'/></marker>"
            f"<marker id='hs' viewBox='0 0 10 10' refX='1' refY='5' markerWidth='7.5' "
            f"markerHeight='7.5' orient='auto'><path d='M10,0 L0,5 L10,10 z' fill='{INK}'/></marker>"
            f"</defs>"
            f"<rect width='100%' height='100%' fill='#ffffff'/>"
        )
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(head + "".join(self.parts) + "</svg>")


def build_architecture_svg(out_path: str) -> None:
    """Build mimari.svg: 12 components, 2-band Redis Streams (8 streams), 27 canonical edges."""
    s = SVG(2140, 1210)
    s.frame(16, 42, 2108, 1152, "1 · Bileşenler ve veri akışı (Hafta 2–7 kanonik sözleşme)")

    # Principle subtitle
    subtitle_lines = _wrap_paragraph(
        "Ana prensip: canlıda fiyatları ingest, replay'de simulator yayınlar. "
        "Akışlardan sonraki her şey iki modda da aynı koddur; tek doğruluk kaynağı PostgreSQL'dir.",
        880,
        size=13.5,
        bold=False,
    )
    for idx, line in enumerate(subtitle_lines):
        s.text(44, 78 + idx * 20, line, size=13.5, color=INK)

    # Legend (top-right, 2x2 grid)
    lx1, lx2 = 1280, 1660
    ly1, ly2 = 62, 100
    s.add(f"<rect x='{lx1}' y='{ly1}' width='52' height='24' rx='7' fill='{TRUTH}' stroke='{TRUTH_STROKE}' stroke-width='1.5'/>")
    s.text(lx1 + 62, ly1 + 17, "tek doğruluk kaynağı", size=12.5)

    s.add(f"<rect x='{lx2}' y='{ly1}' width='52' height='24' rx='6' fill='{STREAM}' stroke='{STREAM_STROKE}' stroke-width='1.5'/>")
    s.text(lx2 + 62, ly1 + 17, "Redis akışı", size=12.5)

    s.add(f"<rect x='{lx1}' y='{ly2}' width='52' height='24' rx='10' fill='#ffffff' stroke='{INK}' stroke-width='1.5' stroke-dasharray='6 4'/>")
    s.text(lx1 + 62, ly2 + 17, "dış kaynak / dosya", size=12.5)

    s.arrow([(lx2, ly2 + 12), (lx2 + 52, ly2 + 12)], dash=True, check_collision=False)
    s.text(lx2 + 62, ly2 + 17, "sadece replay modunda", size=12.5)

    # Column 1: External Sources & Producers (x=48..298, w=250)
    s.cloud(48, 168, 250, 86, "**Binance · OKX**\ncanlı fiyat, emir defteri", size=12.0)
    s.rounded(48, 294, 250, 94, "**ingest**\nmedyan fiyat, sapan eleme", size=12.0)
    s.rounded(48, 434, 250, 114, "**simulator**\nnormal gün + kriz senaryoları;\nreplay'de fiyat yayınlar", size=12.0)
    s.db(48, 610, 250, 132, "data.binance.vision arşivi\n(parquet) + senaryo YAML\n+ config/locations.yaml", "#ffffff", INK, dash=True, size=11.5)

    # Column 2: Redis Streams 2-Band Container (x=378..718, y=156..1068)
    s.add(f"<rect x='378' y='156' width='340' height='912' rx='14' fill='#f8fafc' stroke='{BORDER}' stroke-width='1.6'/>")
    s.text(392, 180, "Redis Streams (8 akış · 2 bant)", size=14.0, bold=True)

    # Band 1: Input Streams (3)
    s.add(f"<rect x='392' y='194' width='312' height='292' rx='10' fill='{BAND_BG}' stroke='#bae6fd' stroke-width='1.3'/>")
    s.text(404, 214, "Giriş akışları (3)", size=12.0, bold=True, color=STREAM_STROKE)
    s.queue(406, 226, 284, 74, "**prices**\nfiyat tikleri · derinlik özeti", size=11.5)
    s.queue(406, 312, 284, 78, "**transfers**\nyatırma · çekme · iç transfer", size=11.5)
    s.queue(406, 402, 284, 72, "**trades**\nyalnızca house'a karşı", size=11.5)

    # Band 2: Derived Streams (5)
    s.add(f"<rect x='392' y='502' width='312' height='550' rx='10' fill='{BAND_BG}' stroke='#bae6fd' stroke-width='1.3'/>")
    s.text(404, 522, "Türetilmiş akışlar (5)", size=12.0, bold=True, color=STREAM_STROKE)
    s.queue(406, 536, 284, 86, "**ledger_committed**\nwatermark + deltas", size=11.5)
    s.queue(406, 638, 284, 86, "**dlq**\nvalidation · conflict · poison · late", size=11.5)
    s.queue(406, 740, 284, 86, "**metrics**\nepoch / anlık metrikler", size=11.5)
    s.queue(406, 842, 284, 86, "**breaches**\ndurum geçişi + öneri", size=11.5)
    s.queue(406, 944, 284, 86, "**approvals**\nonay / ret kararı", size=11.5)

    # Column 3: Core Processors (x=855..1145, w=290) -> left corridor 718..855 (137px wide!)
    s.rounded(855, 224, 290, 126, "**ledger-writer**\nön doğrulama · bulk / bisect\nidempotent · watermark yazar", size=12.0)
    s.rounded(855, 514, 290, 134, "**risk-engine**\nTL değerleme · RAM bakiye\nLCR · VaR/ES · stres", size=12.0)
    s.rounded(855, 730, 290, 126, "**limit-engine**\nyeşil / sarı / kırmızı\nihlal + aksiyon önerisi", size=12.0)

    # Column 4: PostgreSQL (Truth) + agent-runner (x=1325..1645, w=320) -> corridor 1145..1325 (180px wide!)
    s.db(
        1325,
        244,
        320,
        250,
        "**PostgreSQL**\ndefter · internal_transfers\nwatermark · snapshot'lar\nihlaller · aksiyon/onay · notlar",
        TRUTH,
        TRUTH_STROKE,
        size=12.0,
    )
    s.rounded(
        1325,
        792,
        320,
        134,
        "**agent-runner (AI agent)**\nkırmızıda Neden→Etki→Öneri notu\naraçları yalnızca salt-okunur",
        size=12.0,
    )

    # Column 5: api + dashboard (x=1775..2095, w=320) -> corridor 1645..1775 (130px wide)
    s.rounded(
        1775,
        336,
        320,
        142,
        "**api (FastAPI)**\nokuma uçları + onay/not kaydı\nSSE canlı yayın (< 2 sn)",
        size=12.0,
    )
    s.rounded(
        1775,
        792,
        320,
        134,
        "**dashboard (Next.js)**\nrisk terminali · beklenen varışlar\ninsan onayı",
        size=12.0,
    )

    # ---------------- 27 Canonical Edges ----------------
    # 1. Binance·OKX -> ingest
    s.arrow([(173, 254), (173, 294)])
    # 2. arşiv+YAML -> simulator (dashed)
    s.arrow([(173, 610), (173, 548)], dash=True)
    # 3. ingest -> prices
    s.arrow([(298, 340), (344, 340), (344, 254), (406, 254)])
    # 4. simulator -> prices (dashed)
    s.arrow([(298, 456), (324, 456), (324, 276), (406, 276)], dash=True)
    # 5. simulator -> transfers
    s.arrow([(298, 486), (358, 486), (358, 351), (406, 351)])
    # 6. simulator -> trades
    s.arrow([(298, 514), (358, 514), (358, 438), (406, 438)])

    # 7. transfers -> ledger-writer
    s.arrow([(690, 351), (776, 351), (776, 266), (855, 266)])
    # 8. trades -> ledger-writer
    s.arrow([(690, 438), (794, 438), (794, 298), (855, 298)])
    # 9. ledger-writer -> PostgreSQL
    s.arrow([(1145, 292), (1325, 292)], label="defter · transferler\n· watermark", lpos=(1232, 282))
    # 10. ledger-writer -> ledger_committed (left corridor x=830, avoids risk-engine completely!)
    s.arrow([(855, 326), (830, 326), (830, 566), (690, 566)])
    # 11. ledger-writer -> dlq (left corridor x=814, avoids risk-engine completely!)
    s.arrow([(855, 340), (814, 340), (814, 676), (690, 676)])

    # 12. prices -> risk-engine
    s.arrow([(690, 264), (754, 264), (754, 540), (855, 540)])
    # 13. ledger_committed -> risk-engine (deltas)
    s.arrow([(690, 598), (855, 598)], label="deltas", lpos=(772, 586))
    # 14. PostgreSQL -> risk-engine (kurtarma / mutabakat)
    s.arrow([(1325, 424), (1235, 424), (1235, 548), (1145, 548)], label="kurtarma /\nmutabakat", lpos=(1235, 520))
    # 15. risk-engine -> metrics (left corridor x=826, avoids limit-engine completely!)
    s.arrow([(855, 632), (826, 632), (826, 764), (690, 764)])
    # 16. risk-engine -> PostgreSQL (snapshot'lar)
    s.arrow([(1145, 600), (1280, 600), (1280, 468), (1325, 468)], label="snapshot'lar", lpos=(1212, 622))

    # 17. metrics -> limit-engine
    s.arrow([(690, 796), (855, 796)])
    # 18. limit-engine -> breaches
    s.arrow([(855, 838), (776, 838), (776, 872), (690, 872)])
    # 19. limit-engine -> PostgreSQL (ihlal · aksiyon)
    s.arrow([(1145, 762), (1375, 762), (1375, 494)], label="ihlal · aksiyon", lpos=(1255, 746))

    # 20. breaches -> agent-runner
    s.arrow([(690, 902), (1325, 902)])
    # 21. agent-runner -> api (salt-okunur araçlar · not kaydı)
    s.arrow([(1645, 842), (1712, 842), (1712, 444), (1775, 444)], label="salt-okunur\naraçlar\n· not kaydı", lpos=(1712, 668))
    # 22. api <-> PostgreSQL (okur · onay/not yazar)
    s.arrow([(1645, 392), (1775, 392)], both=True, label="okur ·\nonay/not yazar", lpos=(1710, 378))

    # 23. api -> approvals
    s.arrow([(1840, 478), (1840, 520), (1764, 520), (1764, 1148), (548, 1148), (548, 1030)])
    # 24. approvals -> limit-engine
    s.arrow([(690, 988), (818, 988), (818, 822), (855, 822)])

    # 25. Redis türetilmiş akışlar ({ledger_committed, metrics, breaches, dlq}) -> api (XREAD -> SSE)
    for tap_y in (578, 694, 782, 884):
        s.add(f"<line x1='690' y1='{tap_y}' x2='732' y2='{tap_y}' stroke='{STREAM_STROKE}' stroke-width='1.5'/>")
        s.add(f"<circle cx='732' cy='{tap_y}' r='3' fill='{STREAM_STROKE}'/>")
    s.add(f"<line x1='732' y1='578' x2='732' y2='1106' stroke='{STREAM_STROKE}' stroke-width='1.5'/>")
    s.arrow(
        [(732, 1106), (1660, 1106), (1660, 462), (1775, 462)],
        label="XREAD → SSE ({ledger_committed, metrics, breaches, dlq})",
        lpos=(1208, 1098),
        color=INK,
    )

    # 26. api <-> dashboard
    s.arrow([(1935, 478), (1935, 792)], both=True)

    # 27. ledger_committed -> simulator (dashed, geri basınç)
    s.arrow([(406, 580), (336, 580), (336, 534), (298, 534)], dash=True, label="geri basınç", lpos=(336, 610))

    s.save(out_path)


def build_flows_svg(out_path: str) -> None:
    """Build akislar.svg: Flow A (6 boxes), Flow B (6 boxes), Flow C (7 boxes), 2 summary boxes."""
    t = SVG(2060, 960)
    t.frame(16, 42, 2028, 900, "2 · Örnek akışlar: bir olay sistemde nasıl ilerler")

    # Shared horizontal span x=48..2012 (width = 1964)
    # 6-box layout: w=282, gap=54 -> 6*282 + 5*54 = 1692 + 270 = 1962
    xs6 = [48 + i * (282 + 54) for i in range(6)]
    w6, h6 = 282, 138

    # ---------------- Flow A ----------------
    t.text(48, 86, "Akış A — BTC fiyatı %5 düştü (canlı mod)", size=15.5, bold=True)
    flow_a = [
        "**1 · ingest**\n3 kaynaktan BTC/USDT 95.000, USDT/TRY 35,00 medyan → prices (ingest TL hesaplamaz)",
        "**2 · risk-engine**\ncanlıda heartbeat, replay'de epoch_end watermark'ı kapanınca RAM fiyatını günceller; deftere dokunmaz",
        "**3 · TL değerleme**\n95.000 × 35 = 3.325.000 TL; house'taki 10 BTC: 35,0 → 33,25 mn; özsermaye 77,75 → 76,0 mn",
        "**4 · anlık metrikler**\nnet pozisyon, en büyük pay, HHI → metrics. Müşterinin 300 BTC'si özsermayeyi etkilemez",
        "**5 · limit-engine**\neşikleri kontrol eder; renk değişmediyse breaches üretmez",
        "**6 · dashboard**\napi SSE (metrics) ile yeni rakamlar; uçtan uca < 2 sn",
    ]
    ya = 102
    for idx, box_txt in enumerate(flow_a):
        t.rounded(xs6[idx], ya, w6, h6, box_txt, align="left", size=12.0)
        if idx > 0:
            t.arrow([(xs6[idx - 1] + w6, ya + h6 / 2), (xs6[idx], ya + h6 / 2)])

    # ---------------- Flow B ----------------
    t.text(48, 290, "Akış B — Müşteri 0,5 BTC çekti (canlı veya replay, aynı yol)", size=15.5, bold=True)
    flow_b = [
        "**1 · simulator**\nwithdrawal olayı w-1842 → transfers",
        "**2 · ledger-writer**\nön doğrulama + ON CONFLICT DO NOTHING; payload_hash farklıysa dlq",
        "**3 · yevmiye**\nhot_wallet −0,5 BTC · customer_pool +0,5 BTC; COMMIT'te trigger Σ = 0 + watermark yazar",
        "**4 · risk-engine**\nledger_committed{watermark, deltas} alır; RAM bakiyeyi artımlı günceller",
        "**5 · LCR düşer**\npay ΔW, payda α·ΔW azalır (LCR < 1/α). Örnek (H=378 mn, α=%10): 1,850 → 1,843",
        "**6 · limit-engine → dashboard**\neşik aşılmadıysa breaches üretilmez; api SSE ile rakamlar güncellenir",
    ]
    yb = 306
    for idx, box_txt in enumerate(flow_b):
        t.rounded(xs6[idx], yb, w6, h6, box_txt, align="left", size=12.0)
        if idx > 0:
            t.arrow([(xs6[idx - 1] + w6, yb + h6 / 2), (xs6[idx], yb + h6 / 2)])

    # ---------------- Flow C (7 boxes: w=244, gap=42 -> 7*244 + 6*42 = 1708 + 252 = 1960) ----------------
    xs7 = [48 + i * (244 + 42) for i in range(7)]
    w7, h7 = 244, 158
    t.text(48, 502, "Akış C — Krizde Gecikmiş Çekim / FTX Senaryosu (FR-1.4, FR-6, FR-7)", size=15.5, bold=True)
    flow_c = [
        "**1 · simulator**\ntransfer_initiated t-ftx-01: offshore_ftx → hot_wallet 3M USDT, expected_by = +30 dk",
        "**2 · ledger-writer**\noffshore_ftx −3M · in_transit:offshore_ftx +3M (INITIATED); 105 mn LCR'den düşer, \"beklenen varışlar\"a girer; FTX 192,50 mn (2,48×) değişmez",
        "**3 · dondurma şoku**\ntransfer_settled gelmez; watermark > expected_by → OVERDUE (yevmiye yok); kalan FTX bakiyesi de düşer ve temerrüt stresi devreye girer",
        "**4 · limit-engine**\nLCR < 1,0 (kırmızı eşik) & stres kaybı/özsermaye aşılır → KIRMIZI ihlal + RED_PENDING_APPROVAL",
        "**5 · agent-runner**\nsalt-okunur araçlarla (exposure/breach/fiyat/haber) sayı doğrulamalı Neden → Etki → Öneri notu",
        "**6 · dashboard**\nyeni transferleri durdur önerisi RED_PENDING_APPROVAL; risk sorumlusu onay/ret + gerekçe girer",
        "**7 · api → limit-engine**\naction_requests PG'ye yazılır → approvals akışı → MITIGATED (replay'de senaryodan scriptlenir)",
    ]
    yc = 518
    for idx, box_txt in enumerate(flow_c):
        fill = CRISIS_BG if idx in (2, 3) else PROC
        stroke = CRISIS_STROKE if idx in (2, 3) else GREY
        t.rounded(xs7[idx], yc, w7, h7, box_txt, fill=fill, stroke=stroke, align="left", size=11.5, pad_x=11.0)
        if idx > 0:
            t.arrow([(xs7[idx - 1] + w7, yc + h7 / 2), (xs7[idx], yc + h7 / 2)])

    # ---------------- Bottom Summary Boxes ----------------
    y_bot = 748
    h_bot = 118
    t.rounded(
        48,
        y_bot,
        880,
        h_bot,
        "**Tekrar Teslim / Hata Yalıtımı**\n"
        "aynı payload_hash → created=False (ack) · farklı hash → dlq(conflict)\n"
        "beklenmedik COMMIT hatası → bisect → dlq(poison)",
        fill="#f8fafc",
        stroke=BORDER,
        align="left",
        size=12.5,
        pad_x=16.0,
    )
    t.rounded(
        980,
        y_bot,
        1032,
        h_bot,
        "**Ortak Olay Zarfı & Watermark**\n"
        "event_id · event_type · event_time (UTC) · source · schema_version · seq · correlation_id · run_id · emitted_at · payload\n"
        "idempotency_key = source:event_id | Replay bariyeri: in-band epoch_end (1 dk)",
        fill="#f8fafc",
        stroke=BORDER,
        align="left",
        size=12.5,
        pad_x=16.0,
    )

    # Connect Flow B box 2 down through gap between Flow C box 3 & 4 (x=885), well clear of Flow C title
    t.arrow([(525, yb + h6), (525, yb + h6 + 22), (885, yb + h6 + 22), (885, y_bot)])

    t.save(out_path)


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python3 docs/diagrams/generate.py <output_dir>")
    out_dir = sys.argv[1]
    os.makedirs(out_dir, exist_ok=True)
    build_architecture_svg(os.path.join(out_dir, "mimari.svg"))
    build_flows_svg(os.path.join(out_dir, "akislar.svg"))
    print("ok")


if __name__ == "__main__":
    main()
