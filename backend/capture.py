"""Quick-Capture: Freitext zu Termin/Aufgabe.

"Zahnarzt morgen 15 Uhr" -> {type: event, title: Zahnarzt, date: <morgen>, start: 15:00}

Zweistufig und privacy-first:
1. **Regelbasiert** (`parse_capture`): deutsches Datum/Zeit/Dauer-Parsing, rein lokal,
   deterministisch, keine externen Calls. Deckt den Alltag ab.
2. **LLM-Fallback** (`llm_parse`, optional): nur wenn die Regeln kein Datum/keine
   Zeit finden UND ein LLM-Gateway konfiguriert ist. Läuft über den lokalen
   node2-Gemma (Homelab): nichts verlässt das Netz. Fällt still auf das
   Regelergebnis zurück, wenn nicht konfiguriert/erreichbar.
"""

import json
import logging
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from urllib import error, request
from zoneinfo import ZoneInfo

from backend.config import settings

logger = logging.getLogger(__name__)

BERLIN = ZoneInfo("Europe/Berlin")

_WEEKDAYS = {
    "montag": 0, "dienstag": 1, "mittwoch": 2, "donnerstag": 3,
    "freitag": 4, "samstag": 5, "sonnabend": 5, "sonntag": 6,
}
# Haeufige Tippfehler, nur fuer die Datumssuche (Wiederholungen nennen den Tag
# selten falsch und sollen kein Muster erraten).
_WOCHENTAG_TIPPFEHLER = {"dinstag": 1, "mitwoch": 2, "donerstag": 3, "freitg": 4}
_ZAHLWORTE = {
    "ein": 1, "eins": 1, "eine": 1, "einem": 1, "einer": 1, "einen": 1,
    "zwei": 2, "drei": 3, "vier": 4, "fünf": 5, "fuenf": 5, "sechs": 6,
    "sieben": 7, "acht": 8, "neun": 9, "zehn": 10, "elf": 11, "zwölf": 12, "zwoelf": 12,
}
_ZAHL = r"(?:\d{1,2}|" + "|".join(sorted(_ZAHLWORTE, key=len, reverse=True)) + r")"


def _zahl(wort: str) -> int:
    return int(wort) if wort.isdigit() else _ZAHLWORTE[wort.lower()]


# Tagesabschnitt: macht einen Eintrag zum Termin, auch ohne genaue Uhrzeit
# („Treff am Montag abends"), und hebt bei abends/nachmittags eine Stunde unter 12
# auf den Nachmittag („um 7 abends" = 19:00).
_TAGESABSCHNITT = re.compile(
    r"\b(?:früh|frueh|morgens|vormittags|mittags|nachmittags|abends|nachts)\b", re.IGNORECASE)
_NACHMITTAG = ("nachmittags", "abends")
_MONTHS = {
    "januar": 1, "februar": 2, "märz": 3, "maerz": 3, "april": 4, "mai": 5,
    "juni": 6, "juli": 7, "august": 8, "september": 9, "oktober": 10,
    "november": 11, "dezember": 12,
}
# Schlüsselwörter, die klar auf eine Aufgabe (statt Termin) deuten.
_TODO_HINTS = re.compile(
    r"\b(erinner\w*|aufgabe|todo|to-do|besorg\w*|kauf\w*|nicht vergessen|einkauf\w*|anrufen|mail\w*|schreib\w*)\b",
    re.IGNORECASE,
)
# Füllwörter, die nach dem Entfernen der Zeit-/Datums-Tokens noch am Titel kleben.
_FILLER = re.compile(
    r"^(um|am|den|der|die|das|einen|eine|ein|zum|zur|beim|bei|termin|erinnere?\s+mich\s+an|erinner\w*\s+an|erinner\w*|ich\s+muss|noch|bitte)\b[\s:,-]*",
    re.IGNORECASE,
)


@dataclass
class Capture:
    type: str            # "event" | "todo"
    title: str
    date: str | None = None        # ISO YYYY-MM-DD
    start_time: str | None = None  # HH:MM
    end_time: str | None = None    # HH:MM
    confidence: str = "niedrig"    # niedrig | mittel | hoch
    source: str = "rules"          # rules | llm
    dauer_min: int | None = None   # erkannte Dauer, auch ohne Uhrzeit
    ort: str | None = None         # "zuhause", wenn genannt
    wiederholung: str | None = None  # RRULE ohne Praefix, z. B. FREQ=WEEKLY;BYDAY=MO

    def to_dict(self) -> dict:
        return asdict(self)


def _next_weekday(base: date, target_wd: int) -> date:
    """Nächstes Vorkommen eines Wochentags ab base (inkl. base selbst)."""
    delta = (target_wd - base.weekday()) % 7
    return base + timedelta(days=delta)


def _resolve_year(day: int, month: int, base: date) -> date:
    """Datum mit fehlendem Jahr: nimm dieses Jahr, sonst nächstes (nie Vergangenheit)."""
    try:
        candidate = date(base.year, month, day)
    except ValueError:
        return base  # ungültig -> fallback base (wird selten erreicht)
    if candidate < base:
        try:
            candidate = date(base.year + 1, month, day)
        except ValueError:
            pass
    return candidate


_VORWORT = re.compile(r"(?<!\w)(?:so\s+gegen|um|gegen|am|ab|von|ca\.?)\s+$", re.IGNORECASE)


class _Extracted:
    """Sammelt gematchte Spans, um sie später aus dem Titel zu schneiden."""
    def __init__(self):
        self.spans: list[tuple[int, int]] = []
        self.nackter_wochentag = False

    def add(self, m: re.Match):
        self.spans.append((m.start(), m.end()))

    def add_span(self, start: int, ende: int):
        self.spans.append((start, ende))

    def strip(self, text: str) -> str:
        if not self.spans:
            out = text
        else:
            keep = []
            last = 0
            spans = []
            for s, e in self.spans:
                v = _VORWORT.search(text[:s])
                spans.append((v.start() if v else s, e))
            for s, e in sorted(spans):
                if s < last:
                    last = max(last, e)
                    continue
                keep.append(text[last:s])
                last = e
            keep.append(text[last:])
            out = " ".join(keep)
        out = re.sub(r"\s+", " ", out).strip(" ,;:-")
        # Führende Füllwörter iterativ entfernen
        while True:
            new = _FILLER.sub("", out).strip(" ,;:-")
            if new == out:
                break
            out = new
        return out.strip(" ,;:-")


def _maskieren(text: str, spans: list[tuple[int, int]]) -> str:
    """Ersetzt bereits verbrauchte Stellen durch Leerzeichen.

    Gleiche Länge wie das Original, damit die Positionen der nächsten Suche
    weiterhin auf den Rohtext passen und `_Extracted` vergleichbare Spans sammelt.
    """
    if not spans:
        return text
    zeichen = list(text)
    for s, e in spans:
        for i in range(max(s, 0), min(e, len(zeichen))):
            zeichen[i] = " "
    return "".join(zeichen)


_MINUTENWORTE = {"viertel": 15, "fünf": 5, "fuenf": 5, "zehn": 10, "zwanzig": 20}


def _uhr(p: str) -> str:
    """Eine Uhrzeit als Regex mit Gruppen-Praefix p (zweimal in einer Spanne)."""
    stunde = _ZAHL
    minuten = r"(?:viertel|fünf|fuenf|zehn|zwanzig|\d{1,2})"
    return (
        rf"(?:halb\s+(?P<{p}halb>{stunde})"
        rf"|dreiviertel\s+(?P<{p}dv>{stunde})"
        rf"|(?P<{p}vm>{minuten})\s+(?P<{p}vr>vor|nach)\s+(?P<{p}vh>{stunde})"
        rf"|(?P<{p}h>\d{{1,2}})[:.](?P<{p}m>\d{{2}})"
        rf"|(?P<{p}n>\d{{1,2}}))"
    )


def _uhr_wert(m: re.Match, p: str) -> tuple[int, int] | None:
    """(Stunde, Minute) aus einem `_uhr`-Treffer; 24:00 bleibt 24 (Aufrufer)."""
    g = m.groupdict()
    if g.get(p + "halb"):
        return (_zahl(g[p + "halb"]) - 1) % 24, 30
    if g.get(p + "dv"):
        return (_zahl(g[p + "dv"]) - 1) % 24, 45
    if g.get(p + "vm"):
        wort = g[p + "vm"].lower()
        mi = int(wort) if wort.isdigit() else _MINUTENWORTE[wort]
        h = _zahl(g[p + "vh"])
        if not (0 < mi < 60 and 0 <= h <= 24):
            return None
        if g[p + "vr"].lower() == "nach":
            return h % 24, mi
        return (h - 1) % 24, 60 - mi
    if g.get(p + "h"):
        h, mi = int(g[p + "h"]), int(g[p + "m"])
        if h == 24 and mi == 0:
            return 24, 0
        return (h, mi) if 0 <= h <= 23 and 0 <= mi <= 59 else None
    if g.get(p + "n"):
        h = int(g[p + "n"])
        return (h, 0) if 0 <= h <= 23 else None
    return None


def _fmt(h: int, mi: int) -> str:
    return f"{h:02d}:{mi:02d}"


# Spanne „von 9 bis 11", „10:15 bis 11:45", „7-9 Uhr", „halb 8 bis halb 10".
# Ein nacktes „2 bis 3" ohne von/Uhr/Minuten bleibt Text („2 bis 3 Kapitel").
_SPANNE = re.compile(
    r"(?<!\w)(?P<von>von\s+)?" + _uhr("a") + r"\s*(?:uhr\s*)?(?P<sep>bis|-|–)\s*"
    + _uhr("b") + r"(?P<uhr>\s*uhr)?(?!\w|[:.]\d)",
    re.IGNORECASE,
)


def _parse_spanne(text: str, ex: _Extracted) -> tuple[str, str | None] | None:
    for m in _SPANNE.finditer(text):
        g = m.groupdict()
        genau = any(g.get(k) for k in ("ah", "bh", "ahalb", "bhalb", "avm", "bvm", "adv", "bdv"))
        if g["sep"].lower() == "bis":
            if not (g["von"] or g["uhr"] or genau):
                continue
        elif not (g["uhr"] or genau):
            continue
        a, b = _uhr_wert(m, "a"), _uhr_wert(m, "b")
        if not a or not b or a[0] == 24:
            continue
        if b == (24, 0):
            b = (23, 59)
        ex.add(m)
        if b <= a:
            # Ueber Mitternacht traegt Capture nicht (kein Enddatum): Beginn ja,
            # Ende leer. Eine fehlende Angabe ist sichtbar, eine falsche nicht.
            return _fmt(*a), None
        return _fmt(*a), _fmt(*b)
    return None


def _parse_time_str(text: str, ex: _Extracted) -> str | None:
    """Findet die erste Zeitangabe. Gibt HH:MM zurück (24:00 als "24:00"), markiert den Span."""
    # halb X, viertel nach X, fünf vor X, dreiviertel X (auch mit Zahlwort)
    m = re.search(
        rf"(?<!\w)(?:halb\s+{_ZAHL}|dreiviertel\s+{_ZAHL}"
        rf"|(?:viertel|fünf|fuenf|zehn|zwanzig|\d{{1,2}})\s+(?:vor|nach)\s+{_ZAHL})(?!\w)",
        text, re.IGNORECASE)
    if m:
        w = _uhr_wert(re.fullmatch(_uhr(""), m.group(0), re.IGNORECASE), "")
        if w and w[0] != 24:
            ex.add(m)
            return _fmt(*w)
    # 15:30 / 15.30 Uhr / 24:00
    m = re.search(r"\b(\d{1,2})[:.](\d{2})\s*(uhr|h)?\b", text, re.IGNORECASE)
    if m and int(m.group(1)) == 24 and int(m.group(2)) == 0:
        ex.add(m)
        return "24:00"
    if m and 0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59:
        ex.add(m)
        return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
    for m in re.finditer(r"\b(um\s+)?(\d{1,2})\s*(uhr|h)\b", text, re.IGNORECASE):
        h = int(m.group(2))
        if not 0 <= h <= 23:
            continue
        if m.group(3).lower() == "h" and not m.group(1) and h <= H_DAUER_BIS:
            continue
        ex.add(m)
        return f"{h:02d}:00"
    # "um 14" (ohne Uhr-Suffix): negatives Lookahead schützt vor Datum (um 14.) / Zeit (um 14:30)
    m = re.search(r"\bum\s+(\d{1,2})(?![:.\d])", text, re.IGNORECASE)
    if m and 0 <= int(m.group(1)) <= 23:
        ex.add(m)
        return f"{int(m.group(1)):02d}:00"
    # "um acht Uhr", "um acht": Zahlwort nur mit "um" (ein/eine sind zu oft Artikel)
    m = re.search(r"\bum\s+(zwei|drei|vier|fünf|fuenf|sechs|sieben|acht|neun|zehn|elf|zwölf|zwoelf|eins)(\s+uhr)?\b",
                  text, re.IGNORECASE)
    if m:
        ex.add(m)
        return f"{_zahl(m.group(1)):02d}:00"
    return None


def _plus_monate(base: date, monate: int, tag: int | None = None) -> date | None:
    jahr, monat = divmod(base.month - 1 + monate, 12)
    jahr += base.year
    monat += 1
    tag = tag or base.day
    for t in range(tag, 27, -1) if tag > 28 else (tag,):
        try:
            return date(jahr, monat, t)
        except ValueError:
            continue
    return None


def _parse_date_str(text: str, base: date, ex: _Extracted) -> str | None:
    """Findet die erste Datumsangabe. Gibt ISO-Date zurück, markiert den Span.

    Setzt `ex.nackter_wochentag`, wenn das Datum nur aus einem Wochentag ohne
    „nächsten" kam: liegt die Uhrzeit dann heute schon hinter uns, ist der
    Wochentag in sieben Tagen gemeint (Owner-Wahl 2026-12-12).
    """
    low = text.lower()
    tage = "|".join(list(_WEEKDAYS) + list(_WOCHENTAG_TIPPFEHLER))
    alle_tage = {**_WEEKDAYS, **_WOCHENTAG_TIPPFEHLER}
    m = re.search(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)", text)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            d = None
        if d:
            ex.add(m)
            return d.isoformat()
    # in drei Tagen, in 2 Wochen (ab heute), in einem Monat (am 11.)
    m = re.search(rf"\bin\s+({_ZAHL})\s+(tag|tagen|woche|wochen|monat|monaten)\b(\s+ab\s+heute\b)?", low)
    if m:
        n = _zahl(m.group(1))
        ex.add(m)
        einheit = m.group(2)
        if einheit.startswith("tag"):
            return (base + timedelta(days=n)).isoformat()
        if einheit.startswith("woche"):
            return (base + timedelta(weeks=n)).isoformat()
        tag = None
        t = re.search(r"\bam\s+(\d{1,2})\.(?!\d)", low)
        if t and 1 <= int(t.group(1)) <= 31:
            ex.add(t)
            tag = int(t.group(1))
        d = _plus_monate(base, n, tag)
        return d.isoformat() if d else None
    # naechste Woche Freitag: der Tag in der Kalenderwoche nach dieser
    m = re.search(rf"\bn(?:ä|ae)chste[n]?\s+woche\s+(?:am\s+)?({tage})\b", low)
    if m:
        ex.add(m)
        montag = base - timedelta(days=base.weekday()) + timedelta(weeks=1)
        return (montag + timedelta(days=alle_tage[m.group(1)])).isoformat()
    # uebernaechsten Montag: eine Woche nach dem naechsten
    m = re.search(rf"\b(?:ü|ue)bern(?:ä|ae)chste[nr]?\s+({tage})\b", low)
    if m:
        ex.add(m)
        d = _next_weekday(base + timedelta(days=1), alle_tage[m.group(1)])
        return (d + timedelta(weeks=1)).isoformat()
    # relative Tage (mit den haeufigsten Tippfehlern)
    for word, offset in (("übermorgen", 2), ("uebermorgen", 2), ("übermorgn", 2),
                         ("morgen", 1), ("morgn", 1), ("heute", 0)):
        m = re.search(rf"\b{word}\b", low)
        if m:
            ex.add(m)
            return (base + timedelta(days=offset)).isoformat()
    m = re.search(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{2,4})?", text)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        if 1 <= day <= 31 and 1 <= month <= 12:
            ex.add(m)
            if m.group(3):
                year = int(m.group(3))
                if year < 100:
                    year += 2000
                try:
                    return date(year, month, day).isoformat()
                except ValueError:
                    return None
            return _resolve_year(day, month, base).isoformat()
    # "15. märz" / "15 maerz"
    m = re.search(r"\b(\d{1,2})\.?\s+(" + "|".join(_MONTHS) + r")\b", low)
    if m:
        day = int(m.group(1))
        month = _MONTHS[m.group(2)]
        if 1 <= day <= 31:
            ex.add(m)
            return _resolve_year(day, month, base).isoformat()
    # Wochentag
    for name, wd in alle_tage.items():
        m = re.search(rf"\b(?:am\s+)?(n(?:ä|ae)chsten\s+|kommenden\s+)?{name}\b", low)
        if m:
            ex.add(m)
            if m.group(1):
                return _next_weekday(base + timedelta(days=1), wd).isoformat()
            ex.nackter_wochentag = True
            return _next_weekday(base, wd).isoformat()
    # "am 11." ohne Monat: der naechste 11.
    m = re.search(r"\bam\s+(\d{1,2})\.(?!\d)", low)
    if m and 1 <= int(m.group(1)) <= 31:
        tag = int(m.group(1))
        for n in range(0, 3):
            d = _plus_monate(base.replace(day=1), n, tag)
            if d and d.day == tag and d >= base:
                ex.add(m)
                return d.isoformat()
    return None


# Ein nacktes "Nh" bis zu dieser Stundenzahl ist eine Dauer, darueber eine Uhrzeit.
H_DAUER_BIS = 8

_DAUER_WORTE = (
    (r"\b(?:eine\s+)?halbe\s+stunde\b", 30),
    (r"\b(?:eine\s+)?dreiviertel\s*stunde\b", 45),
    (r"\banderthalb\s+stunden\b", 90),
    (r"(?<!\w)(?:eine|[‘'’]ne|ne)\s+stunde\b", 60),
)


def _parse_duration_minutes(text: str, ex: _Extracted) -> int | None:
    m = re.search(
        r"\b(?:für\s+|fuer\s+)?(\d+(?:[.,]\d+)?)\s*(min\w*|std\.?|stunden?|h)(?!\w)",
        text, re.IGNORECASE,
    )
    if m:
        val = float(m.group(1).replace(",", "."))
        unit = m.group(2).lower()
        minuten = round(val if unit.startswith("min") else val * 60)
        if minuten > 0:
            ex.add(m)
            return minuten
    for muster, minuten in _DAUER_WORTE:
        m = re.search(r"(?:\b(?:für|fuer)\s+)?" + muster, text, re.IGNORECASE)
        if m:
            ex.add(m)
            return minuten
    return None


_ORT_ZUHAUSE = re.compile(r"\b(?:zu\s*hause|zuhause|daheim)\b", re.IGNORECASE)


# „im Büro", „in der Stadtbibliothek": nur ein grossgeschriebenes Wort, und nicht
# die Woerter, die nach „im" eine Zeit meinen.
_ORT_WORT = re.compile(r"(?<!\w)(?:im|in\s+der|in\s+dem|ins)\s+([A-ZÄÖÜ][\wäöüß-]*)")
_KEIN_ORT = {"monat", "jahr", "sommer", "winter", "herbst", "frühling", "fruehling",
             "urlaub", "moment", "kalender", "voraus", "anschluss"} | set(_MONTHS)


def _parse_ort(text: str, ex: _Extracted) -> str | None:
    m = _ORT_ZUHAUSE.search(text)
    if m:
        ex.add(m)
        return "zuhause"
    # Der Satzteil bleibt im Titel stehen („Runde im Park" ist der Titel, nicht
    # „Runde"); nur „zuhause" wird herausgeschnitten.
    for m in _ORT_WORT.finditer(text):
        if m.group(1).lower() not in _KEIN_ORT:
            return m.group(1)
    return None


_BYDAY = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")

# Reihenfolge: Spezielles vor Allgemeinem, sonst frisst „jeden" den Rest.
# Die Gegenstuecke in Freitext.kt muessen in derselben Reihenfolge stehen;
# Vertrag sind die Faelle mit `wiederholung` in tests/daten/freitext-faelle.json.
_WIEDERHOLUNG = (
    (rf"\balle\s+({_ZAHL})\s+wochen\b", lambda m: f"FREQ=WEEKLY;INTERVAL={_zahl(m.group(1))}"),
    (rf"\balle\s+({_ZAHL})\s+tage\b", lambda m: f"FREQ=DAILY;INTERVAL={_zahl(m.group(1))}"),
    (rf"\balle\s+({_ZAHL})\s+monate\b", lambda m: f"FREQ=MONTHLY;INTERVAL={_zahl(m.group(1))}"),
    (r"\b(?:jeden\s+tag|t(?:ä|ae)glich)\b", lambda m: "FREQ=DAILY"),
    (r"\b(?:jede\s+woche|w(?:ö|oe)chentlich)\b", lambda m: "FREQ=WEEKLY"),
    (r"\b(?:jeden\s+monat|monatlich)\b", lambda m: "FREQ=MONTHLY"),
    (r"\b(?:jedes\s+jahr|j(?:ä|ae)hrlich)\b", lambda m: "FREQ=YEARLY"),
)


def _nter_wochentag(monatserster: date, wd: int, n: int) -> date | None:
    """n-ter Wochentag wd im Monat von monatserster (n = -1: der letzte)."""
    if n > 0:
        d = _next_weekday(monatserster, wd) + timedelta(weeks=n - 1)
        return d if d.month == monatserster.month else None
    naechster = _plus_monate(monatserster, 1, 1)
    letzter = naechster - timedelta(days=1)
    return letzter - timedelta(days=(letzter.weekday() - wd) % 7)


def _parse_wiederholung(text: str, base: date, ex: _Extracted) -> tuple[str | None, str | None]:
    """Findet eine Wiederholung. Gibt (RRULE, Startdatum oder None) zurueck.

    „jeden Montag" und „montags" ergeben eine woechentliche Regel an diesem Tag
    und den naechsten Montag als Beginn; beim „jeden Montag" bleibt das Wort
    „Montag" stehen, damit die Datumssuche denselben Tag findet. Alles andere
    setzt nur die Regel, der Beginn kommt aus dem Datum oder ist heute.
    """
    low = text.lower()
    tage = "|".join(_WEEKDAYS)
    # jeden 1. des Monats
    m = re.search(r"\bjeden\s+(\d{1,2})\.\s*(?:des\s+|im\s+)?monats?\b", low)
    if m and 1 <= int(m.group(1)) <= 31:
        ex.add(m)
        tag = int(m.group(1))
        start = next(d for n in range(0, 14)
                     if (d := _plus_monate(base.replace(day=1), n, tag)) and d.day == tag and d >= base)
        return f"FREQ=MONTHLY;BYMONTHDAY={tag}", start.isoformat()
    # (an) jedem letzten Freitag im Monat, jeden ersten Montag im Monat
    m = re.search(rf"\b(?:an\s+)?jede[nm]\s+(ersten|zweiten|dritten|vierten|letzten)\s+({tage})\s+(?:im|des)\s+monats?\b", low)
    if m:
        ex.add(m)
        n = {"ersten": 1, "zweiten": 2, "dritten": 3, "vierten": 4, "letzten": -1}[m.group(1)]
        wd = _WEEKDAYS[m.group(2)]
        start = None
        for k in range(0, 14):
            d = _nter_wochentag(_plus_monate(base.replace(day=1), k, 1), wd, n)
            if d and d >= base:
                start = d
                break
        return f"FREQ=MONTHLY;BYDAY={n}{_BYDAY[wd]}", start.isoformat() if start else None
    # montags und mittwochs, montags, mittwochs und freitags
    m = re.search(rf"\b({tage})s((?:\s*(?:,|und)\s*(?:{tage})s)+)\b", low)
    if m:
        ex.add(m)
        wds = sorted({_WEEKDAYS[m.group(1)]} | {_WEEKDAYS[t] for t in re.findall(rf"({tage})s", m.group(2))})
        start = min(_next_weekday(base, wd) for wd in wds)
        return f"FREQ=WEEKLY;BYDAY={','.join(_BYDAY[wd] for wd in wds)}", start.isoformat()
    m = re.search(rf"\bjeden\s+({tage})\b", low)
    if m:
        ex.add_span(m.start(), m.start() + len("jeden"))
        return f"FREQ=WEEKLY;BYDAY={_BYDAY[_WEEKDAYS[m.group(1)]]}", None
    m = re.search(rf"\b({tage})s\b", low)
    if m:
        ex.add(m)
        wd = _WEEKDAYS[m.group(1)]
        return f"FREQ=WEEKLY;BYDAY={_BYDAY[wd]}", _next_weekday(base, wd).isoformat()
    for muster, regel in _WIEDERHOLUNG:
        m = re.search(muster, low)
        if m:
            ex.add(m)
            return regel(m), None
    return None, None


def _nachmittag(t: str | None) -> str | None:
    """„um 7 abends" = 19:00; was schon nach 12 liegt, bleibt."""
    if not t:
        return t
    h, mi = map(int, t.split(":"))
    return f"{h + 12:02d}:{mi:02d}" if 1 <= h <= 11 else t


def parse_capture(text: str, now: datetime | None = None) -> Capture:
    """Regelbasiertes Parsen eines Freitexts zu Termin/Aufgabe (rein lokal)."""
    now = now or datetime.now(BERLIN)
    base = now.date()
    raw = (text or "").strip()
    ex = _Extracted()

    wiederholung, wieder_start = _parse_wiederholung(raw, base, ex)
    date_iso = _parse_date_str(_maskieren(raw, ex.spans), base, ex) or wieder_start
    # Jede weitere Suche läuft auf dem Rest. Was als Datum gelesen wurde, ist
    # verbraucht; sonst liest "18h" in "Sport 18h" zweimal: als Uhrzeit 18:00
    # und als Dauer von 18 Stunden, was einen Termin von 18:00 bis 12:00 ergab.
    end_time = None
    spanne = _parse_spanne(_maskieren(raw, ex.spans), ex)
    if spanne:
        start_time, end_time = spanne
    else:
        start_time = _parse_time_str(_maskieren(raw, ex.spans), ex)
    dur = _parse_duration_minutes(_maskieren(raw, ex.spans), ex)
    ort = _parse_ort(_maskieren(raw, ex.spans), ex)
    abschnitt = _TAGESABSCHNITT.search(_maskieren(raw, ex.spans))
    if abschnitt:
        ex.add(abschnitt)
        if abschnitt.group(0).lower() in _NACHMITTAG:
            start_time, end_time = (_nachmittag(t) for t in (start_time, end_time))

    # 24:00 ist das Ende des genannten Tages, also 00:00 am naechsten.
    if start_time == "24:00":
        start_time = "00:00"
        date_iso = ((date.fromisoformat(date_iso) if date_iso else base) + timedelta(days=1)).isoformat()
    # Nackter Wochentag mit heute schon vergangener Uhrzeit meint naechste Woche.
    if (ex.nackter_wochentag and start_time and date_iso == base.isoformat()
            and start_time <= now.strftime("%H:%M")):
        date_iso = (base + timedelta(weeks=1)).isoformat()

    if start_time and dur and not end_time:
        h, m = map(int, start_time.split(":"))
        start_dt = datetime.combine(base, time(h, m))
        end_dt = start_dt + timedelta(minutes=dur)
        # Reicht die Dauer über Mitternacht, trägt `Capture` das nicht: es
        # gibt nur `end_time` als HH:MM, kein Enddatum. `strftime` schnitt den
        # Tageswechsel stillschweigend ab, und daraus entstand ein Termin, der
        # rückwärts läuft (23:00 bis 02:00). Dann lieber kein Ende: eine
        # fehlende Angabe ist sichtbar, eine falsche sieht richtig aus.
        if end_dt.date() == start_dt.date():
            end_time = end_dt.strftime("%H:%M")

    title = ex.strip(raw) or raw

    # Typ-Heuristik: explizite Aufgaben-Hinweise gewinnen; sonst entscheidet die Zeit.
    is_todo = bool(_TODO_HINTS.search(raw))
    # Ein Block mit Dauer, aber ohne Uhrzeit, ist ein Termin, dessen Zeit noch
    # gewaehlt wird (Vorschlaege im Router); vorher wurde er Aufgabe, und die
    # Dauer ging verloren.
    if (start_time or dur or wiederholung or abschnitt) and not is_todo:
        typ = "event"
    else:
        typ = "todo"

    # Konfidenz
    if start_time and date_iso:
        conf = "hoch"
    elif start_time or date_iso or dur:
        conf = "mittel"
    else:
        conf = "niedrig"

    # Ein Termin ohne Datum ist auf heute zu beziehen; ein Block ohne Uhrzeit
    # nicht, fuer ihn sucht der Router Vorschlaege ueber mehrere Tage.
    if typ == "event" and not date_iso and start_time:
        date_iso = base.isoformat()

    return Capture(
        type=typ, title=title, date=date_iso,
        start_time=start_time, end_time=end_time,
        confidence=conf, source="rules", dauer_min=dur, ort=ort,
        wiederholung=wiederholung if typ == "event" else None,
    )


# --- Optionaler LLM-Fallback (lokaler Gemma über Gateway) ---

_LLM_SYSTEM = (
    "Du extrahierst aus einem deutschen Freitext genau einen Kalendereintrag. "
    "Antworte NUR mit JSON: {\"type\":\"event|todo\",\"title\":\"...\","
    "\"date\":\"YYYY-MM-DD oder null\",\"start_time\":\"HH:MM oder null\","
    "\"end_time\":\"HH:MM oder null\"}. Kein Fließtext, keine Erklärung."
)


def _llm_configured() -> bool:
    return bool(getattr(settings, "LLM_GATEWAY_URL", "") and getattr(settings, "CAPTURE_LLM_ENABLED", False))


def llm_parse(text: str, now: datetime | None = None) -> Capture | None:
    """Fragt den lokalen Gemma nach strukturierter Extraktion. None bei Fehler/aus."""
    if not _llm_configured():
        return None
    now = now or datetime.now(BERLIN)
    body = {
        "model": getattr(settings, "LLM_MODEL", "gemma"),
        "messages": [
            {"role": "system", "content": _LLM_SYSTEM},
            {"role": "user", "content": f"Heute ist {now.date().isoformat()} ({now.strftime('%A')}). Text: {text}"},
        ],
        "temperature": 0,
        "max_tokens": 200,
    }
    headers = {"Content-Type": "application/json"}
    if getattr(settings, "LLM_API_KEY", ""):
        headers["Authorization"] = f"Bearer {settings.LLM_API_KEY}"
    url = settings.LLM_GATEWAY_URL.rstrip("/") + "/v1/chat/completions"
    try:
        req = request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        with request.urlopen(req, timeout=getattr(settings, "LLM_TIMEOUT", 60)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        parsed = _extract_json(content)
        if not parsed:
            return None
        return Capture(
            type=parsed.get("type") if parsed.get("type") in ("event", "todo") else "todo",
            title=(parsed.get("title") or text).strip(),
            date=parsed.get("date") or None,
            start_time=parsed.get("start_time") or None,
            end_time=parsed.get("end_time") or None,
            confidence="mittel",
            source="llm",
        )
    except (error.URLError, TimeoutError, OSError, KeyError, ValueError, json.JSONDecodeError):
        logger.info("LLM-Capture-Fallback nicht verfügbar/fehlgeschlagen", exc_info=True)
        return None


def _extract_json(content: str) -> dict | None:
    """Robustes JSON aus einer LLM-Antwort ziehen (auch wenn drumherum Text steht)."""
    m = re.search(r"\{.*\}", content, re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def capture(text: str, now: datetime | None = None, allow_llm: bool = True) -> Capture:
    """Parst Freitext regelbasiert; nutzt den LLM-Fallback nur bei niedriger Konfidenz."""
    result = parse_capture(text, now=now)
    if result.confidence == "niedrig" and allow_llm and _llm_configured():
        llm = llm_parse(text, now=now)
        if llm and (llm.date or llm.start_time):
            return llm
    return result
