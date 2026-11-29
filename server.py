import calendar
import hmac
import json
import os
import re
from datetime import date, datetime

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from openai import APIConnectionError, OpenAI
from pydantic import BaseModel

app = FastAPI(title="FRIDGEWISE Local AI API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,  # we use a Bearer header, not cookies
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def allow_private_network(request: Request, call_next):
    # Lets an https page (GitHub Pages) call this server on localhost (Chrome's private-network preflight).
    resp = await call_next(request)
    if request.headers.get("access-control-request-private-network") == "true":
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
    return resp


SECRET_KEY = os.getenv("FW_SECRET", "mysecret123")
LM_URL = os.getenv("LM_STUDIO_URL", "http://localhost:1234/v1")
MODEL = os.getenv("FW_MODEL", "local-model")
client = OpenAI(base_url=LM_URL, api_key="lm-studio-local-key")


def verify_token(authorization: str = Header(None)):
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization Header")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="Invalid Authorization Header format")
    if not hmac.compare_digest(token, SECRET_KEY):
        raise HTTPException(status_code=403, detail="Invalid Secret Token")
    return token


class ScanRequest(BaseModel):
    image: str = ""  # data URL or bare base64 (photo / screenshot of a list, receipt or package)
    text: str = ""  # a typed list (.txt / .csv) - no vision model needed
    filename: str = "receipt.jpg"
    mode: str = "auto"  # "auto" | "receipt" | "expiry" | "list"


SYSTEM_PROMPT = """You read photos and text for a household food-inventory app. Text may be Uzbek (Latin or Cyrillic), Russian or English.
First decide what it is:
- "list": a printed/handwritten/typed grocery or shopping list
- "receipt": a shop receipt
- "package": a food, drink or medicine package or label
- "other": anything else
Reply with ONE JSON object only. No prose, no markdown fences:
{"type":"list|receipt|package|other",
 "items":[{"name":"string","quantity":null,"unit":null,"unit_guess":null,"qty_text":null,"uncertain":false,"line":"the whole line as written","price":null,"expiry_date":null,"expiry_raw":null}],
 "dates":[{"date":"YYYY-MM-DD","kind":"expiry|manufactured|unknown","raw":"text as printed"}]}
Rules:
- items: only real products (food, drinks, household goods, medicine). Skip headings, totals, tax/VAT, cash/card lines, store details, carrier bags. Keep names as written (do not translate) and fix obvious misreads. The name is the product only, without the amount. price is the line price as a plain number without currency, or null.
- quantity and unit: copy exactly what is written for that item. NEVER invent, guess, default or convert them.
  - quantity is the number written for the item, or null if no amount is written. Do NOT default to 1.
  - unit is the unit written next to that number, exactly as written (kg, g, L, ml, кг, л, шт, dona, ta, pack, bottle...), or null if none is written. Never add a unit that is not written.
  - A weight or volume is never a count of pieces: "Potatoes — 3 kg" is quantity 3, unit "kg" (3 kilograms, NOT 3 potatoes). "3 potatoes" is quantity 3, unit null. "Eggs — 12" is quantity 12, unit null. "Milk — 1 L" is quantity 1, unit "L". "Rice — 500 g" is quantity 500, unit "g". "2x milk" / "milk x2" is quantity 2, unit null.
  - qty_text: the amount text copied exactly as written ("3 kg", "x2", "500g", "2-3 kg"), or null.
  - unit_guess: ONLY when a number is written but no unit, the most logical unit for that product and number
    ("Eggs 12" -> "pcs", "Potatoes 2" -> "kg", "Rice 500" -> "g", "Milk 2" -> "l", "Bread 2" -> "pcs"); otherwise null.
    Put it in unit_guess, never in unit - the app shows it to the user as a suggestion.
  - uncertain: true if the amount is hard to read, the line has more than one amount, the amount is a range, or you are not sure which number is the amount.
- dates: every date written anywhere. kind "expiry" for best before / use by / EXP / BB / Годен до / Срок годности / Yaroqlilik muddati; "manufactured" for MFG / Изготовлено / Ishlab chiqarilgan; otherwise "unknown". Write dates as YYYY-MM-DD (day comes first: 05.11.2026 is 2026-11-05; month and year only means the last day of that month).
- When an expiry date is written next to an item (same line), put it in that item's expiry_date and copy the text exactly as written into expiry_raw. Never use a manufactured date as expiry_date.
- NEVER invent or estimate a date or shelf life. If nothing is written, use null and leave dates empty.
- If there are no products and no dates, return {"type":"other","items":[],"dates":[]}."""

HINTS = {
    "list": "\nHint: this is a grocery list. List every product line; attach a date only if it is written on that line. Copy amounts and units exactly as written.",
    "receipt": "\nHint: this is most likely a receipt or shopping list. Focus on the product lines. quantity is the count or weight printed on the line (for example 1.235 with unit kg); null if none is printed.",
    "expiry": "\nHint: this is most likely a product package. Focus on printed dates; list an item only if its name is visible.",
}

# ---------------------------------------------------------------- dates (rule based)
# Day always comes first (05.11.2026 = 5 November). Month + year only = last day of that month.
MON = [("iyun", 6), ("iyul", 7), ("jan", 1), ("yan", 1), ("янв", 1), ("feb", 2), ("fev", 2), ("фев", 2),
       ("mar", 3), ("мар", 3), ("apr", 4), ("апр", 4), ("may", 5), ("май", 5), ("мая", 5), ("jun", 6),
       ("июн", 6), ("jul", 7), ("июл", 7), ("aug", 8), ("avg", 8), ("авг", 8), ("sep", 9), ("sen", 9),
       ("сен", 9), ("oct", 10), ("okt", 10), ("окт", 10), ("nov", 11), ("noy", 11), ("ноя", 11),
       ("dec", 12), ("dek", 12), ("дек", 12)]
EXP_RE = re.compile(r"(?<!\w)exp|use ?by|best ?before|(?<!\w)bbe?(?!\w)|годен|срок|(?<!\w)до(?!\w)|yaroq|muddat|(?<!\w)gacha", re.I)
MFG_RE = re.compile(r"mfg|mfd|prod|pkd|packed|manuf|изгот|произв|ishlab", re.I)


def mon_num(word):
    w = word.lower()
    return next((n for p, n in MON if w.startswith(p)), None)


def ymd(y, m, d):
    y = int(y)
    y += 2000 if y < 100 else 0
    try:
        out = date(y, int(m), int(d))
    except ValueError:
        return None
    return out.isoformat() if 2000 <= y <= 2100 else None


def eom(y, m):
    y, m = int(y), int(m)
    y += 2000 if y < 100 else 0
    if not (1 <= m <= 12 and 2000 <= y <= 2100):
        return None
    return date(y, m, calendar.monthrange(y, m)[1]).isoformat()


DATE_PATTERNS = [
    (re.compile(r"(?<!\d)(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)"), lambda m: ymd(m[1], m[2], m[3])),
    (re.compile(r"(?<!\d)(\d{1,2})[./\-](\d{1,2})[./\-](\d{4}|\d{2})(?!\d)"), lambda m: ymd(m[3], m[2], m[1])),
    (re.compile(r"(?<!\d)(\d{1,2})[ .\-/]*([^\W\d_]{3,9})\.?[ .\-/,]*(\d{4}|\d{2})(?!\d)"),
     lambda m: ymd(m[3], mon_num(m[2]), m[1]) if mon_num(m[2]) else None),
    (re.compile(r"(?<![\d.])(\d{1,2})[./](\d{4})(?!\d)"), lambda m: eom(m[2], m[1])),
]


def find_dates(text: str):
    """Every printed date in `text`: [{"date": ISO, "kind": expiry|manufactured|unknown, "raw": str}]."""
    text = text or ""
    used, found = [], []
    for pattern, fn in DATE_PATTERNS:
        for m in pattern.finditer(text):
            a, b = m.span()
            if any(a < y and b > x for x, y in used):
                continue
            iso = fn(m)
            if not iso:
                continue
            used.append((a, b))
            before = text[max(0, a - 30):a]
            e = max((k.start() for k in EXP_RE.finditer(before)), default=-1)
            p = max((k.start() for k in MFG_RE.finditer(before)), default=-1)
            kind = "expiry" if e > p else "manufactured" if p > e else "unknown"
            found.append({"date": iso, "kind": kind, "raw": m.group(0).strip(), "pos": a})
    found.sort(key=lambda d: d["pos"])
    return found


def norm_date(value):
    if not value:
        return None
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%y", "%d/%m/%y"):
        try:
            d = datetime.strptime(s, fmt).date()
        except ValueError:
            continue
        return d.isoformat() if 2000 <= d.year <= 2100 else None
    return None


def fix_date(iso, raw):
    """Trust the text as written over the model's conversion (models swap day and month)."""
    found = find_dates(raw or "")
    return found[0]["date"] if found else iso


# ---------------------------------------------------------------- quantities and units (rule based)
# The same rules live in index.html (parseQty). Quantity and unit are copied as written:
# "Potatoes — 3 kg" is 3 kg, "3 potatoes" is 3 (no unit), "Milk" has no quantity at all.
# Nothing is defaulted, converted or guessed; doubtful lines get a "flag" for the review screen.
MEASURE_UNITS = [
    r"kg", r"kgs", r"kilos?", r"kilogram(?:me)?s?", r"kilogramm", r"кг", r"кило", r"килограмм(?:а|ов)?",
    r"g", r"gr", r"grs", r"grams?", r"grammes?", r"gramm", r"г", r"гр", r"грамм(?:а|ов)?", r"mg", r"мг",
    r"lbs?", r"pounds?", r"oz", r"ounces?",
    r"l", r"lt", r"ltr", r"liters?", r"litres?", r"litr", r"л", r"литр(?:а|ов)?",
    r"ml", r"мл", r"миллилитр(?:а|ов)?", r"cl", r"dl",
]
COUNT_UNITS = [
    r"pcs", r"pc", r"pieces?", r"шт", r"штук[аи]?", r"dona", r"ta",
    r"packs?", r"packets?", r"pkts?", r"pk", r"упак(?:овк[аи])?", r"пач(?:ка|ки|ек)", r"paket",
    r"bottles?", r"бутыл(?:ка|ки|ок)", r"shisha", r"cans?", r"tins?", r"банк[аи]", r"банок", r"bank[ae]?",
    r"box(?:es)?", r"коробк[аи]", r"quti", r"bags?", r"пакет(?:а|ов)?", r"qop", r"sacks?",
    r"dozen", r"doz", r"десят(?:ок|ка)", r"bunch(?:es)?", r"пуч(?:ок|ка)", r"bog['ʻ’]?",
    r"loaf", r"loaves", r"буханк[аи]", r"jars?", r"trays?", r"cartons?", r"rolls?", r"tubes?",
    r"sachets?", r"heads?", r"cloves?", r"cups?", r"tbsp", r"tsp", r"slices?",
]
_alt = lambda words: "(?:" + "|".join(sorted(words, key=len, reverse=True)) + ")"
UNIT_RE = _alt(MEASURE_UNITS + COUNT_UNITS)
MEASURE_RE = _alt(MEASURE_UNITS)
NL = r"(?![^\W\d_])"  # not followed by a letter
FRAC = {"½": .5, "¼": .25, "¾": .75, "⅓": 1 / 3, "⅔": 2 / 3, "⅛": .125}
FR = "".join(FRAC)
NUM = rf"(?:\d+\s*/\s*\d+|\d+(?:[.,]\d+)?(?:\s?[{FR}])?|[{FR}])"
QTY = rf"(?:{NUM}\s*[-–—]\s*{NUM}|{NUM})"
WORDNUMS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "один": 1, "одна": 1, "одно": 1, "два": 2, "две": 2, "три": 3, "четыре": 4,
    "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10, "bir": 1, "ikki": 2, "uch": 3,
    "tort": 4, "to'rt": 4, "toʻrt": 4, "to‘rt": 4, "besh": 5, "olti": 6, "yetti": 7, "sakkiz": 8,
    "toqqiz": 9, "to'qqiz": 9, "toʻqqiz": 9, "to‘qqiz": 9, "on": 10,
}
WORDNUM = _alt([re.escape(w) for w in WORDNUMS if w != "on"])  # "on" is too common a word to treat as 10

RE_MULT_END = re.compile(r"^(?P<name>.*?\S)(?:\s+[xх]|\s*[×*])\s*(?P<n>\d+)\s*$", re.I)
RE_MULT_END2 = re.compile(r"^(?P<name>.*?\S)\s+(?P<n>\d+)\s*(?:[xх×*])\s*$", re.I)
RE_MULT_START = re.compile(r"^(?P<n>\d+)\s*(?:[×*]|[xх](?=\s))\s*(?P<rest>\S.*)$", re.I)
RE_LEAD_UNIT = re.compile(rf"^(?P<q>{QTY}|{WORDNUM}{NL})\s*(?P<u>{UNIT_RE})\.?{NL}\s*(?:of\s+)?(?P<rest>\S.*)$", re.I)
RE_LEAD = re.compile(rf"^(?P<q>{QTY}|{WORDNUM}{NL})\s+(?:of\s+)?(?P<rest>[^\W\d_].*)$", re.I)
RE_TRAIL = re.compile(rf"^(?P<name>.*?[^\s\-–—:,=])[\s\-–—:,=]+(?P<q>{QTY})\s*(?:(?P<u>{UNIT_RE})\.?)?\s*$", re.I)
RE_UNIT_ONLY = re.compile(rf"^(?P<name>.*?\S)\s+(?P<u>{MEASURE_RE})\.?\s*$", re.I)
RE_LOOSE_NUM = re.compile(r"(?<![^\W_])(?<![.,/])\d+(?:[.,]\d+)?(?![\d.,]*\s*%)(?![^\W_])")
RE_RANGE = re.compile(rf"^{NUM}\s*[-–—]\s*{NUM}$")


def to_num(s):
    s = str(s).strip().lower()
    if s in WORDNUMS:
        return float(WORDNUMS[s])
    if RE_RANGE.match(s):
        return None
    m = re.fullmatch(r"(\d+)\s*/\s*(\d+)", s)
    if m:
        return int(m[1]) / int(m[2]) if int(m[2]) else None
    frac = sum(FRAC[c] for c in s if c in FRAC)
    s = "".join(c for c in s if c not in FRAC).strip().replace(",", ".")
    try:
        return (float(s) if s else 0.0) + frac
    except ValueError:
        return None


def clean_num(v):
    if v is None:
        return None
    v = round(v, 3)
    return int(v) if float(v).is_integer() else v


def clean_name(s):
    s = re.sub(r"\(\s*\)", " ", s)
    return re.sub(r"\s+", " ", s).strip(" -–—:,.;=")


def parse_qty(line: str) -> dict:
    """Split one list line into name / quantity / unit exactly as written.
    Returns {"name", "quantity" (number or None), "unit" ("" if none written), "qty_text", "flag"}."""
    s = re.sub(r"\s+", " ", line or "").strip()
    out = {"name": clean_name(s), "quantity": None, "unit": "", "qty_text": "", "flag": ""}
    m = RE_MULT_END.match(s) or RE_MULT_END2.match(s)
    if m:  # "milk x2", "Milk 1L x2": the multiplier is the count; any size stays in the name
        out.update(name=clean_name(m["name"]), quantity=clean_num(float(m["n"])), qty_text=s[m.start("n") - 1:].strip())
    elif (m := RE_MULT_START.match(s)):  # "2x milk"
        out.update(name=clean_name(m["rest"]), quantity=clean_num(float(m["n"])), qty_text=m.group(0)[:m.start("rest")].strip())
    else:
        m = RE_LEAD_UNIT.match(s) or RE_LEAD.match(s)
        where = "lead"
        if not m:
            m, where = RE_TRAIL.match(s), "trail"
        elif not m.groupdict().get("u"):
            out["lead"] = True
        if m:
            q, u = m["q"], (m["u"] if "u" in m.groupdict() else None) or ""
            name = m["rest"] if where == "lead" else m["name"]
            qty = to_num(q)
            out.update(name=clean_name(name), unit=u, qty_text=(q + (" " + u if u else "")).strip())
            if RE_RANGE.match(q.strip()):
                out["flag"] = "range"
            elif qty is not None and qty <= 0:
                out["flag"] = "zero"
            else:
                out["quantity"] = clean_num(qty)
                if not u and qty is not None and not float(qty).is_integer():
                    out["flag"] = "decimal_no_unit"
                elif RE_LOOSE_NUM.search(out["name"]):
                    out["flag"] = "two_numbers"
        elif (m := RE_UNIT_ONLY.match(s)):  # "Potatoes kg": a unit but no amount
            out.update(name=clean_name(m["name"]), unit=m["u"], qty_text=m["u"], flag="unit_no_amount")
    return out


# "Logical" unit for a number written without one (marked as a suggestion; written units always win)
UG = {k: re.compile(v, re.I) for k, v in {"pcs": "egg|tuxum|яйц|bread|хлеб|baton|батон|loaf|baguette|lemon|limon|лимон|avocado|авокадо|melon|qovun|дын|watermelon|tarvuz|арбуз|pineapple|ананас|lettuce|cake|торт|pizza|пицц|bulochka|булоч|croissant|круассан|lepyoshka|лепёшк|лепешк|samsa|самс|soap|sovun|мыл|toothpaste|зубн|napkin|салфет|sponge|губк|(?<![^\\W\\d_])non(?![^\\W\\d_])|(?<![^\\W\\d_])tort(?![^\\W\\d_])|(?<![^\\W\\d_])bun(?![^\\W\\d_])|(?<![^\\W\\d_])buns(?![^\\W\\d_])", "liquid": "milk|молок|water|вод[аыу]|juice|сок[аи]?(?![^\\W\\d_])|kefir|кефир|ayran|айран|qatiq|катык|sunflower oil|olive oil|подсолнеч|vinegar|sirka|уксус|cola|кола|lemonade|лимонад|soda|beer|пиво|wine|вино|cream|qaymoq|сливк|syrup|сироп|shampoo|шампун|detergent|моющ|(?<![^\\W\\d_])sut(?![^\\W\\d_])|(?<![^\\W\\d_])suv(?![^\\W\\d_])|(?<![^\\W\\d_])sok(?![^\\W\\d_])|(?<![^\\W\\d_])oil(?![^\\W\\d_])|(?<![^\\W\\d_])yog['ʻ‘’]?(?![^\\W\\d_])|(?<![^\\W\\d_])масло растительное(?![^\\W\\d_])", "weight": "potat|kartosh|картоф|картош|rice|guruch|flour|мук[аи]|sugar|shakar|сахар|meat|go['ʻ‘’]?sht|мяс|beef|говяд|lamb|баран|chicken|tovuq|куриц|курин|fish|baliq|рыб|onion|piyoz|carrot|sabzi|морков|tomato|pomidor|помидор|cucumber|bodring|огур|apple|olma|яблок|pear|груш|grape|uzum|виноград|banana|банан|orange|apelsin|апельсин|mandarin|мандарин|cheese|pishloq|сыр|butter|sariyog|сливочн|pasta|makaron|макарон|spaghetti|buckwheat|grechka|гречк|oats|сули|овсян|salt|соль|coffee|qahva|кофе|beans|loviya|фасол|lentil|yasmiq|чечевиц|pepper|qalampir|перец|garlic|sarimsoq|чеснок|cabbage|karam|капуст|beet|lavlagi|свекл|mushroom|qo['ʻ‘’]?ziqorin|гриб|nuts|yong['ʻ‘’]?oq|орех|raisin|mayiz|изюм|cottage cheese|tvorog|творог|sausage|kolbasa|колбас|mince|qiyma|фарш|strawberr|qulupnay|клубник|cherr|olcha|вишн|черешн|peach|shaftoli|персик|apricot|o['ʻ‘’]?rik|абрикос|greens|ko['ʻ‘’]?kat|зелен|dill|ukrop|укроп|parsley|petrushka|петрушк|meva|fruit|фрукт|vegetable|sabzavot|овощ|(?<![^\\W\\d_])рис(?![^\\W\\d_])|(?<![^\\W\\d_])лук(?![^\\W\\d_])|(?<![^\\W\\d_])un(?![^\\W\\d_])|(?<![^\\W\\d_])tuz(?![^\\W\\d_])|(?<![^\\W\\d_])choy(?![^\\W\\d_])|(?<![^\\W\\d_])чай(?![^\\W\\d_])|(?<![^\\W\\d_])tea(?![^\\W\\d_])|(?<![^\\W\\d_])nok(?![^\\W\\d_])"}.items()}


def guess_unit(name, qty, lead=False):
    if qty is None:
        return ""
    if lead:  # "3 potatoes", "12 eggs": the number counts things
        return "pcs"
    if UG["pcs"].search(name):
        return "pcs"
    if UG["liquid"].search(name):
        return "ml" if qty >= 50 else "l"
    if UG["weight"].search(name):
        return "g" if qty >= 50 else "kg"
    return "pcs" if float(qty).is_integer() and qty <= 50 else ""


def apply_guess(items):
    for it in items:
        if it.get("quantity") is not None and not it.get("unit"):
            g = it.get("unit_guess") or guess_unit(it["name"], it["quantity"], it.get("lead"))
            if g:
                it["unit"], it["unit_guessed"] = g, True
                it["flag"] = it.get("flag") or "unit_guessed"
    return items


def same_unit(a, b):
    return (a or "").strip(". ").lower() == (b or "").strip(". ").lower()


LABEL_RE = re.compile(r"(?<!\w)(exp(?:iry)?|best ?before|use ?by|bbe?|годен до|срок годности|yaroqlilik muddati|muddati|gacha|mfg|mfd|pkd|изготовлено|ishlab chiqarilgan)(?!\w)\s*[:.]?", re.I)
BULLET_RE = re.compile(r"^(\[[ xX✓✔]?\]|[-*•·–—]|\d+[.)])\s+")


def parse_line(line: str):
    """One typed list line -> item dict (or None for blank lines and headings)."""
    raw = (line or "").strip()
    s = BULLET_RE.sub("", raw)
    if "\t" in s or ";" in s or re.search(r",\s*\d", s):
        s = csv_line(s)
    if len(s) < 2 or s.endswith(":"):
        return None
    exp = None
    for d in find_dates(s):
        if d["kind"] != "manufactured":
            exp = exp or d["date"]
        s = s.replace(d["raw"], " ")
    s = LABEL_RE.sub(" ", s)
    s = re.sub(r"[()\[\]]", " ", s)
    p = parse_qty(s)
    if len(p["name"]) < 2 or not re.search(r"[^\W\d_]{2}", p["name"]):
        return None
    return {**p, "price": None, "expiry_date": exp, "raw": raw}


def csv_line(line: str) -> str:
    """'Potatoes;3;kg' or 'Potatoes<TAB>3 kg' -> 'Potatoes 3 kg' (columns joined, nothing invented)."""
    cols = [c.strip().strip('"') for c in re.split(r"\t|;|,(?!\d)", line)]
    cols = [c for c in cols if c]
    return " ".join(cols) if len(cols) > 1 else line


LIST_TITLE_RE = re.compile(r"^[\W_]*(?:my\s+|our\s+)?(?:shopping|grocery|groceries|food)(?:\s+list)?|^[\W_]*(?:список(?:\s+(?:покупок|продуктов))?|покупки|продукты)|^[\W_]*(?:xarid(?:lar)?|bozorlik|bozor)(?:\s+ro['ʻ‘’]?yxati)?", re.I)


def is_header(line: str) -> bool:
    t = line.strip()
    if LIST_TITLE_RE.match(t) and LIST_TITLE_RE.match(t).end() >= len(t.rstrip(":.!- ")):
        return True
    return bool(re.fullmatch(r"[\W_]*(item|name|product|qty|quantity|amount|unit|nomi|miqdor|товар|кол-во|количество|ед\.?)([\W_]+(item|name|product|qty|quantity|amount|unit|nomi|miqdor|товар|кол-во|количество|ед\.?))*[\W_]*", line.strip().lower()))


def rules_parse_list(text: str):
    items = []
    for line in (text or "").splitlines():
        if is_header(csv_line(line)):
            continue
        it = parse_line(line)
        if it:
            items.append(it)
    return apply_guess(items)  # one entry per written line: the review screen shows each line as written


def merge_items(items):
    """Merge repeated lines only when name AND unit match and both amounts are known."""
    out, seen = [], {}
    for it in items:
        key = (it["name"].lower(), (it.get("unit") or "").strip(". ").lower())
        prev = seen.get(key)
        if prev is not None and (prev["quantity"] is None) == (it["quantity"] is None):
            if prev["quantity"] is not None:
                prev["quantity"] = clean_num(prev["quantity"] + it["quantity"])
            prev["expiry_date"] = prev["expiry_date"] or it.get("expiry_date")
            prev["price"] = prev["price"] if prev["price"] is not None else it.get("price")
            prev["flag"] = prev.get("flag") or it.get("flag") or ""
        else:
            seen.setdefault(key, it)
            out.append(it)
    return out


# ---------------------------------------------------------------- check the model against the text
def _tokens(s):
    return [t for t in re.split(r"[^\w]+", (s or "").lower()) if len(t) >= 2 and not t.isdigit()]


def best_line(name, lines):
    nt = set(_tokens(name))
    if not nt:
        return None
    best, score = None, 0.0
    for ln in lines:
        lt = set(_tokens(ln))
        if not lt:
            continue
        hit = sum(1 for t in nt if any(x.startswith(t) or t.startswith(x) for x in lt if len(x) >= 3 or x == t))
        sc = hit / len(nt)
        if sc > score:
            best, score = ln, sc
    return best if score >= 0.5 else None


def unit_in(unit, text):
    return bool(unit) and re.search(rf"(?:\d|\s|^){re.escape(unit.strip('.'))}\.?{NL}", text or "", re.I | re.M) is not None


def reconcile(item, lines=None):
    """Make sure the model did not invent or convert an amount. The written text always wins.
    lines: the typed list (text input). For photos, item["raw"] is the model's copy of the line."""
    if lines:
        line = best_line(item["name"], lines)
        if not line and item.get("raw") and any(item["raw"].strip() == ln.strip() for ln in lines):
            line = item["raw"]
    else:
        line = item.get("raw")
    if line:
        rule = parse_line(line) or {"quantity": None, "unit": "", "qty_text": "", "flag": ""}
        changed = (rule["quantity"] != item["quantity"]) or not same_unit(rule["unit"], item["unit"])
        if rule["quantity"] is not None or rule["unit"] or rule["flag"]:
            if changed and (item["quantity"] is not None or item["unit"]):
                item["flag"] = item.get("flag") or rule["flag"] or "ai_changed"
            item.update(quantity=rule["quantity"], unit=rule["unit"], qty_text=rule["qty_text"], lead=rule.get("lead", False))
            item["flag"] = rule["flag"] or item.get("flag") or ""
        else:  # the line itself shows no amount: anything the model returned was invented
            if item["quantity"] == 1 and not item["unit"]:  # the classic "defaults to 1": drop it quietly
                item.update(quantity=None, qty_text="")
            elif item["quantity"] is not None or item["unit"]:  # any number left in the line is part of the name
                item.update(quantity=None, unit="", qty_text="")
                item["flag"] = item.get("flag") or "ai_unverified"
        item["raw"] = line.strip()
        return item
    # No source line (photo): check against what the model copied from the image
    qt = item.get("qty_text") or ""
    if qt:
        rule = parse_qty("x " + qt) if re.fullmatch(r"\s*[xх×*]\s*\d+\s*", qt) else parse_qty("item " + qt)
        if rule["quantity"] is not None or rule["unit"]:
            if rule["quantity"] != item["quantity"] or not same_unit(rule["unit"], item["unit"]):
                item["flag"] = item.get("flag") or "ai_changed"
            item.update(quantity=rule["quantity"], unit=rule["unit"])
            item["flag"] = item.get("flag") or rule["flag"]
    if item["unit"] and qt and not unit_in(item["unit"], qt):
        item["unit"], item["flag"] = "", item.get("flag") or "ai_unverified"
    if item["unit"] and not qt:  # a unit with nothing copied to back it up
        item["flag"] = item.get("flag") or "ai_unverified"
    return item


# ---------------------------------------------------------------- model output
def parse_json(text: str):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    candidates = [text]
    for pattern in (r"\{.*\}", r"\[.*\]"):
        candidates += re.findall(pattern, text, flags=re.S)
    for cand in candidates:
        try:
            data = json.loads(cand)
        except ValueError:
            continue
        if isinstance(data, (dict, list)):
            return data
    return {}


def num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(str(value).replace(",", ".").replace(" ", ""))
    except ValueError:
        return None


def normalize(data, text: str = "", mode: str = "auto") -> dict:
    if isinstance(data, list):
        data = {"items": data}
    kind = str(data.get("type") or "other").lower()
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    receipt = mode == "receipt" or kind == "receipt"  # receipt lines carry prices: don't read amounts from them
    items = []
    for it in data.get("items") or []:
        if isinstance(it, str):
            it = {"name": it}
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or it.get("item_name") or "").strip()
        if not name:
            continue
        qty = num(it.get("quantity"))
        unit = it.get("unit")
        unit = "" if unit is None or str(unit).strip().lower() in ("", "null", "none") else str(unit).strip()
        item = {
            "name": name,
            "quantity": clean_num(qty) if qty is not None and qty > 0 else None,
            "unit": unit,
            "qty_text": str(it.get("qty_text") or "").strip(),
            "flag": "ai_uncertain" if it.get("uncertain") is True else "",
            "raw": "" if receipt else str(it.get("line") or "").strip(),
            "price": num(it.get("price")),
            "expiry_date": fix_date(norm_date(it.get("expiry_date")), it.get("expiry_raw")),
            "unit_guess": str(it.get("unit_guess") or "").strip(),
        }
        items.append(reconcile(item, None if receipt else lines))
    apply_guess(items)
    dates = []
    for d in data.get("dates") or []:
        if isinstance(d, str):
            d = {"date": d}
        if not isinstance(d, dict):
            continue
        iso = fix_date(norm_date(d.get("date")), d.get("raw"))
        if not iso or any(x["date"] == iso for x in dates):
            continue
        dkind = str(d.get("kind") or "unknown").lower()
        dates.append({
            "date": iso,
            "kind": dkind if dkind in ("expiry", "manufactured") else "unknown",
            "raw": str(d.get("raw") or iso),
        })
    return {"type": kind if kind in ("list", "receipt", "package") else "other",
            "items": merge_items(items) if receipt else items, "dates": dates}


def run_scan(req: ScanRequest) -> dict:
    text = (req.text or "").strip()[:20_000]
    img = (req.image or "").strip()
    if not text and not img:
        raise HTTPException(status_code=400, detail="Send an image or some text")
    if img and not img.startswith("data:"):
        img = f"data:image/jpeg;base64,{img}"
    if len(img) > 20_000_000:
        raise HTTPException(status_code=413, detail="Image too large")

    user_content = (
        [{"type": "text", "text": "Read this photo and answer with the JSON object."},
         {"type": "image_url", "image_url": {"url": img}}]
        if img else f"Read this grocery list and answer with the JSON object:\n\n{text}"
    )
    try:
        response = client.chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT + HINTS.get(req.mode, "")},
                {"role": "user", "content": user_content},
            ],
            max_tokens=3000,
            temperature=0.1,
        )
        raw = response.choices[0].message.content or ""
        out = normalize(parse_json(raw), text, req.mode)
        out.update(source="ai", result=raw)
    except APIConnectionError:
        if not text or img:  # a typed list still works without the model; a photo needs it
            raise
        out = {"type": "list", "items": [], "dates": [], "source": "rules", "result": ""}

    if text and not out["items"]:  # model offline or returned nothing: parse the typed list directly
        out.update(type="list", items=rules_parse_list(text), source="rules")
        out["dates"] = [{k: d[k] for k in ("date", "kind", "raw")} for d in find_dates(text)]
    elif text:  # lines the model skipped are added from the rules, flagged for review
        used = {(it.get("raw") or "").strip() for it in out["items"]}
        for it in rules_parse_list(text):
            if it["raw"].strip() not in used:
                it["flag"] = it["flag"] or "ai_missed"
                out["items"].append(it)
    out.update(status="success", mode=req.mode)
    if not out["items"] and not out["dates"]:
        out["message"] = "No grocery items found"
    return out


async def handle(req: ScanRequest) -> dict:
    try:
        return await run_in_threadpool(run_scan, req)
    except HTTPException:
        raise
    except APIConnectionError:
        raise HTTPException(
            status_code=502,
            detail=f"Cannot reach LM Studio at {LM_URL}. Start its local server and load a vision model.",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/health")
def health():
    return {"ok": True}


# /ocr and /sms are kept as aliases of /api/scan
@app.post("/api/scan")
@app.post("/ocr")
@app.post("/sms")
async def scan(req: ScanRequest, _: str = Depends(verify_token)):
    return await handle(req)


# Grocery list (photo, screenshot or typed text) -> shopping-list items with any written expiry dates
@app.post("/api/groceries")
async def groceries(req: ScanRequest, _: str = Depends(verify_token)):
    req.mode = "list"
    return await handle(req)


if __name__ == "__main__":
    import uvicorn

    if SECRET_KEY == "mysecret123":
        print("WARNING: using the default FW_SECRET. Set FW_SECRET (and aiToken in config.js) before exposing this server.")
    host = os.getenv("HOST", "127.0.0.1")
    if host in ("0.0.0.0", "::"):
        import socket

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(("10.255.255.255", 1))
                ip = sock.getsockname()[0]
        except OSError:
            ip = "<your laptop IP>"
        print(f"\n  Enter this in the app (Profile > AI server):  {ip}:9000\n")
    uvicorn.run("server:app", host=host, port=9000, reload=False)
