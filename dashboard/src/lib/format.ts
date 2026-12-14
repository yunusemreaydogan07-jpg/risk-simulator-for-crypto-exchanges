export type DecimalInput = string | number | null | undefined;

interface ParsedDecimal {
  negative: boolean;
  intDigits: string;
  fracDigits: string;
}

const GROUPING_FORMATTER = new Intl.NumberFormat("tr-TR", {
  useGrouping: true,
  maximumFractionDigits: 0,
});

function expandDecimalString(raw: DecimalInput): ParsedDecimal | null {
  if (raw === null || raw === undefined) return null;
  const text = String(raw).trim();
  if (!text) return null;

  const match = /^([+-])?(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:[eE]([+-]?\d+))?$/.exec(
    text,
  );
  if (!match) return null;

  const negative = match[1] === "-";
  const intPart = match[2] ?? "0";
  const fracPart = match[3] ?? match[4] ?? "";
  const exp = match[5] ? parseInt(match[5], 10) : 0;
  if (!Number.isFinite(exp) || Math.abs(exp) > 100) return null;

  const combined = intPart + fracPart;
  const decimalPos = intPart.length + exp;

  let finalInt: string;
  let finalFrac: string;

  if (decimalPos <= 0) {
    finalInt = "0";
    finalFrac = "0".repeat(-decimalPos) + combined;
  } else if (decimalPos >= combined.length) {
    finalInt = combined + "0".repeat(decimalPos - combined.length);
    finalFrac = "";
  } else {
    finalInt = combined.slice(0, decimalPos);
    finalFrac = combined.slice(decimalPos);
  }

  finalInt = finalInt.replace(/^0+/, "") || "0";
  const isZero = finalInt === "0" && /^0*$/.test(finalFrac);

  return {
    negative: isZero ? false : negative,
    intDigits: finalInt,
    fracDigits: finalFrac,
  };
}

function shiftDecimal(parsed: ParsedDecimal, shiftRight: number): ParsedDecimal {
  const combined = parsed.intDigits + parsed.fracDigits;
  const pos = parsed.intDigits.length + shiftRight;

  let intDigits: string;
  let fracDigits: string;
  if (pos <= 0) {
    intDigits = "0";
    fracDigits = "0".repeat(-pos) + combined;
  } else if (pos >= combined.length) {
    intDigits = combined + "0".repeat(pos - combined.length);
    fracDigits = "";
  } else {
    intDigits = combined.slice(0, pos);
    fracDigits = combined.slice(pos);
  }

  intDigits = intDigits.replace(/^0+/, "") || "0";
  const isZero = intDigits === "0" && /^0*$/.test(fracDigits);

  return {
    negative: isZero ? false : parsed.negative,
    intDigits,
    fracDigits,
  };
}

function roundParsed(
  parsed: ParsedDecimal,
  decimals: number,
): { negative: boolean; intDigits: string; fracDigits: string } {
  const places = Math.max(0, decimals);
  const padded = parsed.fracDigits.padEnd(places + 1, "0");
  const keepFrac = padded.slice(0, places);
  const nextDigit = padded.charCodeAt(places) - 48;

  if (nextDigit < 5) {
    const isZero = parsed.intDigits === "0" && /^0*$/.test(keepFrac);
    return {
      negative: isZero ? false : parsed.negative,
      intDigits: parsed.intDigits,
      fracDigits: keepFrac,
    };
  }

  // Carry-add 1 to (intDigits + keepFrac) purely on digit strings
  const digits = (parsed.intDigits + keepFrac).split("").map((ch) => Number(ch));
  let carry = 1;
  for (let i = digits.length - 1; i >= 0 && carry > 0; i -= 1) {
    const sum = digits[i] + carry;
    digits[i] = sum % 10;
    carry = Math.floor(sum / 10);
  }
  if (carry > 0) {
    digits.unshift(carry);
  }
  const all = digits.join("");
  const newInt = places === 0 ? all : all.slice(0, all.length - places) || "0";
  const newFrac = places === 0 ? "" : all.slice(all.length - places);
  const isZero = newInt === "0" && /^0*$/.test(newFrac);

  return {
    negative: isZero ? false : parsed.negative,
    intDigits: newInt,
    fracDigits: newFrac,
  };
}

function formatGroupedInt(intDigits: string): string {
  if (intDigits.length <= 15) {
    return GROUPING_FORMATTER.format(Number(intDigits));
  }
  const groups: string[] = [];
  for (let i = intDigits.length; i > 0; i -= 3) {
    groups.unshift(intDigits.slice(Math.max(0, i - 3), i));
  }
  return groups.join(".");
}

function renderParsed(
  parsed: ParsedDecimal,
  decimals: number,
  trimTrailingZeros = false,
): string {
  const rounded = roundParsed(parsed, decimals);
  const sign = rounded.negative ? "-" : "";
  const intFormatted = formatGroupedInt(rounded.intDigits);
  let frac = rounded.fracDigits;
  if (trimTrailingZeros && frac) {
    frac = frac.replace(/0+$/, "");
  }
  return frac.length > 0 ? `${sign}${intFormatted},${frac}` : `${sign}${intFormatted}`;
}

/** Parse a Decimal string into finite number ONLY for bounded visual bar widths [0..1]. */
export function toSafeNumber(raw: DecimalInput): number | null {
  const parsed = expandDecimalString(raw);
  if (!parsed) return null;
  const num = Number(`${parsed.negative ? "-" : ""}${parsed.intDigits}.${parsed.fracDigits || "0"}`);
  return Number.isFinite(num) ? num : null;
}

export function compareDecimalStrings(a: DecimalInput, b: DecimalInput): number {
  const pa = expandDecimalString(a);
  const pb = expandDecimalString(b);
  if (!pa && !pb) return 0;
  if (!pa) return -1;
  if (!pb) return 1;
  if (pa.negative !== pb.negative) return pa.negative ? -1 : 1;

  const cmpAbs = (): number => {
    if (pa.intDigits.length !== pb.intDigits.length) {
      return pa.intDigits.length - pb.intDigits.length;
    }
    if (pa.intDigits !== pb.intDigits) {
      return pa.intDigits < pb.intDigits ? -1 : 1;
    }
    const maxLen = Math.max(pa.fracDigits.length, pb.fracDigits.length);
    const fa = pa.fracDigits.padEnd(maxLen, "0");
    const fb = pb.fracDigits.padEnd(maxLen, "0");
    if (fa !== fb) return fa < fb ? -1 : 1;
    return 0;
  };

  const mag = cmpAbs();
  return pa.negative ? -mag : mag;
}

export function formatNumberTr(
  raw: DecimalInput,
  decimals = 2,
  trimTrailingZeros = false,
): string {
  const parsed = expandDecimalString(raw);
  if (!parsed) return "—";
  return renderParsed(parsed, decimals, trimTrailingZeros);
}

/** Format TRY amount: compact millions (`2.120,75 mn ₺`) or full (`192.500.000 ₺`). */
export function formatTry(
  raw: DecimalInput,
  options: { compact?: boolean; decimals?: number } = {},
): string {
  const parsed = expandDecimalString(raw);
  if (!parsed) return "—";

  const { compact = false, decimals } = options;
  if (compact && parsed.intDigits.length >= 7) {
    const inMillions = shiftDecimal(parsed, -6);
    return `${renderParsed(inMillions, decimals ?? 2)} mn ₺`;
  }

  const decPlaces =
    decimals !== undefined
      ? decimals
      : parsed.intDigits.length >= 6
        ? 0
        : 2;
  return `${renderParsed(parsed, decPlaces, decimals === undefined)} ₺`;
}

export function formatTryFull(raw: DecimalInput): string {
  const parsed = expandDecimalString(raw);
  if (!parsed) return "—";
  const hasNonZeroFrac = /[1-9]/.test(parsed.fracDigits);
  return `${renderParsed(parsed, hasNonZeroFrac ? 2 : 0)} ₺`;
}

export function formatMultiple(raw: DecimalInput, decimals = 2): string {
  const parsed = expandDecimalString(raw);
  if (!parsed) return "—";
  return `${renderParsed(parsed, decimals)}×`;
}

export function formatRatio(raw: DecimalInput, decimals = 2): string {
  const parsed = expandDecimalString(raw);
  if (!parsed) return "—";
  return renderParsed(parsed, decimals);
}

/** Convert ratio string (e.g. "0.0908") to percentage string ("%9,08"). */
export function formatPercent(raw: DecimalInput, decimals = 2): string {
  const parsed = expandDecimalString(raw);
  if (!parsed) return "—";
  const pct = shiftDecimal(parsed, 2);
  return `%${renderParsed(pct, decimals)}`;
}

/** Format value that is already a percentage (e.g. "9.08" -> "%9,08"). */
export function formatPercentDirect(raw: DecimalInput, decimals = 2): string {
  const parsed = expandDecimalString(raw);
  if (!parsed) return "—";
  return `%${renderParsed(parsed, decimals)}`;
}

export function formatQty(raw: DecimalInput, maxDecimals = 4): string {
  const parsed = expandDecimalString(raw);
  if (!parsed) return "—";
  return renderParsed(parsed, maxDecimals, true);
}

export function formatTimestampTr(iso: string | null | undefined): string {
  if (!iso) return "—";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  const formatted = new Intl.DateTimeFormat("tr-TR", {
    timeZone: "UTC",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(dt);
  return `${formatted} UTC`;
}

export function formatClockUtc(iso: string | null | undefined): string {
  if (!iso) return "—";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return new Intl.DateTimeFormat("tr-TR", {
    timeZone: "UTC",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(dt);
}

export function formatDurationSeconds(secondsRaw: DecimalInput): string {
  const n = toSafeNumber(secondsRaw);
  if (n === null) return "—";
  const abs = Math.abs(Math.round(n));
  const prefix = n < 0 ? "-" : "";
  if (abs < 60) return `${prefix}${abs} sn`;
  if (abs < 3600) {
    const mins = Math.floor(abs / 60);
    const secs = abs % 60;
    return secs > 0 ? `${prefix}${mins} dk ${secs} sn` : `${prefix}${mins} dk`;
  }
  if (abs < 86400) {
    const hrs = Math.floor(abs / 3600);
    const mins = Math.floor((abs % 3600) / 60);
    return mins > 0 ? `${prefix}${hrs} sa ${mins} dk` : `${prefix}${hrs} sa`;
  }
  const days = Math.floor(abs / 86400);
  const hrs = Math.floor((abs % 86400) / 3600);
  return hrs > 0 ? `${prefix}${days} gün ${hrs} sa` : `${prefix}${days} gün`;
}

const ACCOUNT_LABELS: Record<string, string> = {
  "assets:cold_wallet": "Soğuk Cüzdan",
  "assets:hot_wallet": "Sıcak Cüzdan",
  "assets:tr_bank_a": "Türk Bankası A",
  "assets:tr_bank_b": "Türk Bankası B",
  "assets:custody_1": "Saklama Kuruluşu",
  "assets:mm_1": "Market Maker 1",
  "assets:mm_2": "Market Maker 2",
  "assets:offshore_ftx": "Yurt Dışı Borsa (FTX)",
  "assets:in_transit:self": "Yolda (İç Transfer)",
  "assets:in_transit:offshore_ftx": "Yolda (FTX Riski)",
  "assets:in_transit:tr_bank_a": "Yolda (Banka A)",
  "assets:in_transit:tr_bank_b": "Yolda (Banka B)",
  "assets:in_transit:custody_1": "Yolda (Saklama)",
  "assets:in_transit:mm_1": "Yolda (MM 1)",
  "assets:in_transit:mm_2": "Yolda (MM 2)",
  "liabilities:customer_pool": "Müşteri Yükümlülük Havuzu",
  "equity:house_inventory": "Borsa Özsermayesi",
};

export function accountLabelTr(code: string | null | undefined): string {
  if (!code) return "—";
  if (ACCOUNT_LABELS[code]) return ACCOUNT_LABELS[code];
  if (code.startsWith("assets:in_transit:")) {
    return `Yolda (${code.replace("assets:in_transit:", "")})`;
  }
  return code.replace(/^assets:/, "");
}

const CATEGORY_LABELS: Record<string, string> = {
  bank: "Banka",
  qualified_custodian: "Saklama Kuruluşu",
  market_maker: "Piyasa Yapıcı",
  offshore_exchange: "Yurt Dışı Borsa",
  self_custody: "Öz Saklama",
  in_transit: "Yoldaki Transfer",
  unknown: "Diğer",
};

export function categoryLabelTr(category: string | null | undefined): string {
  if (!category) return "—";
  return CATEGORY_LABELS[category] ?? category;
}

const ACCESS_STATUS_LABELS: Record<string, string> = {
  reachable: "Erişilebilir",
  deferred: "Ertelenmiş (Mesai)",
  unreachable: "Erişilemez (>24s)",
  frozen: "Dondurulmuş / Şüpheli",
  in_transit: "Yolda (0 Sayılır)",
  unknown_tier: "Bilinmeyen Katman",
};

export function accessStatusLabelTr(status: string): string {
  return ACCESS_STATUS_LABELS[status] ?? status;
}

const ACCESS_TIER_LABELS: Record<string, string> = {
  instant: "Anlık",
  hours_6: "~6 Saat",
  tr_business_hours: "TR Banka Mesai",
  t_plus_1: "T+1 İş Günü",
  variable: "Değişken (MM)",
  instant_or_frozen: "Anlık / Donma Riski",
  in_transit: "Yolda (FR-1.4)",
};

export function accessTierLabelTr(tier: string): string {
  return ACCESS_TIER_LABELS[tier] ?? tier;
}

const ACTION_TYPE_LABELS: Record<string, string> = {
  alert: "Otomatik Uyarı",
  hedge_suggestion: "Hedge Önerisi",
  withdrawal_slowdown: "Çekim Yavaşlatma",
  stop_new_transfers: "Yeni Transferi Durdur",
};

export function actionTypeLabelTr(actionType: string): string {
  return ACTION_TYPE_LABELS[actionType] ?? actionType;
}

const LIMIT_STATUS_LABELS: Record<string, string> = {
  GREEN: "YEŞİL",
  YELLOW: "SARI",
  RED: "KIRMIZI",
  RED_PENDING_APPROVAL: "KIRMIZI · ONAY BEKLİYOR",
  MITIGATED: "AZALTILDI (ONAYLANDI)",
  REJECTED: "REDDEDİLDİ",
};

export function limitStatusLabelTr(status: string): string {
  return LIMIT_STATUS_LABELS[status] ?? status;
}

const ACTION_STATUS_LABELS: Record<string, string> = {
  NOTIFIED: "BİLDİRİLDİ",
  PENDING_APPROVAL: "ONAY BEKLİYOR",
  MITIGATED: "ONAYLANDI / AZALTILDI",
  REJECTED: "REDDEDİLDİ",
  EXPIRED: "SÜRESİ DOLDU",
};

export function actionStatusLabelTr(status: string): string {
  return ACTION_STATUS_LABELS[status] ?? status;
}

const NOTE_KIND_LABELS: Record<string, string> = {
  breach_note: "İhlal Risk Notu",
  board_report: "Yönetim Kurulu Raporu",
  scenario_suggestion: "Senaryo Önerisi",
};

export function noteKindLabelTr(kind: string): string {
  return NOTE_KIND_LABELS[kind] ?? kind;
}
