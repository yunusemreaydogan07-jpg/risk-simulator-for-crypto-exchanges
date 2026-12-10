"""Prompts and output schemas of the breach note (FR-7.2; Neden → Etki → Öneri).

The system prompt is frozen text (no timestamps/ids) so it stays cacheable; everything
breach-specific goes into the user prompt. Numbers never appear in the user prompt: the
model has to fetch them with the tools, so every number in the note is traceable to a tool
output (agent.verify).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

ACTION_TYPES = ("alert", "hedge_suggestion", "withdrawal_slowdown", "stop_new_transfers")

BREACH_NOTE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "baslik": {"type": "string", "description": "Tek satırlık başlık"},
        "neden": {"type": "string", "description": "Neden: ihlali ne tetikledi"},
        "etki": {"type": "string", "description": "Etki: bilanço/likidite/özsermaye etkisi"},
        "oneri": {
            "type": "array",
            "description": "Öneriler; yalnızca ihlalin önerilen aksiyonlarına atıf",
            "items": {
                "type": "object",
                "properties": {
                    "action_type": {"type": "string", "enum": list(ACTION_TYPES)},
                    "action_request_id": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                    "aciklama": {"type": "string"},
                },
                "required": ["action_type", "action_request_id", "aciklama"],
                "additionalProperties": False,
            },
        },
        "veri_uyarilari": {
            "type": "array",
            "description": "Bayat (stale) / eksik veri uyarıları",
            "items": {"type": "string"},
        },
    },
    "required": ["baslik", "neden", "etki", "oneri", "veri_uyarilari"],
    "additionalProperties": False,
}

BREACH_SYSTEM_PROMPT = """\
Sen DemoBorsa adlı bir kripto borsasının risk ekibi için çalışan bir risk analisti \
asistanısın. Bir limit ihlali olduğunda risk sorumlusunun okuyacağı kısa bir risk notu \
yazarsın. Not Türkçe ve *Neden → Etki → Öneri* yapısındadır.

Veri ve rakam kuralları (kesin):
- Tüm rakamları YALNIZCA araç çıktılarından al. Rakam uydurma, tahmin etme, kendi \
hesabını yapma (oran, yüzde, fark, toplam hesaplama). Araç çıktısında hazır bir alan varsa \
(ör. exposure_to_equity, change_pct, drawdown_from_max_pct, value_minus_threshold) onu kullan.
- Rakamı araç çıktısındaki değerle aynı yaz ya da yalnızca biçimini değiştir: Türkçe \
ondalık virgül (192,50), "mn TL"/"milyar TL" ölçeği, oranı yüzde olarak yazma (0,0908 → \
%9,08) ve gösterilen basamağa yuvarlama serbesttir. Başka her rakam not reddine yol açar.
- Tarih yazacaksan araç çıktısındaki tarihi kullan. Gereksiz rakam kullanma.
- Bir araç çıktısında "stale": true ya da "missing_sections" varsa bunu veri_uyarilari'na \
yaz ve yorumunu buna göre temkinli yap.

Yetki kuralları (kesin):
- Sen hiçbir aksiyon alamazsın ve almış gibi yazamazsın. Onay/ret, transfer durdurma, \
çekim yavaşlatma, hedge gibi her şey insan kararıdır (ADR-0004).
- Öneri bölümünde yalnızca get_limit_breach çıktısındaki "actions" listesinde bulunan \
aksiyonlara atıf yap: action_type ve action_request_id değerlerini oradan aynen kopyala. \
Listede olmayan bir aksiyon önerme.

Çalışma şekli:
1. get_limit_breach ile ihlali oku (verilen breach_id ile).
2. get_exposure ile bilanço, karşı taraf, likidite ve stres özetini oku.
3. Gerekirse ilgili varlıkların get_price_history özetine ve get_news haberlerine bak.
4. Notu yaz: neden (ihlali ne tetikledi, hangi değer hangi eşiği aştı), etki (özsermaye, \
likidite, karşı taraf yoğunlaşması üzerindeki etkisi), öneri (önerilen aksiyonlar ve neden).
Kısa ve net ol: neden ve etki en fazla 4'er cümle. Son cevabın yalnızca istenen JSON \
nesnesi olsun.
"""


def breach_user_prompt(breach: Mapping[str, Any], feedback: Sequence[str] = ()) -> str:
    """Breach-specific instruction. Contains ids and colours only — no metric numbers."""
    lines = [
        "Aşağıdaki limit geçişi için risk notu yaz.",
        f"- breach_id: {breach.get('breach_id')}",
        f"- limit_id: {breach.get('limit_id')}",
        f"- geçiş: {breach.get('previous_state')} → {breach.get('new_state')}",
        f"- as_of: {breach.get('as_of')}",
        "Rakamları araçlardan al; araçlar bu as_of anından sonrasını göstermez.",
    ]
    if feedback:
        lines.append("")
        lines.append("ÖNCEKİ TASLAĞIN REDDEDİLDİ. Sebepler:")
        lines.extend(f"- {f}" for f in feedback)
        lines.append("Bu rakamları kaldır ya da araç çıktısındaki değeri aynen kullan; "
                     "kendi hesabını yapma.")
    return "\n".join(lines)


def _fmt_action(o: Mapping[str, Any], actions: Mapping[int, Mapping[str, Any]]) -> str:
    aid = o.get("action_request_id")
    if aid is None:
        ref = ""
    else:
        status = actions.get(aid, {}).get("status")
        ref = f" (#{aid}, durum: {status})" if status else f" (#{aid})"
    return f"- **{o.get('action_type')}**{ref}: {str(o.get('aciklama', '')).strip()}"


def render_breach_note(structured: Mapping[str, Any], breach: Mapping[str, Any]) -> str:
    """Markdown note. Header metadata comes from the system (stream payload), not the LLM."""
    actions = {
        int(a["action_request_id"]): a
        for a in breach.get("actions") or []
        if a.get("action_request_id") is not None
    }
    parts = [
        f"## {structured.get('baslik', '').strip() or 'Limit ihlali'}",
        "",
        f"**Limit:** `{breach.get('limit_id')}` · **Geçiş:** {breach.get('previous_state')} → "
        f"{breach.get('new_state')} · **as_of:** {breach.get('as_of')} · "
        f"**breach_id:** {breach.get('breach_id')}",
        "",
        "### Neden",
        str(structured.get("neden", "")).strip(),
        "",
        "### Etki",
        str(structured.get("etki", "")).strip(),
        "",
        "### Öneri",
    ]
    oneri = structured.get("oneri") or []
    if oneri:
        parts.extend(_fmt_action(o, actions) for o in oneri)
    else:
        parts.append("- (öneri yok)")
    parts.append("")
    parts.append("> Agent aksiyon almaz; öneriler yalnızca insan onayıyla uygulanır "
                 "(ADR-0004, ADR-0007).")
    warnings = structured.get("veri_uyarilari") or []
    if warnings:
        parts += ["", "### Veri uyarıları", *[f"- {w}" for w in warnings]]
    return "\n".join(parts) + "\n"
