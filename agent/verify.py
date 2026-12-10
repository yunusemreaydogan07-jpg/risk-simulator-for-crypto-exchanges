"""Number verification for agent notes (FR-7.2, PLAN §7 "rakamları sadece sistemden alsın").

Every number the model writes must be traceable to a tool output of the same run. The
check is tolerant only about *formatting*, never about values:

* decimal separators: Turkish ``192,50`` / ``1.234.567,89`` and English ``192.50`` /
  ``1,234,567.89``; an ambiguous single separator followed by exactly three digits
  (``2.043``) is tried both as thousands and as decimal;
* scale words: ``bin``/``k``/``K`` (1e3), ``mn``/``milyon``/``M`` (1e6),
  ``milyar``/``mlr``/``bn``/``B`` (1e9) — ``192,50 mn TL`` matches ``192500000``;
* percentages: ``%9,08`` / ``9,08%`` / ``yüzde 9,08`` match a ratio ``0.0908`` (×100) or a
  value that is already a percentage (``change_pct: "9.08"``);
* rounding to the shown precision: ``2,48`` matches ``2.4812`` (|v − n| ≤ ½·10^-d); sign is
  ignored (``kayıp 12 mn`` vs ``-12000000``).

Not checked: clock times (``12:00``), list markers and identifiers glued to letters (``H7``,
``ADR-0007``, ``t-ftx-01``). Calendar dates (``2022-11-08``, ``08.11.2022``) must appear in
the tool outputs. Small bare counting integers (0..``trivial_int_max``, default 10, no
unit/scale/percent) are allowed as words ("3 aksiyon"). Everything else unmatched => the
note is rejected.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

SCALES: dict[str, Decimal] = {
    "bin": Decimal(10) ** 3, "k": Decimal(10) ** 3, "K": Decimal(10) ** 3,
    "mn": Decimal(10) ** 6, "milyon": Decimal(10) ** 6, "M": Decimal(10) ** 6,
    "milyar": Decimal(10) ** 9, "mlr": Decimal(10) ** 9, "bn": Decimal(10) ** 9,
    "B": Decimal(10) ** 9,
}
_ATTACHED_OK = {"x", "X", "k", "K", "M", "B", "mn", "bn"}  # glued suffixes (``3M``, ``2,48x``)

_ISO_DT = re.compile(
    r"\b(\d{4})-(\d{2})-(\d{2})(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?)?"
)
_TR_DATE = re.compile(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b")
_TIME = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_SCALE_WORD = re.compile(r"\s?(milyar\w*|milyon\w*|mlr|mn|bin|bn|M|B|K)(?![A-Za-zÇĞİÖŞÜçğıöşü])")
_PCT_BEFORE = re.compile(r"(?:%|yüzde)\s?$", re.IGNORECASE)
_PCT_AFTER = re.compile(r"^\s?%")
_LETTER = re.compile(r"[A-Za-zÇĞİÖŞÜçğıöşü_]")


@dataclass(frozen=True)
class NumberToken:
    """One number as written in the note, with its possible numeric readings."""

    text: str
    readings: tuple[tuple[Decimal, int], ...]  # (value in shown units, decimals shown)
    scale: Decimal = Decimal(1)
    percent: bool = False

    @property
    def trivial_int(self) -> Decimal | None:
        if self.percent or self.scale != 1 or len(self.readings) != 1:
            return None
        v, d = self.readings[0]
        return v if d == 0 else None


def _readings(s: str) -> tuple[tuple[Decimal, int], ...]:
    """All plausible (value, shown_decimals) readings of a digit string with separators."""
    dots, commas = s.count("."), s.count(",")
    out: list[tuple[Decimal, int]] = []

    def add(int_part: str, frac: str = "") -> None:
        try:
            v = Decimal(int_part + ("." + frac if frac else ""))
        except InvalidOperation:
            return
        if (v, len(frac)) not in out:
            out.append((v, len(frac)))

    if dots and commas:
        dec_sep = "." if s.rfind(".") > s.rfind(",") else ","
        th_sep = "," if dec_sep == "." else "."
        head, _, frac = s.rpartition(dec_sep)
        add(head.replace(th_sep, ""), frac)
    elif dots or commas:
        sep = "." if dots else ","
        parts = s.split(sep)
        if len(parts) > 2:
            add("".join(parts))  # thousands grouping
        else:
            add(parts[0], parts[1])  # decimal
            if len(parts[1]) == 3:
                add(parts[0] + parts[1])  # ambiguous: also thousands
    else:
        add(s)
    return tuple(out)


def _strip_dates(text: str) -> tuple[str, list[str]]:
    dates: list[str] = []

    def iso(m: re.Match[str]) -> str:
        dates.append(f"{m.group(1)}-{m.group(2)}-{m.group(3)}")
        return " " * len(m.group(0))

    def tr(m: re.Match[str]) -> str:
        dates.append(f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}")
        return " " * len(m.group(0))

    text = _ISO_DT.sub(iso, text)
    text = _TR_DATE.sub(tr, text)
    text = _TIME.sub(lambda m: " " * len(m.group(0)), text)
    return text, dates


def extract_numbers(text: str) -> tuple[list[NumberToken], list[str]]:
    """Numbers (and calendar dates, as ``YYYY-MM-DD``) written in ``text``."""
    text, dates = _strip_dates(text)
    tokens: list[NumberToken] = []
    for m in _NUM.finditer(text):
        start, end = m.span()
        before = text[start - 1] if start > 0 else ""
        if before and (before.isdigit() or _LETTER.match(before)):
            continue  # identifier such as H7, v2
        if before in "-/." and start > 1 and _LETTER.match(text[start - 2]):
            continue  # ADR-0007, t-ftx-01
        rest = text[end:]
        scale = Decimal(1)
        glued = re.match(r"[A-Za-zÇĞİÖŞÜçğıöşü_]+", rest)
        if glued:
            word = glued.group(0)
            if word not in _ATTACHED_OK:
                continue  # identifier such as 24h, 0x
            scale = SCALES.get(word, Decimal(1))
        else:
            sw = _SCALE_WORD.match(rest)
            if sw:
                w = sw.group(1)
                key = "milyar" if w.startswith("milyar") else "milyon" if w.startswith(
                    "milyon") else w
                scale = SCALES[key]
        percent = bool(_PCT_BEFORE.search(text[max(0, start - 7):start])) or bool(
            _PCT_AFTER.match(rest)
        )
        readings = _readings(m.group(0))
        if readings:
            tokens.append(NumberToken(text=m.group(0), readings=readings, scale=scale,
                                      percent=percent))
    return tokens, dates


# --------------------------------------------------------------------------------------
# Sources
# --------------------------------------------------------------------------------------


def _walk(obj: Any, path: str = "$") -> Iterator[tuple[str, Any]]:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{path}[{i}]")
    else:
        yield path, obj


def source_numbers(outputs: Iterable[Any]) -> list[tuple[str, Decimal]]:
    """Every number in the tool outputs: JSON numbers, numeric strings, numbers in prose."""
    out: list[tuple[str, Decimal]] = []
    for i, o in enumerate(outputs):
        for path, v in _walk(o, f"$[{i}]"):
            if isinstance(v, bool) or v is None:
                continue
            if isinstance(v, (int, float, Decimal)):
                out.append((path, abs(Decimal(str(v)))))
                continue
            if not isinstance(v, str) or not any(c.isdigit() for c in v):
                continue
            try:
                d = Decimal(v.strip())
                if d.is_finite():
                    out.append((path, abs(d)))
                    continue
            except InvalidOperation:
                pass
            toks, _ = extract_numbers(v)
            for t in toks:
                for val, _d in t.readings:
                    full = val * t.scale
                    out.append((path, full))
                    if t.percent:
                        out.append((path, full / 100))
    return out


# --------------------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------------------


@dataclass
class VerificationResult:
    passed: bool
    checked_numbers: list[dict[str, Any]] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    dates: list[dict[str, Any]] = field(default_factory=list)
    source_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checked_count": len(self.checked_numbers),
            "checked_numbers": self.checked_numbers,
            "unmatched": self.unmatched,
            "dates": self.dates,
            "source_count": self.source_count,
        }


def _close(v: Decimal, n: Decimal, decimals: int) -> bool:
    return abs(v - n) <= Decimal(5) * Decimal(10) ** -(decimals + 1)


def match_token(tok: NumberToken, sources: list[tuple[str, Decimal]]) -> str | None:
    """Path of the first source value the token can be a rendering of, else None."""
    for n, d in tok.readings:
        n = abs(n)
        for path, v in sources:
            shown = v / tok.scale
            if _close(shown, n, d):
                return path
            if tok.percent and _close(shown * 100, n, d):
                return path
    return None


def text_leaves(obj: Any) -> Iterator[str]:
    """All strings (and integers, as text) inside a structured note."""
    for _path, v in _walk(obj):
        if isinstance(v, str):
            yield v
        elif isinstance(v, int) and not isinstance(v, bool):
            yield str(v)


def verify_numbers(
    texts: Iterable[str], tool_outputs: Iterable[Any], *, trivial_int_max: int = 10
) -> VerificationResult:
    """Check every number in ``texts`` against ``tool_outputs`` (see module docstring)."""
    outputs = list(tool_outputs)
    sources = source_numbers(outputs)
    corpus = json.dumps(outputs, ensure_ascii=False, default=str)
    res = VerificationResult(passed=True, source_count=len(sources))
    for text in texts:
        tokens, dates = extract_numbers(text)
        for day in dates:
            ok = day in corpus
            res.dates.append({"date": day, "matched": ok})
            if not ok:
                res.unmatched.append(day)
        for tok in tokens:
            path = match_token(tok, sources)
            trivial = tok.trivial_int
            allowed = path is not None or (
                trivial is not None and trivial <= trivial_int_max
            )
            res.checked_numbers.append({
                "text": tok.text,
                "scale": str(tok.scale) if tok.scale != 1 else None,
                "percent": tok.percent,
                "matched": allowed,
                "source": path if path is not None else ("trivial_count" if allowed else None),
            })
            if not allowed:
                label = ("%" if tok.percent else "") + tok.text + (
                    f" (x{tok.scale})" if tok.scale != 1 else "")
                res.unmatched.append(label)
    res.passed = not res.unmatched
    return res
