"""Habit session scheduling engine with learning-aware load management."""

import logging
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from math import ceil
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

BERLIN = ZoneInfo("Europe/Berlin")

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from backend import anstrengung
from backend import budget as _budget
from backend.models import DailyGoal, DailyLoad, Event, Habit, HabitSession, Todo
from backend.recurrence import expand_event
from backend.routers.daytype import (
    DAYTYPE_CALENDARS,
    FEIERTAG_CALENDAR_ID,
    _get_daytype_display,
)

# Calendar IDs whose events control day-type logic (time windows, krank skip)
# but should NOT block time slots in the scheduler.
_DAYTYPE_CALENDAR_IDS = set(DAYTYPE_CALENDARS.values()) | {FEIERTAG_CALENDAR_ID}

# --- General caps ---
WEEKDAY_DAILY_CAP_MINUTES = 180   # 3h an Wochentagen (alle Habits)
WEEKEND_DAILY_CAP_MINUTES = 480   # 8h am Wochenende/Urlaub/Feiertag (alle Habits)
ZUSAMMENLEGEN_BIS_MINUTEN = _budget.PAUSE_MIN

HOBBY_ABEND_AB = (17, 0)
HOBBY_FRUEHESTENS = (12, 0)

RASTER_MINUTEN = 5

MINDESTANTEIL_ZAEHLER, MINDESTANTEIL_NENNER = 2, 3

WUNSCHZEITEN = {
    "morgens": ((5, 0), (11, 0)),
    "mittags": ((11, 0), (14, 0)),
    "nachmittags": ((14, 0), (18, 0)),
    "abends": ((18, 0), (23, 30)),
}

ABHAKEN_TAGE = 2


def _auf_raster(dt: datetime) -> datetime:
    """Auf das naechste Vielfache von RASTER_MINUTEN aufrunden, ohne Sekunden."""
    if dt.second or dt.microsecond:
        dt = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return dt + timedelta(minutes=(-dt.minute) % RASTER_MINUTEN)


def _mindestlaenge(laenge: int) -> int:
    """Kuerzeste Sitzung, die bei dieser ueblichen Laenge noch gelegt wird."""
    return max(15, ceil(laenge * MINDESTANTEIL_ZAEHLER / MINDESTANTEIL_NENNER))


def _wunschfenster(habit: Habit, day: date) -> tuple[datetime, datetime] | None:
    zeit = WUNSCHZEITEN.get(
        getattr(habit, "wunschzeit", None) or getattr(habit, "wunschzeit_gelernt", None) or ""
    )
    if zeit is None:
        return None
    (vh, vm), (bh, bm) = zeit
    return (datetime(day.year, day.month, day.day, vh, vm, tzinfo=BERLIN),
            datetime(day.year, day.month, day.day, bh, bm, tzinfo=BERLIN))


def _in_wunschzeit(habit: Habit, beginn: datetime) -> bool:
    fenster = _wunschfenster(habit, beginn.date())
    return fenster is None or fenster[0] <= beginn < fenster[1]

# --- Learning-specific caps ---
WEEKDAY_LEARNING_CAP_MINUTES = 90    # Max Lernen pro Werktag
WEEKEND_LEARNING_CAP_MINUTES = 240   # Max Lernen pro WE-Tag (4h)

# --- Strain system ---
STRAIN_DECAY_PER_REST = 0.4           # Erholung pro Ruhetag
STRAIN_INCREASE_PER_HOUR = 0.15       # Belastung pro Lernstunde
STRAIN_THRESHOLD_REST = 0.7           # Ab hier: Intensitaet reduzieren

# --- Redistribution ---
MAX_EXTRA_MINUTES_PER_DAY = 30        # Max Zusatzminuten bei Umverteilung
REDISTRIBUTION_HORIZON_DAYS = 7

# --- Input/Review ratios ---
INPUT_WEEKEND_RATIO = 0.7             # 70% WE-Lernen = Input
REVIEW_WEEKDAY_RATIO = 0.7            # 70% WT-Lernen = Review

WEEKDAY_NAMES = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def calculate_focus_minutes(session_duration: int, focus_block: int, break_min: int) -> int:
    """Calculate focus minutes from a calendar session duration using Pomodoro-style cycles."""
    cycle = focus_block + break_min
    n = session_duration // cycle
    r = session_duration - n * cycle
    return n * focus_block + min(r, focus_block)


def sessions_needed_for_focus_target(
    target_focus_min: float, focus_block: int, break_min: int, session_duration: int
) -> int:
    """How many calendar sessions are needed to reach a focus-minutes target."""
    focus_per_session = calculate_focus_minutes(session_duration, focus_block, break_min)
    if focus_per_session <= 0:
        return 1
    return ceil(target_focus_min / focus_per_session)


def _parse_time(time_str: str) -> tuple[int, int]:
    """Parse 'HH:MM' into (hour, minute)."""
    h, m = time_str.split(":")
    return int(h), int(m)


def _week_iso_str(d: date) -> str:
    """Return ISO week string like '2026-W09'."""
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _week_start_from_date(d: date) -> date:
    """Return the Monday of the week containing d."""
    return d - timedelta(days=d.weekday())


def _ensure_aware(dt: datetime) -> datetime:
    """Ensure a datetime is timezone-aware (default Berlin)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=BERLIN)
    return dt


# --- Strain calculation ---

def calculate_strain(db: Session, target_date: date) -> float:
    """Calculate rolling 7-day strain with exponential decay.

    Each learning hour increases strain by 0.15, each rest day reduces by 0.4.
    Yesterday = full weight, day before = 85%, etc.
    """
    strain = 0.0
    for days_ago in range(1, 8):
        d = target_date - timedelta(days=days_ago)
        decay = 0.85 ** (days_ago - 1)

        load = db.query(DailyLoad).filter(DailyLoad.date == d).first()
        if load:
            if load.is_off_day:
                strain -= STRAIN_DECAY_PER_REST * decay
            else:
                hours = load.learning_minutes / 60.0
                strain += STRAIN_INCREASE_PER_HOUR * hours * decay

    return max(0.0, min(1.0, strain))


def get_or_create_daily_load(db: Session, d: date) -> DailyLoad:
    """Get or create a DailyLoad row for a given date."""
    load = db.query(DailyLoad).filter(DailyLoad.date == d).first()
    if not load:
        load = DailyLoad(date=d)
        db.add(load)
        db.flush()
    return load


def update_daily_load_learning(db: Session, d: date):
    """Recalculate learning_minutes and strain for a date from completed/accepted sessions."""
    load = get_or_create_daily_load(db, d)

    d_start = datetime(d.year, d.month, d.day, tzinfo=BERLIN)
    d_end = d_start + timedelta(days=1)

    # Sum learning minutes from completed + accepted sessions of lernen habits
    sessions = (
        db.query(HabitSession)
        .join(Habit)
        .filter(
            HabitSession.start < d_end,
            HabitSession.end > d_start,
            HabitSession.status.in_(["completed", "accepted"]),
            Habit.category == "lernen",
        )
        .all()
    )
    total_min = sum(
        int((_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60)
        for s in sessions
    )
    load.learning_minutes = total_min
    load.strain = calculate_strain(db, d)
    db.flush()


def _get_strain_level(strain: float) -> str:
    """Return human-readable strain level in German."""
    if strain < 0.3:
        return "niedrig"
    elif strain < 0.5:
        return "mittel"
    elif strain < 0.7:
        return "hoch"
    else:
        return "kritisch"


# --- Slot finding (shared) ---

def _get_occupied_slots(db: Session, week_start: date, week_end: date) -> list[tuple[datetime, datetime]]:
    """Alle belegten Zeitfenster einer Woche: Termine (auch Serien), Habit-Sessions,
    Tagesziel-Bloecke und Todos mit Zeitblock."""
    ws = datetime(week_start.year, week_start.month, week_start.day, tzinfo=BERLIN)
    we = datetime(week_end.year, week_end.month, week_end.day, 23, 59, 59, tzinfo=BERLIN)

    events = (
        db.query(Event)
        .filter(
            Event.start < we,
            or_(
                Event.end > ws,
                and_(Event.recurrence_rule.isnot(None), Event.recurrence_rule != ""),
            ),
            Event.calendar_id.notin_(_DAYTYPE_CALENDAR_IDS),
        )
        .all()
    )
    vorkommen = []
    for e in events:
        for inst in expand_event(e, ws, we):
            i_start, i_end = _ensure_aware(inst["start"]), _ensure_aware(inst["end"])
            if i_end > ws and i_start < we:
                vorkommen.append((e.all_day, i_start, i_end,
                                  _budget.art_von_termin(e.calendar_id, e.travel_kind, e.activity_type)))
    slots = []
    for all_day, e_start, e_end, art in vorkommen:
        if all_day:
            day = e_start.date()
            last_blocked_day = (e_end - timedelta(seconds=1)).date()
            while day <= last_blocked_day:
                day_begin = datetime(day.year, day.month, day.day, 0, 0, tzinfo=BERLIN)
                day_finish = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=BERLIN)
                slots.append((day_begin, day_finish))
                day += timedelta(days=1)
        else:
            slots.append(_budget.mit_pause(e_start, e_end, art))

    sessions = (
        db.query(HabitSession)
        .filter(
            HabitSession.start < we,
            HabitSession.end > ws,
            HabitSession.status.notin_(["dismissed", "overridden"]),
        )
        .all()
    )
    for s in sessions:
        slots.append(_budget.mit_pause(_ensure_aware(s.start), _ensure_aware(s.end),
                                       _budget.art_von_gewohnheit(s.habit)))

    # Tagesziele mit Zeitblock blockieren wie weiche Termine (höher als Habits).
    slots.extend(_budget.mit_pause(s, e) for s, e in _get_goal_blocks(db, ws, we))

    planned = (
        db.query(Todo)
        .filter(
            Todo.scheduled_start.isnot(None),
            Todo.scheduled_end.isnot(None),
            Todo.scheduled_start < we,
            Todo.scheduled_end > ws,
            Todo.status.notin_(["done", "cancelled"]),
            Todo.completed == False,  # noqa: E712
        )
        .all()
    )
    for t in planned:
        slots.append(_budget.mit_pause(_ensure_aware(t.scheduled_start), _ensure_aware(t.scheduled_end)))

    from backend import fremde_belegungen
    for b_start, b_ende in fremde_belegungen.im_zeitraum(db, ws, we):
        slots.append(_budget.mit_pause(_ensure_aware(b_start), _ensure_aware(b_ende)))

    return slots


# Goal-Status, die noch Zeit beanspruchen (zukünftig planungsrelevant).
_ACTIVE_GOAL_STATUSES = ("planned", "active")


def _get_goal_blocks(db: Session, ws: datetime, we: datetime) -> list[tuple[datetime, datetime]]:
    """Zeitblöcke aktiver Tagesziele im Zeitfenster [ws, we)."""
    goals = (
        db.query(DailyGoal)
        .filter(
            DailyGoal.scheduled_start.isnot(None),
            DailyGoal.scheduled_end.isnot(None),
            DailyGoal.scheduled_start < we,
            DailyGoal.scheduled_end > ws,
            DailyGoal.status.in_(_ACTIVE_GOAL_STATUSES),
        )
        .all()
    )
    return [(_ensure_aware(g.scheduled_start), _ensure_aware(g.scheduled_end)) for g in goals]


def _find_free_slots(
    day: date,
    window_start_str: str,
    window_end_str: str,
    occupied: list[tuple[datetime, datetime]],
    min_duration_minutes: int,
    vorlauf_minuten: int | None = None,
) -> list[tuple[datetime, datetime]]:
    """Freie Luecken im Fenster eines Tages.

    `occupied` traegt die Pause NACH jeder Belegung schon (budget.mit_pause).
    `vorlauf_minuten` ist die Pause des Blocks, der gelegt werden soll: so viel
    Abstand haelt er vor der naechsten Belegung (nicht vor dem Fensterende, dort
    ist Bettvorbereitung). Ohne Angabe die Pause eines Blocks der Mindestlaenge.
    """
    sh, sm = _parse_time(window_start_str)
    eh, em = _parse_time(window_end_str)

    window_start = datetime(day.year, day.month, day.day, sh, sm, tzinfo=BERLIN)
    window_end = datetime(day.year, day.month, day.day, eh, em, tzinfo=BERLIN)

    if window_end <= window_start:
        return []

    if vorlauf_minuten is None:
        vorlauf_minuten = _budget.pause_nach(min_duration_minutes)
    vorlauf = timedelta(minutes=vorlauf_minuten)
    blockers = []
    for occ_start, occ_end in occupied:
        occ_start = occ_start - vorlauf
        if occ_end > window_start and occ_start < window_end:
            blockers.append((max(occ_start, window_start), min(occ_end, window_end)))

    blockers.sort(key=lambda x: x[0])

    # Jede Luecke beginnt auf dem Raster (RASTER_MINUTEN); was davor liegt, bleibt frei.
    free = []
    cursor = window_start
    for blk_start, blk_end in blockers:
        anfang = _auf_raster(cursor)
        if blk_start > anfang:
            gap_minutes = (blk_start - anfang).total_seconds() / 60
            if gap_minutes >= min_duration_minutes:
                free.append((anfang, blk_start))
        cursor = max(cursor, blk_end)

    anfang = _auf_raster(cursor)
    if anfang < window_end:
        gap_minutes = (window_end - anfang).total_seconds() / 60
        if gap_minutes >= min_duration_minutes:
            free.append((anfang, window_end))

    return free


def _merge_same_day_sessions(db: Session, habit_id: str, week_iso: str):
    """Merge adjacent pending sessions for the same habit on the same day."""
    sessions = (
        db.query(HabitSession)
        .filter(
            HabitSession.habit_id == habit_id,
            HabitSession.week_iso == week_iso,
            HabitSession.status == "pending",
        )
        .order_by(HabitSession.start)
        .all()
    )

    by_day: dict[date, list[HabitSession]] = defaultdict(list)
    for s in sessions:
        by_day[_ensure_aware(s.start).date()].append(s)

    for day_sessions in by_day.values():
        if len(day_sessions) <= 1:
            continue
        day_sessions.sort(key=lambda s: _ensure_aware(s.start))

        keeper = day_sessions[0]
        for extra in day_sessions[1:]:
            extra_start = _ensure_aware(extra.start)
            keeper_end = _ensure_aware(keeper.end)
            gap_minutes = (extra_start - keeper_end).total_seconds() / 60
            if gap_minutes < ZUSAMMENLEGEN_BIS_MINUTEN:
                extra_end = _ensure_aware(extra.end)
                if extra_end > keeper_end:
                    keeper.end = extra.end
                db.delete(extra)
            else:
                keeper = extra


# --- Consecutive learning days check ---

def _count_consecutive_learning_days(db: Session, target_date: date, habit_id: str) -> int:
    """Count consecutive days before target_date that have completed/accepted learning sessions."""
    count = 0
    d = target_date - timedelta(days=1)
    while count < 14:  # safety limit
        d_start = datetime(d.year, d.month, d.day, tzinfo=BERLIN)
        d_end = d_start + timedelta(days=1)
        has_session = (
            db.query(HabitSession)
            .filter(
                HabitSession.habit_id == habit_id,
                HabitSession.start < d_end,
                HabitSession.end > d_start,
                HabitSession.status.in_(["completed", "accepted", "pending"]),
            )
            .first()
        )
        if has_session:
            count += 1
            d -= timedelta(days=1)
        else:
            break
    return count


def _is_off_day(db: Session, d: date) -> bool:
    """Check if a date is a learning off-day."""
    load = db.query(DailyLoad).filter(DailyLoad.date == d).first()
    return load.is_off_day if load else False


# --- Day info helpers ---

def _is_weekend_like(db: Session, day: date) -> bool:
    """Check if day uses weekend time windows."""
    day_type = _get_daytype_display(db, day)
    return day_type in ("wochenende", "urlaub", "feiertag")


def _get_learning_cap(db: Session, day: date) -> int:
    """Get the learning minutes cap for a specific day."""
    return WEEKEND_LEARNING_CAP_MINUTES if _is_weekend_like(db, day) else WEEKDAY_LEARNING_CAP_MINUTES


def _get_general_cap(db: Session, day: date) -> int:
    """Get the general daily cap for a specific day."""
    return WEEKEND_DAILY_CAP_MINUTES if _is_weekend_like(db, day) else WEEKDAY_DAILY_CAP_MINUTES


def _get_existing_learning_minutes(db: Session, day: date) -> int:
    """Get total scheduled learning minutes for a day (non-dismissed)."""
    d_start = datetime(day.year, day.month, day.day, tzinfo=BERLIN)
    d_end = d_start + timedelta(days=1)
    sessions = (
        db.query(HabitSession)
        .join(Habit)
        .filter(
            HabitSession.start < d_end,
            HabitSession.end > d_start,
            HabitSession.status.notin_(["dismissed"]),
            Habit.category == "lernen",
        )
        .all()
    )
    return sum(
        int((_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60)
        for s in sessions
    )


def _assign_session_type(is_weekend_like: bool) -> str:
    """Determine session type based on day type.

    Weekend-like days favor input (new material), weekdays favor review.
    """
    import random
    if is_weekend_like:
        return "input" if random.random() < INPUT_WEEKEND_RATIO else "review"
    else:
        return "review" if random.random() < REVIEW_WEEKDAY_RATIO else "input"


def _gleiche_art_davor(db: Session | None, habit: Habit, slot_start: datetime) -> bool:
    """Endet kurz vor `slot_start` eine Sitzung derselben Kategorie?"""
    if db is None or not habit.category:
        return False
    db.flush()
    s = _ensure_aware(slot_start)
    davor = (db.query(HabitSession).join(Habit, HabitSession.habit_id == Habit.id)
             .filter(Habit.category == habit.category,
                     HabitSession.status.notin_(["dismissed", "overridden"]),
                     HabitSession.end <= s.replace(tzinfo=None),
                     HabitSession.end >= (s - timedelta(minutes=_budget.GROSSE_PAUSE_MINUTEN)).replace(tzinfo=None))
             .first())
    return davor is not None


def _slot_waehlen(
    habit: Habit,
    day: date,
    free_slots: list[tuple[datetime, datetime]],
    dauer_minuten: int,
    db: Session | None = None,
) -> tuple[datetime, datetime] | None:
    """Welche freie Luecke eine Gewohnheit bekommt: die frueheste, Hobbys abends.

    Owner 2026-11-09 („lieber abwechseln"): liegt direkt davor schon dieselbe
    Kategorie (Lernen nach Lernen), wird eine andere Luecke vorgezogen, wenn es
    eine gibt; sonst bleibt die frueheste.

    Mit Wunschzeit (`Habit.wunschzeit`) gewinnt die erste Luecke, in der die
    Sitzung im Wunschfenster beginnen kann; erst ohne Treffer gilt das Uebrige.
    Danach (seit 2026-12-05) eine freie Stunde aus der Handymessung
    (`_in_freier_zeit`, nicht fuer Anstrengendes), dann nach Anstrengung:
    Leichtes ab `anstrengung.LEICHT_AB`, sonst die frueheste Luecke.
    """
    fenster = _wunschfenster(habit, day)
    if fenster is not None:
        dauer = timedelta(minutes=dauer_minuten)
        for slot_start, slot_end in free_slots:
            beginn = max(slot_start, _auf_raster(fenster[0]))
            if beginn < fenster[1] and slot_end - beginn >= dauer:
                return beginn, slot_end
    stufe = anstrengung.wirksam(habit)
    if db is not None and stufe != "anstrengend":
        frueh = HOBBY_ABEND_AB if habit.category == "hobby" else (0, 0)
        treffer = _in_freier_zeit(db, day, free_slots, dauer_minuten, frueh)
        if treffer is not None:
            return treffer
    if habit.category != "hobby":
        if not free_slots:
            return None
        # Leichtes bevorzugt ab LEICHT_AB (weich), Anstrengendes und Mittleres frueh.
        kandidaten = free_slots
        if stufe == "leicht":
            ab = datetime(day.year, day.month, day.day, *anstrengung.LEICHT_AB, tzinfo=BERLIN)
            dauer = timedelta(minutes=dauer_minuten)
            spaet = [(max(a, ab), e) for a, e in free_slots if e - max(a, ab) >= dauer]
            kandidaten = spaet or free_slots
        for slot in kandidaten:
            if not _gleiche_art_davor(db, habit, slot[0]):
                return slot
        return kandidaten[0]
    dauer = timedelta(minutes=dauer_minuten)
    for h, m in (HOBBY_ABEND_AB, HOBBY_FRUEHESTENS):
        ab = datetime(day.year, day.month, day.day, h, m, tzinfo=BERLIN)
        for slot_start, slot_end in free_slots:
            beginn = max(slot_start, ab)
            if slot_end - beginn >= dauer:
                return beginn, slot_end
    return None


def _in_freier_zeit(
    db: Session,
    day: date,
    free_slots: list[tuple[datetime, datetime]],
    dauer_minuten: int,
    frueh: tuple[int, int] = (0, 0),
) -> tuple[datetime, datetime] | None:
    """Erste Luecke, in der die Sitzung in einer freien Stunde beginnt (backend/freie_zeit.py)."""
    from backend import freie_zeit

    stunden = sorted(h for h in freie_zeit.freie_stunden(db, _is_weekend_like(db, day)) if (h, 0) >= frueh)
    dauer = timedelta(minutes=dauer_minuten)
    for h in stunden:
        anfang = _auf_raster(datetime(day.year, day.month, day.day, h, 0, tzinfo=BERLIN))
        for slot_start, slot_end in free_slots:
            beginn = max(slot_start, anfang)
            if beginn.hour == h and beginn.date() == day and slot_end - beginn >= dauer:
                return beginn, slot_end
    return None


def _zaehlt_als_geplant(s: HabitSession, jetzt: datetime) -> bool:
    """Zaehlt die Sitzung gegen den Wochenbedarf?

    Verpasste und vergangene offene nicht: sie sind weder getan noch kommen sie
    noch. Bis 2026-11-21 loeschte der Neuplan vergangene offene Sitzungen der
    Woche; seit sie zwei Tage zum Abhaken stehen bleiben (ABHAKEN_TAGE), muessen
    sie hier herausfallen, sonst plante der Rest der Woche um sie zu wenig.
    """
    if s.status in ("dismissed", "missed"):
        return False
    return not (s.status == "pending" and _ensure_aware(s.end) <= jetzt)


def verpasste_markieren(db: Session, jetzt: datetime | None = None) -> int:
    """Offene Sitzungen, die seit ABHAKEN_TAGE vorbei sind, werden `missed`."""
    jetzt = jetzt or datetime.now(BERLIN)
    grenze = _ensure_aware(jetzt).astimezone(BERLIN).replace(tzinfo=None) - timedelta(days=ABHAKEN_TAGE)
    return (
        db.query(HabitSession)
        .filter(HabitSession.status == "pending", HabitSession.end <= grenze)
        .update({"status": "missed"}, synchronize_session=False)
    )


def _hat_sitzung_am_tag(db: Session, habit_id: str, day: date) -> bool:
    db.flush()
    anfang = datetime(day.year, day.month, day.day)
    return (
        db.query(HabitSession.id)
        .filter(
            HabitSession.habit_id == habit_id,
            HabitSession.start >= anfang,
            HabitSession.start < anfang + timedelta(days=1),
            HabitSession.status.notin_(["dismissed", "overridden", "cancelled", "missed"]),
        )
        .first()
        is not None
    )


def _place_session(
    db: Session,
    habit: Habit,
    day: date,
    occupied: list[tuple[datetime, datetime]],
    habit_minutes_per_day: dict[date, float],
    week_iso: str,
    session_type: str = "standard",
    max_minutes: int | None = None,
    learning_minutes_per_day: dict[date, float] | None = None,
    mindest_minuten: int = 15,
    dauer: int | None = None,
    trotz_fokus: bool = False,
) -> HabitSession | None:
    """Try to place a single session on a given day. Returns the session or None.

    `dauer` ersetzt die uebliche Sitzungslaenge (Lernbloecke beim Fuellen freier
    Tage), `trotz_fokus` legt auch eine ruhende Fuell-Gewohnheit.
    """
    from backend import budget, fokus, schlafplan

    if not trotz_fokus and fokus.ruht(db, habit.id, day):
        return None
    if fokus.fuell_gewohnheit(db, day) != habit.id and _hat_sitzung_am_tag(db, habit.id, day):
        return None

    day_type = _get_daytype_display(db, day)
    is_wl = day_type in ("wochenende", "urlaub", "feiertag")
    w_start, w_end = budget.fenster_hhmm(db, day, ausklang=not anstrengung.darf_in_ruhige_zeit(habit))

    grenze = schlafplan.abendgrenze(db, day)
    if grenze < w_end:
        w_end = grenze

    laenge = dauer or budget.sitzungslaenge(db, habit)
    session_duration = min(laenge, max_minutes) if max_minutes else laenge

    # Tageskappe = freie Zeit des Tages (budget.freie_minuten), keine feste Zahl mehr;
    # wer in den Ausklang darf, hat dessen halbe Stunde dazu.
    general_cap = budget.freie_minuten(db, day)
    if anstrengung.darf_in_ruhige_zeit(habit):
        general_cap += budget.RUHIGE_ZEIT_MINUTEN
    remaining_cap = general_cap - habit_minutes_per_day.get(day, 0)
    if remaining_cap < 15:
        return None
    session_duration = min(session_duration, int(remaining_cap))
    if session_duration < max(mindest_minuten, _mindestlaenge(laenge)):
        return None

    jetzt = datetime.now(BERLIN)
    tag_belegt = occupied
    if day == jetzt.date():
        tag_belegt = occupied + [(datetime(day.year, day.month, day.day, tzinfo=BERLIN), jetzt)]

    pause = budget.pause_nach(session_duration, budget.art_von_gewohnheit(habit))
    free_slots = _find_free_slots(day, w_start, w_end, tag_belegt, session_duration, pause)
    slot = _slot_waehlen(habit, day, free_slots, session_duration, db)
    fest = slot is not None and _wunschfenster(habit, day) is not None and _in_wunschzeit(habit, slot[0])
    essen_gleitet = False
    abend_ab = datetime(day.year, day.month, day.day, *HOBBY_ABEND_AB, tzinfo=BERLIN)
    if habit.category == "hobby" and not fest and (slot is None or slot[0] < abend_ab):
        phasen = [HOBBY_ABEND_AB] + ([HOBBY_FRUEHESTENS] if slot is None else [])
        verschoben = _hobby_vor_dem_essen(day, w_start, w_end, tag_belegt, session_duration, pause, phasen)
        if verschoben is not None:
            slot, essen_gleitet = verschoben, True
    if slot is None:
        return None

    slot_start, slot_end = slot
    session_end = slot_start + timedelta(minutes=session_duration)
    if session_end > slot_end:
        session_end = slot_end

    session = HabitSession(
        habit_id=habit.id,
        start=slot_start,
        end=session_end,
        status="pending",
        week_iso=week_iso,
        session_type=session_type,
    )
    db.add(session)
    pause_ende = budget.mit_pause(slot_start, session_end, budget.art_von_gewohnheit(habit))[1]
    if _strecke_minuten(db, session) >= budget.LANGE_STRECKE_MINUTEN:
        pause_ende = max(pause_ende, session_end + timedelta(minutes=budget.GROSSE_PAUSE_MINUTEN))
    occupied.append((slot_start, pause_ende))
    if essen_gleitet:
        occupied[:] = [x for x in occupied
                       if not (isinstance(x, budget.Mahlzeit) and x[0].date() == day)]
        budget.cache_leeren(db)
        occupied.extend(x for x in budget.arbeit_belegt(db, day) if isinstance(x, budget.Mahlzeit))
    session_minutes = (session_end - slot_start).total_seconds() / 60
    habit_minutes_per_day[day] = habit_minutes_per_day.get(day, 0) + session_minutes
    if habit.category == "lernen" and learning_minutes_per_day is not None:
        learning_minutes_per_day[day] = learning_minutes_per_day.get(day, 0) + session_minutes
    return session


def _essen_passt_um(
    day: date,
    w_end: str,
    ohne_essen: list[tuple[datetime, datetime]],
    essen: list,
    film: tuple[datetime, datetime],
) -> bool:
    """Passt jede Mahlzeit des Tages noch in ihr Fenster, wenn `film` (samt
    Pause) liegt? Wohin genau, rechnet danach `budget.mahlzeiten`."""
    from backend import tagesdecke

    fenster = {"mittag": tagesdecke.MITTAG_FENSTER, "abend": tagesdecke.ABEND_FENSTER}
    mit_film = ohne_essen + [film]
    for m in essen:
        f_von, f_bis = (t.strftime("%H:%M") for t in fenster[m.art])
        m_dauer = int((m[1] - m[0]).total_seconds() // 60)
        if not _find_free_slots(day, f_von, min(f_bis, w_end), mit_film, m_dauer, 0):
            return False
    return True


def _hobby_vor_dem_essen(
    day: date,
    w_start: str,
    w_end: str,
    belegt: list[tuple[datetime, datetime]],
    dauer: int,
    pause: int,
    phasen: list[tuple[int, int]],
) -> tuple[datetime, datetime] | None:
    """Lage fuer ein Hobby, wenn die Mahlzeiten dafuer in ihrem Fenster gleiten.

    Owner 2026-11-09: ist der Abend knapp, liegt der Filmabend ab 17:00 und das
    Essen danach, solange es noch in sein Fenster passt; erst sonst Nachmittag.
    Dasselbe mittags: das Mittagessen rueckt vor, statt dass der Film ausfaellt.
    Geprueft wird nur, dass jede Mahlzeit noch in ihr Fenster passt; wohin genau,
    rechnet danach `budget.mahlzeiten` (Wunschzeit so nah wie moeglich).
    """
    essen = [x for x in belegt if isinstance(x, _budget.Mahlzeit) and x[0].date() == day]
    if not essen:
        return None
    ohne = [x for x in belegt if not any(x is m for m in essen)]
    schritt = timedelta(minutes=10)

    def _essen_passt(film: tuple[datetime, datetime]) -> bool:
        return _essen_passt_um(day, w_end, ohne, essen, film)

    frei = _find_free_slots(day, w_start, w_end, ohne, dauer, pause)
    for h, mi in phasen:
        ab = datetime(day.year, day.month, day.day, h, mi, tzinfo=BERLIN)
        for frei_start, frei_ende in frei:
            beginn = max(frei_start, ab)
            while frei_ende - beginn >= timedelta(minutes=dauer):
                ende = beginn + timedelta(minutes=dauer)
                if _essen_passt(_budget.mit_pause(beginn, ende)):
                    return beginn, frei_ende
                beginn += schritt
    return None


def _strecke_minuten(db: Session, session: HabitSession) -> float:
    """Geplante Minuten am Stueck bis einschliesslich `session` (Owner 2026-11-09:
    nach 3 h eine Stunde Pause). Am Stueck heisst: Luecke hoechstens eine normale
    Pause; eine Mahlzeit dazwischen beendet die Strecke. Nur Sitzungen zaehlen,
    feste Termine nicht."""
    db.flush()
    s_start, s_end = _ensure_aware(session.start), _ensure_aware(session.end)
    tag_beginn = datetime(s_start.year, s_start.month, s_start.day, tzinfo=BERLIN)
    vorher = sorted(
        (x for x in db.query(HabitSession).filter(
            HabitSession.start >= tag_beginn.replace(tzinfo=None),
            HabitSession.end <= s_end.replace(tzinfo=None),
            HabitSession.status.notin_(["dismissed", "overridden"])).all()
         if x is not session),
        key=lambda x: _ensure_aware(x.end), reverse=True)
    summe = (s_end - s_start).total_seconds() / 60
    kante = s_start
    for x in vorher:
        x_end = _ensure_aware(x.end)
        if x_end > kante or (kante - x_end) > timedelta(minutes=_budget.PAUSE_MAX):
            break
        summe += (x_end - _ensure_aware(x.start)).total_seconds() / 60
        kante = _ensure_aware(x.start)
    return summe


# --- Learning habit scheduler ---

def _schedule_learning_habit(
    db: Session,
    habit: Habit,
    week_start: date,
    week_iso: str,
    occupied: list[tuple[datetime, datetime]],
    habit_minutes_per_day: dict[date, float],
    learning_minutes_per_day: dict[date, float] | None = None,
) -> int:
    """Schedule a learning habit with strain awareness, off-days, and input/review types."""
    today = date.today()
    created = 0

    from backend import budget
    target_minutes = budget.ziel_minuten(db, habit, week_start)

    # 2. Subtract already scheduled (non-dismissed) sessions
    existing_sessions = (
        db.query(HabitSession)
        .filter(
            HabitSession.habit_id == habit.id,
            HabitSession.week_iso == week_iso,
            HabitSession.status.notin_(["dismissed"]),
        )
        .all()
    )
    jetzt = datetime.now(BERLIN)
    existing_minutes = sum(
        (_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60
        for s in existing_sessions if _zaehlt_als_geplant(s, jetzt)
    )
    remaining_minutes = max(0, target_minutes - existing_minutes)

    if remaining_minutes <= 0:
        return 0

    existing_review = (
        db.query(HabitSession)
        .filter(
            HabitSession.habit_id == habit.id,
            HabitSession.week_iso == week_iso,
            HabitSession.session_type == "review",
            HabitSession.pinned == True,
            HabitSession.status.notin_(["dismissed", "missed"]),
        )
        .first()
    )
    review_minutes = 0 if existing_review else min(60, remaining_minutes)
    distribution_minutes = remaining_minutes - review_minutes

    # 4. Weekday/Weekend split
    weekday_minutes = distribution_minutes * habit.weekday_target_ratio
    weekend_minutes = distribution_minutes * (1 - habit.weekday_target_ratio)

    # 5. Build available days (consecutive check is per-habit, no global off-days)
    weekday_days = []
    weekend_days = []
    for day_offset in range(7):
        day = week_start + timedelta(days=day_offset)
        if day < today:
            continue
        day_type = _get_daytype_display(db, day)
        if day_type == "krank":
            continue

        # Per-habit consecutive rest check (skip day for THIS habit only)
        consecutive = _count_consecutive_learning_days(db, day, habit.id)
        if consecutive >= habit.max_consecutive_days:
            continue

        is_wl = day_type in ("wochenende", "urlaub", "feiertag")
        if is_wl:
            weekend_days.append(day)
        else:
            weekday_days.append(day)

    # 8. Distribute minutes across available days
    session_cap = budget.sitzungslaenge(db, habit)

    def _distribute_to_days(days: list[date], total_min: float, is_weekend: bool) -> tuple[int, float]:
        """Distribute minutes across days. Returns (sessions_placed, minutes_placed)."""
        nonlocal created
        if not days or total_min <= 0:
            return 0, 0.0
        per_day = total_min / len(days)
        mindest = _mindestlaenge(session_cap)
        if per_day < mindest:
            n = max(1, round(total_min / session_cap))
            if n < len(days):
                days = [days[int(i * len(days) / n)] for i in range(n)]
                per_day = total_min / len(days)
        placed = 0
        minutes_placed = 0.0

        for day in days:
            day_budget = per_day
            while day_budget >= mindest:
                this_session = min(session_cap, day_budget)
                if this_session < 15:
                    break
                s_type = _assign_session_type(is_weekend)
                result = _place_session(
                    db, habit, day, occupied, habit_minutes_per_day,
                    week_iso, session_type=s_type, max_minutes=int(this_session),
                    learning_minutes_per_day=learning_minutes_per_day,
                )
                if result:
                    placed += 1
                    created += 1
                    actual = (_ensure_aware(result.end) - _ensure_aware(result.start)).total_seconds() / 60
                    day_budget -= actual
                    minutes_placed += actual
                else:
                    break
        return placed, minutes_placed

    _, weekend_placed = _distribute_to_days(weekend_days, weekend_minutes, is_weekend=True)
    _, weekday_placed = _distribute_to_days(weekday_days, weekday_minutes, is_weekend=False)

    # Overflow: redistribute unfilled minutes to the other side
    weekend_leftover = max(0, weekend_minutes - weekend_placed)
    weekday_leftover = max(0, weekday_minutes - weekday_placed)
    if weekend_leftover > 0 and weekday_days:
        _, extra_wd = _distribute_to_days(weekday_days, weekend_leftover, is_weekend=False)
        weekday_placed += extra_wd
    if weekday_leftover > 0 and weekend_days:
        _, extra_we = _distribute_to_days(weekend_days, weekday_leftover, is_weekend=True)
        weekend_placed += extra_we

    review_placed = 0.0
    if not existing_review:
        review_candidates = []
        for wd in [6, 5, 4]:
            candidate = week_start + timedelta(days=wd)
            if candidate >= today:
                day_type = _get_daytype_display(db, candidate)
                if day_type != "krank":
                    review_candidates.append(candidate)

        for review_day in review_candidates:
            result = _place_session(
                db, habit, review_day, occupied, habit_minutes_per_day,
                week_iso, session_type="review", max_minutes=int(review_minutes),
                learning_minutes_per_day=learning_minutes_per_day,
            )
            if result:
                result.pinned = True
                created += 1
                review_placed = (_ensure_aware(result.end) - _ensure_aware(result.start)).total_seconds() / 60
                break
    # Eine schon liegende Wiederholung ist in existing_minutes abgezogen.

    # 10. Gap-fill: if total placed is still under target, try to fill remaining
    total_placed = weekday_placed + weekend_placed + review_placed
    gap = remaining_minutes - total_placed
    if gap >= 15:
        # Try all available days (weekend first for more capacity)
        all_days = weekend_days + weekday_days
        for day in all_days:
            if gap < 15:
                break
            is_wl = day in weekend_days
            this_session = min(session_cap, int(gap))
            if this_session < 15:
                break
            result = _place_session(
                db, habit, day, occupied, habit_minutes_per_day,
                week_iso, session_type="standard", max_minutes=this_session,
                learning_minutes_per_day=learning_minutes_per_day,
            )
            if result:
                created += 1
                actual = (_ensure_aware(result.end) - _ensure_aware(result.start)).total_seconds() / 60
                gap -= actual

    return created


# --- Simple habit scheduler (lesen + sonstige) ---

def _schedule_simple_habit(
    db: Session,
    habit: Habit,
    week_start: date,
    week_iso: str,
    occupied: list[tuple[datetime, datetime]],
    habit_minutes_per_day: dict[date, float],
) -> int:
    """Schedule a non-learning habit using minute-based distribution."""
    today = date.today()

    from backend import budget
    target_minutes = budget.ziel_minuten(db, habit, week_start)

    # Subtract already scheduled (accepted/completed) sessions
    existing_sessions = (
        db.query(HabitSession)
        .filter(
            HabitSession.habit_id == habit.id,
            HabitSession.week_iso == week_iso,
            HabitSession.status.notin_(["dismissed"]),
        )
        .all()
    )
    jetzt = datetime.now(BERLIN)
    existing_minutes = sum(
        (_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60
        for s in existing_sessions if _zaehlt_als_geplant(s, jetzt)
    )
    remaining_minutes = max(0, target_minutes - existing_minutes)
    if remaining_minutes < 15:
        return 0

    # Collect available days (skip past, skip krank)
    available_days = []
    for day_offset in range(7):
        day = week_start + timedelta(days=day_offset)
        if day < today:
            continue
        day_type = _get_daytype_display(db, day)
        if day_type == "krank":
            continue
        available_days.append(day)

    if budget.vorrang(db, habit) == budget.VORRANG_REST:
        abend = budget.hobby_abend_tag(db, week_start)
        if abend is not None and abend in available_days:
            available_days = [abend]

    if not available_days:
        return 0

    # Distribute remaining minutes across available days
    created = 0
    session_cap = budget.sitzungslaenge(db, habit)

    # Calculate how many days we actually need (avoid spreading too thin)
    min_session = max(session_cap, 15)
    untergrenze = _mindestlaenge(session_cap)
    days_needed = max(1, ceil(remaining_minutes / min_session))
    # Use at most days_needed days, spread evenly across the week
    if days_needed < len(available_days):
        step = len(available_days) / days_needed
        selected_days = [available_days[int(i * step)] for i in range(days_needed)]
    else:
        selected_days = available_days

    per_day = remaining_minutes / len(selected_days)
    placed_minutes = 0.0

    for day in selected_days:
        day_budget = per_day
        while day_budget >= untergrenze:
            this_session = min(session_cap, int(day_budget))
            result = _place_session(
                db, habit, day, occupied, habit_minutes_per_day, week_iso,
                session_type="standard", max_minutes=this_session,
                mindest_minuten=untergrenze,
            )
            if result:
                created += 1
                actual = (_ensure_aware(result.end) - _ensure_aware(result.start)).total_seconds() / 60
                day_budget -= actual
                placed_minutes += actual
            else:
                break

    rest = remaining_minutes - placed_minutes
    for day in available_days:
        if day in selected_days:
            continue
        this_session = min(session_cap, int(rest))
        if this_session < untergrenze:
            break
        result = _place_session(
            db, habit, day, occupied, habit_minutes_per_day, week_iso,
            session_type="standard", max_minutes=this_session,
            mindest_minuten=untergrenze,
        )
        if result:
            created += 1
            rest -= (_ensure_aware(result.end) - _ensure_aware(result.start)).total_seconds() / 60

    return created


FUELL_LERNBLOCK_MINUTEN = 120   # „max. 2 h am Stueck, 30 min Pause" (budget.pause_nach)
FUELL_LERNBLOCK_STUFEN = (90, 60, 30)
FUELL_LERNEN_MAX_TAG = 240      # zusaetzlich zu festen Lernterminen des Tages


def _freie_tage_fuellen(
    db: Session,
    habits: list[Habit],
    week_start: date,
    week_iso: str,
    occupied: list[tuple[datetime, datetime]],
    habit_minutes_per_day: dict[date, float],
    learning_minutes_per_day: dict[date, float],
) -> int:
    """Urlaub, Feiertag und Wochenende bis zum Fuellgrad auffuellen.

    Laeuft NACH der normalen Wochenplanung und fuellt nur auf, was die nicht
    schon belegt hat. Reihenfolge je Tag:

    1. In einer Fokusphase mit Fuell-Gewohnheit zuerst Lernbloecke (bis 2 h,
       30 min Pause, hoechstens 4 h am Tag), auch wenn sie sonst ruht.
    2. Dann die nicht ruhenden Gewohnheiten nach Vorrang, aber nur die, die an
       dem Tag noch keine Sitzung haben, und ueber die Woche hoechstens ihr Wunsch
       noch einmal. Sonst ergaebe ein langer Urlaub fuenf Filmabende in einer
       Woche (erste Probe 09.11.: zwei Filmabende und zweimal Sport am 10.11.).

    Was dann noch frei ist, bleibt Luft (Owner-Wahl 70 %, nicht 100 %).
    """
    from backend import budget, fokus

    grad = budget.fuellgrad(db)
    if grad <= 0:
        return 0
    heute = date.today()
    nach_id = {h.id: h for h in habits}
    db.flush()
    jetzt = datetime.now(BERLIN)
    zusatz: dict[str, float] = {}
    for h in habits:
        geplant = sum(
            (_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60
            for s in db.query(HabitSession).filter(
                HabitSession.habit_id == h.id, HabitSession.week_iso == week_iso).all()
            if _zaehlt_als_geplant(s, jetzt))
        ueber = geplant - budget.ziel_minuten(db, h, week_start)
        if ueber > 0:
            zusatz[h.id] = ueber
    reihenfolge = sorted(habits, key=lambda h: (budget.vorrang(db, h), h.name))
    created = 0

    def _minuten(s: HabitSession) -> float:
        return (_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60

    for off in range(7):
        day = week_start + timedelta(days=off)
        if day < heute or _get_daytype_display(db, day) not in budget.FREIE_TAGESTYPEN:
            continue
        offen = budget.freie_minuten(db, day) * grad / 100 - habit_minutes_per_day.get(day, 0)
        tag_beginn = datetime(day.year, day.month, day.day, tzinfo=BERLIN)
        db.flush()
        schon_da = {hid for (hid,) in db.query(HabitSession.habit_id).filter(
            HabitSession.start >= tag_beginn, HabitSession.start < tag_beginn + timedelta(days=1),
            HabitSession.status != "dismissed").all()}

        lern = nach_id.get(fokus.fuell_gewohnheit(db, day) or "")
        # Schon liegende Bloecke der Fuell-Gewohnheit zaehlen gegen die 4 h.
        gelernt = 0.0 if lern is None else sum(
            (_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60
            for s in db.query(HabitSession).filter(
                HabitSession.habit_id == lern.id,
                HabitSession.start >= tag_beginn.replace(tzinfo=None),
                HabitSession.start < (tag_beginn + timedelta(days=1)).replace(tzinfo=None),
                HabitSession.status.notin_(["dismissed", "missed"])).all())
        andere = [h for h in reihenfolge if h is not lern and h.id not in schon_da]
        if budget.hobby_abend_tag(db, week_start) is not None:
            andere = [h for h in andere if budget.vorrang(db, h) != budget.VORRANG_REST]
        while True:
            gelegt = False
            if lern is not None and offen >= 30 and gelernt < FUELL_LERNEN_MAX_TAG - 29:
                block = int(min(FUELL_LERNBLOCK_MINUTEN, offen, FUELL_LERNEN_MAX_TAG - gelernt))
                s = None
                for laenge in [block] + [x for x in FUELL_LERNBLOCK_STUFEN if x < block]:
                    s = _place_session(
                        db, lern, day, occupied, habit_minutes_per_day, week_iso,
                        max_minutes=laenge, learning_minutes_per_day=learning_minutes_per_day,
                        mindest_minuten=30, dauer=laenge, trotz_fokus=True,
                    )
                    if s is not None:
                        break
                if s is None:
                    lern = None
                else:
                    gelernt += _minuten(s)
                    offen -= _minuten(s)
                    created += 1
                    gelegt = True
            while andere and offen >= 15:
                habit = andere.pop(0)
                wunsch = (habit.target_hours_per_week or 0) * 60
                laenge = budget.sitzungslaenge(db, habit)
                untergrenze = _mindestlaenge(laenge)
                rest_wunsch = wunsch - zusatz.get(habit.id, 0.0)
                dauer = int(min(laenge, offen, rest_wunsch))
                if dauer < untergrenze:
                    continue
                s = _place_session(
                    db, habit, day, occupied, habit_minutes_per_day, week_iso,
                    max_minutes=dauer, learning_minutes_per_day=learning_minutes_per_day,
                    mindest_minuten=untergrenze,
                )
                if s is None:
                    continue
                zusatz[habit.id] = zusatz.get(habit.id, 0.0) + _minuten(s)
                offen -= _minuten(s)
                created += 1
                gelegt = True
                break
            if not gelegt:
                break
    return created


def _bisherige_behalten(
    db: Session,
    habits: list[Habit],
    bisher: list[tuple[str, datetime, datetime, str]],
    occupied: list[tuple[datetime, datetime]],
    week_start: date,
    week_iso: str,
) -> int:
    """Legt die vor dem Neuplanen offenen Sitzungen wieder, soweit sie noch gelten.

    Gilt heisst: Gewohnheit aktiv und an dem Tag nicht ruhend, kein Krankheitstag,
    Beginn auf dem Raster und in der Wunschzeit, nicht kuerzer als die
    Mindestlaenge, Platz samt Pausen noch frei im Fenster des Tages, hoechstens
    eine je Gewohnheit und Tag (ausser der Fuell-Gewohnheit einer Fokusphase),
    und an Tagen ausser den freien nicht mehr, als die Woche noch braucht. Was
    durchfaellt, legen danach die Verteiler neu. `occupied` waechst mit.
    """
    from backend import budget, fokus, schlafplan

    if not bisher:
        return 0
    nach_id = {h.id: h for h in habits}
    jetzt = datetime.now(BERLIN)
    rest: dict[str, float] = {}
    extra: dict[str, float] = {}
    grad = budget.fuellgrad(db)

    def _rest(habit: Habit) -> float:
        if habit.id not in rest:
            geplant = sum(
                (_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60
                for s in db.query(HabitSession).filter(
                    HabitSession.habit_id == habit.id, HabitSession.week_iso == week_iso).all()
                if _zaehlt_als_geplant(s, jetzt))
            rest[habit.id] = budget.ziel_minuten(db, habit, week_start) - geplant
        return rest[habit.id]

    behalten = 0
    for habit_id, start, ende, typ in sorted(bisher, key=lambda x: x[1]):
        habit = nach_id.get(habit_id)
        if habit is None:
            continue
        beginn, schluss = _ensure_aware(start), _ensure_aware(ende)
        day = beginn.date()
        dauer = int(round((schluss - beginn).total_seconds() / 60))
        fuell = fokus.fuell_gewohnheit(db, day) == habit.id
        if fokus.ruht(db, habit.id, day) and not fuell:
            continue
        typ_des_tages = _get_daytype_display(db, day)
        if typ_des_tages == "krank":
            continue
        if beginn.second or beginn.microsecond or beginn.minute % RASTER_MINUTEN:
            continue
        if not _in_wunschzeit(habit, beginn):
            continue
        if dauer < _mindestlaenge(budget.sitzungslaenge(db, habit)) and not fuell:
            continue
        if not fuell and _hat_sitzung_am_tag(db, habit.id, day):
            continue
        # Bedarf der Woche; an freien Tagen darf das Auffuellen hoechstens den
        # Wunsch noch einmal obendrauf legen (wie _freie_tage_fuellen).
        zusatz = 0
        if not fuell and _rest(habit) < dauer:
            wunsch = (habit.target_hours_per_week or 0) * 60
            if (typ_des_tages in budget.FREIE_TAGESTYPEN and grad > 0
                    and extra.get(habit.id, 0) + dauer <= wunsch):
                zusatz = dauer
            else:
                continue
        w_start, w_end = budget.fenster_hhmm(db, day, ausklang=not anstrengung.darf_in_ruhige_zeit(habit))
        grenze = schlafplan.abendgrenze(db, day)
        if grenze < w_end:
            w_end = grenze
        pause = budget.pause_nach(dauer, budget.art_von_gewohnheit(habit))
        pruef = occupied
        essen = []
        if habit.category in budget.ESSEN_WEICHT_AUS:
            # Um ein Hobby gleitet das Essen (wie _hobby_vor_dem_essen): gegen die
            # Mahlzeiten wird nicht geprueft, nur dass sie danach noch passen.
            essen = [x for x in occupied if isinstance(x, budget.Mahlzeit) and x[0].date() == day]
            pruef = [x for x in occupied if not any(x is m for m in essen)]
        frei = _find_free_slots(day, w_start, w_end, pruef, dauer, pause)
        if not any(a <= beginn and schluss <= b for a, b in frei):
            continue
        if essen and not _essen_passt_um(day, w_end, pruef, essen, budget.mit_pause(beginn, schluss)):
            continue
        db.add(HabitSession(habit_id=habit.id, start=start, end=ende, status="pending",
                            week_iso=week_iso, session_type=typ or "standard"))
        occupied.append(budget.mit_pause(beginn, schluss, budget.art_von_gewohnheit(habit)))
        if zusatz:
            extra[habit.id] = extra.get(habit.id, 0) + zusatz
        elif not fuell:
            rest[habit.id] = _rest(habit) - dauer
        behalten += 1
        if essen:
            db.flush()
            occupied[:] = [x for x in occupied if not any(x is m for m in essen)]
            budget.cache_leeren(db)
            occupied.extend(x for x in budget.arbeit_belegt(db, day) if isinstance(x, budget.Mahlzeit))
    db.flush()
    return behalten


# --- Main scheduler entry point ---

def schedule_week(db: Session, week_start: date, festschreiben: bool = True) -> int:
    """Schedule habit sessions for a given week. Returns count of newly created sessions.

    Uses a clean-slate approach: deletes all pending non-pinned sessions first,
    then schedules from scratch. This prevents session accumulation from merging.

    Transaction safety: the delete+create cycle is wrapped in a savepoint so that
    a failure during session creation rolls back to the pre-delete state rather
    than leaving the week with deleted sessions and no replacements.
    """
    week_end = week_start + timedelta(days=6)
    week_iso = _week_iso_str(week_start)
    # Termine und Fokusphasen koennen sich seit dem letzten Lauf geaendert haben.
    from backend import budget, fokus, lernziele, schlafplan
    schlafplan.cache_leeren(db)
    fokus.cache_leeren(db)
    budget.cache_leeren(db)
    lernziele.cache_leeren(db)
    lernziele.pruefungsphase_sichern(db)

    habits = db.query(Habit).filter(Habit.active == True).all()
    if not habits:
        return 0
    from backend import wunschzeit_lernen
    wunschzeit_lernen.anheften(db, habits)

    # Use a savepoint so we can roll back the delete+create atomically
    # without affecting the outer transaction.
    nested = db.begin_nested()
    try:
        jetzt_wand = datetime.now(BERLIN).replace(tzinfo=None)
        neu_zu_legen = db.query(HabitSession).filter(
            HabitSession.week_iso == week_iso,
            HabitSession.status == "pending",
            HabitSession.pinned == False,
            HabitSession.start >= jetzt_wand,
        )
        bisher = [(s.habit_id, s.start, s.end, s.session_type) for s in neu_zu_legen.all()]
        deleted_count = neu_zu_legen.delete(synchronize_session=False)

        # Also clear auto-rest off-days for this week (they'll be recreated if needed)
        db.query(DailyLoad).filter(
            DailyLoad.date >= week_start,
            DailyLoad.date <= week_end,
            DailyLoad.is_off_day == True,
            DailyLoad.off_day_source == "auto_rest",
        ).update({"is_off_day": False, "off_day_source": None})
        db.flush()

        occupied = _get_occupied_slots(db, week_start, week_end)
        # Arbeit/Schule belegen, seit das Habit-Fenster der ganze Tag ist (budget.py).
        from backend import budget
        for day_offset in range(7):
            occupied.extend(budget.arbeit_belegt(db, week_start + timedelta(days=day_offset)))
        _bisherige_behalten(db, habits, bisher, occupied, week_start, week_iso)
        created = 0

        # Per-day tracking for daily cap checks (includes accepted/completed sessions)
        habit_minutes_per_day: dict[date, float] = {}
        learning_minutes_per_day: dict[date, float] = {}
        for day_offset in range(7):
            d = week_start + timedelta(days=day_offset)
            d_start = datetime(d.year, d.month, d.day, tzinfo=BERLIN)
            d_end = d_start + timedelta(days=1)
            day_sessions = (
                db.query(HabitSession)
                .filter(
                    HabitSession.start < d_end,
                    HabitSession.end > d_start,
                    HabitSession.status.notin_(["dismissed"]),
                )
                .all()
            )
            habit_minutes_per_day[d] = sum(
                (_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60
                for s in day_sessions
            )
            # Track learning minutes separately
            learning_sessions = [
                s for s in day_sessions
                if s.habit and s.habit.category == "lernen"
            ]
            learning_minutes_per_day[d] = sum(
                (_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60
                for s in learning_sessions
            )

        # Dispatch: learning habits first (smallest target first), then lesen, then sonstige.
        # Innerhalb jeder Gruppe: Habits mit gefährdetem Wochenminimum zuerst (greifen Slots
        # vor den anderen, steigen damit über normale/Pool-Todos).
        def _endangered(h: Habit) -> int:
            return 0 if weekly_minimum_endangered(db, h, week_iso) else 1

        learning_habits = sorted(
            [h for h in habits if h.category == "lernen"],
            key=lambda h: (_endangered(h), h.target_hours_per_week),
        )
        lesen_habits = sorted(
            [h for h in habits if h.category == "lesen"], key=_endangered
        )
        sonstige_habits = sorted(
            [h for h in habits if h.category == "sonstige"], key=_endangered
        )
        rest_habits = sorted(
            [h for h in habits if h.category not in {"lernen", "lesen", "sonstige"}],
            key=_endangered,
        )
        bekannt = {"lernen", "lesen", "sonstige", "sport", "hobby"}
        unbekannt = [h for h in rest_habits if h.category not in bekannt]
        if unbekannt:
            logger.warning(
                "schedule_week %s: %d Habit(s) mit nicht eigens behandelter Kategorie "
                "werden wie 'sonstige' geplant: %s",
                week_iso,
                len(unbekannt),
                ", ".join(sorted({f"{h.name} ({h.category})" for h in unbekannt})),
            )

        reihenfolge = sorted(
            learning_habits + lesen_habits + sonstige_habits + rest_habits,
            key=lambda h: (budget.vorrang(db, h), _endangered(h)),
        )
        for habit in reihenfolge:
            if habit.category == "lernen":
                created += _schedule_learning_habit(
                    db, habit, week_start, week_iso, occupied, habit_minutes_per_day,
                    learning_minutes_per_day,
                )
            else:
                created += _schedule_simple_habit(
                    db, habit, week_start, week_iso, occupied, habit_minutes_per_day,
                )

        created += _freie_tage_fuellen(
            db, reihenfolge, week_start, week_iso, occupied,
            habit_minutes_per_day, learning_minutes_per_day,
        )

        db.flush()
        nested.commit()
    except Exception:
        nested.rollback()
        logger.exception(
            "schedule_week failed for %s: savepoint rolled back, pending sessions restored",
            week_iso,
        )
        raise

    # festschreiben=False: nur flushen. Die Zeitbudget-Vorschau (routers/planung.py)
    # plant so auf Probe in einem aeusseren Savepoint und rollt danach zurueck;
    # ein commit() hier schriebe die Probe fest.
    if festschreiben:
        db.commit()
    else:
        db.flush()
    return created


def reschedule_single_session(
    db: Session,
    dismissed_session: HabitSession,
    duration_override: int | None = None,
) -> HabitSession | None:
    """Try to find a new slot for a dismissed session within the same week."""
    from backend import budget, fokus, lernziele, schlafplan
    schlafplan.cache_leeren(db)
    fokus.cache_leeren(db)
    budget.cache_leeren(db)
    lernziele.cache_leeren(db)
    habit = dismissed_session.habit
    if not habit or not habit.active:
        return None
    from backend import wunschzeit_lernen
    wunschzeit_lernen.anheften(db, [habit])

    year, week_num = dismissed_session.week_iso.split("-W")
    jan4 = date(int(year), 1, 4)
    week_start = jan4 - timedelta(days=jan4.weekday()) + timedelta(weeks=int(week_num) - 1)
    week_end = week_start + timedelta(days=6)

    today = date.today()
    search_start = max(week_start, today)

    if search_start > week_end:
        return None

    occupied = _get_occupied_slots(db, week_start, week_end)

    now = datetime.now(timezone.utc)
    day_start_berlin = datetime(today.year, today.month, today.day, tzinfo=BERLIN)
    occupied.append((day_start_berlin, now))

    from backend import budget
    session_duration = duration_override if duration_override else budget.sitzungslaenge(db, habit)

    search_days = []
    for day_offset in range((week_end - search_start).days + 1):
        search_days.append(search_start + timedelta(days=day_offset))

    # For learning habits, prefer weekend-like days and skip off-days
    if habit.category == "lernen":
        search_days = [d for d in search_days if not _is_off_day(db, d)]
        search_days.sort(
            key=lambda d: (
                0 if _get_daytype_display(db, d) in ("wochenende", "urlaub", "feiertag") else 1,
                d,
            )
        )
    elif habit.learning_mode:
        search_days.sort(
            key=lambda d: (
                0 if _get_daytype_display(db, d) in ("wochenende", "urlaub", "feiertag") else 1,
                d,
            )
        )

    from backend import schlafplan

    for day in search_days:
        day_type = _get_daytype_display(db, day)

        if day_type == "krank" or fokus.ruht(db, habit.id, day):
            continue

        # Ganze freie Zeit des Tages, Arbeit/Schule belegt (wie _place_session).
        w_start, w_end = budget.fenster_hhmm(db, day, ausklang=not anstrengung.darf_in_ruhige_zeit(habit))
        tag_belegt = occupied + budget.arbeit_belegt(db, day)

        pause = budget.pause_nach(session_duration, budget.art_von_gewohnheit(habit))
        free_slots = _find_free_slots(day, w_start, w_end, tag_belegt, session_duration, pause)
        if free_slots:
            # Tageskappe = freie Zeit des Tages (budget.py)
            daily_cap = budget.freie_minuten(db, day)
            day_start_dt = datetime(day.year, day.month, day.day, tzinfo=BERLIN)
            day_end_dt = day_start_dt + timedelta(days=1)
            current_day_sessions = (
                db.query(HabitSession)
                .filter(
                    HabitSession.start < day_end_dt,
                    HabitSession.end > day_start_dt,
                    HabitSession.status.notin_(["dismissed"]),
                )
                .all()
            )
            current_total = sum(
                (_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60
                for s in current_day_sessions
            )
            if current_total + session_duration > daily_cap:
                continue


            slot = _slot_waehlen(habit, day, free_slots, session_duration, db)
            if slot is None:
                continue
            slot_start, slot_end = slot
            session_end = slot_start + timedelta(minutes=session_duration)
            if session_end > slot_end:
                session_end = slot_end

            new_session = HabitSession(
                habit_id=habit.id,
                start=slot_start,
                end=session_end,
                status="pending",
                week_iso=dismissed_session.week_iso,
                session_type=dismissed_session.session_type if dismissed_session.session_type != "standard" else "standard",
            )
            db.add(new_session)
            db.commit()
            _merge_same_day_sessions(db, habit.id, dismissed_session.week_iso)
            db.commit()
            db.refresh(new_session)
            return new_session

    return None


# --- Reschedule week ---

def reschedule_week(db: Session, target_date: date):
    """Reschedule the week. schedule_week handles clean-slate internally."""
    week_start = _week_start_from_date(target_date)
    schedule_week(db, week_start)


# --- Learning dismiss handler ---

def dismiss_learning_session_day(
    db: Session,
    dismissed_session: HabitSession,
) -> dict:
    """Handle dismissing a learning session: marks day as off-day, dismisses all learning sessions.

    Returns info dict with off_day_activated, deferred_minutes, message.
    """
    habit = dismissed_session.habit
    session_date = _ensure_aware(dismissed_session.start).date()

    # 1. Mark day as off-day
    load = get_or_create_daily_load(db, session_date)
    load.is_off_day = True
    load.off_day_source = "dismiss"

    # 2. Dismiss all pending learning sessions on this day
    d_start = datetime(session_date.year, session_date.month, session_date.day, tzinfo=BERLIN)
    d_end = d_start + timedelta(days=1)
    day_learning_sessions = (
        db.query(HabitSession)
        .join(Habit)
        .filter(
            HabitSession.start < d_end,
            HabitSession.end > d_start,
            HabitSession.status == "pending",
            Habit.category == "lernen",
        )
        .all()
    )

    total_deferred = 0
    for s in day_learning_sessions:
        minutes = int((_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60)
        total_deferred += minutes
        s.status = "dismissed"

    # 3. Store deferred minutes
    load.deferred_minutes += total_deferred
    db.flush()

    return {
        "off_day_activated": True,
        "deferred_minutes": total_deferred,
        "message": "Ruhetag aktiviert. Die verpasste Zeit wird sanft auf die naechsten Tage verteilt.",
    }


def check_conflicts_after_event_change(db: Session, event: Event):
    """Reschedule the entire week(s) affected by the event to optimally redistribute habits."""
    evt_start = _ensure_aware(event.start)
    target_date = evt_start.date()
    reschedule_week(db, target_date)

    evt_end = _ensure_aware(event.end)
    end_date = (evt_end - timedelta(seconds=1)).date()
    if _week_start_from_date(end_date) != _week_start_from_date(target_date):
        reschedule_week(db, end_date)


# --- Tagesziel ↔ Habit-Override ---

def apply_goal_override(db: Session, goal: DailyGoal) -> int:
    """Markiere Habit-Sessions, die ein Ziel mit Zeitblock verdrängt, als 'overridden'.

    Termine bleiben unberührt (Events sind harte Blocker). Nur Sessions von Habits mit
    can_be_overridden_by_goals werden verdrängt; verdrängte Sessions verschwinden nicht,
    sondern werden markiert (overridden_by_goal_id) und die Woche neu gerechnet, damit der
    Habit anderswo neu eingeplant wird ('rescheduled'). Gibt Anzahl verdrängter Sessions.
    """
    if not goal.scheduled_start or not goal.scheduled_end:
        return 0
    if goal.status not in _ACTIVE_GOAL_STATUSES:
        return 0

    g_start = _ensure_aware(goal.scheduled_start)
    g_end = _ensure_aware(goal.scheduled_end)

    sessions = (
        db.query(HabitSession)
        .join(Habit)
        .filter(
            HabitSession.start < g_end,
            HabitSession.end > g_start,
            HabitSession.status.in_(["pending", "accepted"]),
            Habit.can_be_overridden_by_goals == True,  # noqa: E712
        )
        .all()
    )
    count = 0
    for s in sessions:
        s.status = "overridden"
        s.overridden_by_goal_id = goal.id
        count += 1
    db.flush()

    if count:
        reschedule_week(db, g_start.date())
    return count


def release_goal_block(db: Session, goal: DailyGoal) -> int:
    """Gib durch ein Ziel belegte Zeit wieder frei (z.B. bei 'Ziel aufgeben').

    Verdrängte Habit-Sessions werden wieder freigegeben und die Woche neu gerechnet, sodass
    Habits/Pool-Todos den Tag weiterplanen können. Verknüpfte Todos bleiben unberührt (offen).
    """
    overridden = (
        db.query(HabitSession)
        .filter(HabitSession.overridden_by_goal_id == goal.id)
        .all()
    )
    count = 0
    for s in overridden:
        s.overridden_by_goal_id = None
        if s.status == "overridden":
            s.status = "pending"
        count += 1
    db.flush()

    # Tag neu rechnen: Goal blockiert nicht mehr (Status meist 'abandoned'), Slots werden frei.
    target = _ensure_aware(goal.scheduled_start).date() if goal.scheduled_start else goal.date
    reschedule_week(db, target)
    return count


# --- Freie-Slot-Berechnung + Pool-Todo-Auto-Plan ---

_TODO_PRIORITY_ORDER = {"dringend": 0, "hoch": 1, "mittel": 2, "niedrig": 3}
DEFAULT_TODO_MINUTES = 30          # Annahme, wenn estimated_minutes fehlt
DAY_PLAN_WINDOW_START = "08:00"
DAY_PLAN_WINDOW_END = "22:00"


def weekly_minimum_endangered(db: Session, habit: Habit, week_iso: str) -> bool:
    """True, wenn das gesetzte Wochenminimum eines Habits noch nicht erreicht ist."""
    if not habit.weekly_minimum_hours:
        return False
    sessions = (
        db.query(HabitSession)
        .filter(
            HabitSession.habit_id == habit.id,
            HabitSession.week_iso == week_iso,
            HabitSession.status.in_(["accepted", "completed"]),
        )
        .all()
    )
    done_min = sum(
        (_ensure_aware(s.end) - _ensure_aware(s.start)).total_seconds() / 60
        for s in sessions
    )
    return done_min < habit.weekly_minimum_hours * 60


def compute_free_slots(
    db: Session,
    day: date,
    window_start: str = DAY_PLAN_WINDOW_START,
    window_end: str = DAY_PLAN_WINDOW_END,
    min_minutes: int = 15,
    vorlauf_minuten: int | None = None,
) -> list[tuple[datetime, datetime]]:
    """Freie Zeitfenster eines Tages (Events + Sessions + Goal-Blöcke + geplante Todos abgezogen)."""
    ws = datetime(day.year, day.month, day.day, tzinfo=BERLIN)
    occupied = _get_occupied_slots(db, day, day)
    # Arbeit/Schule samt Morgen davor, Heimweg, Mahlzeiten und Pausen (budget._belegt).
    occupied.extend(_budget.arbeit_belegt(db, day))

    # Vergangene Tageszeit von heute als belegt markieren.
    now = datetime.now(BERLIN)
    if day == now.date():
        occupied.append((ws, now))

    return _find_free_slots(day, window_start, window_end, occupied, min_minutes, vorlauf_minuten)


# Tagesabschnitte fuer Block-Vorschlaege: (Name, Beginn-Stunde einschliesslich).
_TAGESABSCHNITTE = (("Vormittag", 0), ("Nachmittag", 12), ("Abend", 17))
BLOCK_VORSCHLAEGE_TAGE = 7


def _abschnitt(dt: datetime) -> str:
    name = _TAGESABSCHNITTE[0][0]
    for n, ab in _TAGESABSCHNITTE:
        if dt.hour >= ab:
            name = n
    return name


def _auf_viertelstunde(dt: datetime) -> datetime:
    if dt.second or dt.microsecond:
        dt = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return dt + timedelta(minutes=(-dt.minute) % 15)


def block_vorschlaege(
    db: Session,
    dauer_min: int,
    tag: date | None = None,
    anzahl: int = 3,
) -> list[dict]:
    """Zwei bis drei Zeitvorschlaege fuer einen Block ohne Uhrzeit.

    Entscheid 2026-11-01: ohne Uhrzeit wird nichts eingetragen, sondern
    vorgeschlagen; erst das Antippen legt den Termin an. Je Tag hoechstens ein
    Vorschlag je Tagesabschnitt (Vormittag, Nachmittag, Abend), damit die
    Auswahl eine echte Wahl ist und nicht 9:00, 9:15, 9:30. Mit Datum nur
    dieser Tag, ohne ab heute bis zu sieben Tage.
    """
    if dauer_min <= 0:
        return []
    heute = datetime.now(BERLIN).date()
    tage = [tag] if tag else [heute + timedelta(days=i) for i in range(BLOCK_VORSCHLAEGE_TAGE)]
    out: list[dict] = []
    for d in tage:
        if d < heute:
            continue
        gesehen: set[str] = set()
        for frei_start, frei_ende in compute_free_slots(db, d, min_minutes=dauer_min):
            beginn = _auf_viertelstunde(frei_start)
            while beginn + timedelta(minutes=dauer_min) <= frei_ende:
                abschnitt = _abschnitt(beginn)
                if abschnitt not in gesehen:
                    gesehen.add(abschnitt)
                    ende = beginn + timedelta(minutes=dauer_min)
                    out.append({
                        "date": d.isoformat(),
                        "start_time": beginn.strftime("%H:%M"),
                        "end_time": ende.strftime("%H:%M"),
                        "abschnitt": abschnitt,
                    })
                    if len(out) >= anzahl:
                        return out
                # Naechster Abschnitt innerhalb desselben freien Fensters.
                folgende = [ab for _, ab in _TAGESABSCHNITTE if ab > beginn.hour]
                if not folgende:
                    break
                beginn = beginn.replace(hour=folgende[0], minute=0)
    return out


def _eligible_pool_todos(db: Session, day: date) -> list[Todo]:
    """Pool-Todos, die an diesem Tag eingeplant werden dürfen."""
    todos = (
        db.query(Todo)
        .filter(
            Todo.scheduling_mode == "pool",
            Todo.completed == False,  # noqa: E712
            Todo.status.notin_(["done", "cancelled"]),
        )
        .all()
    )
    eligible = []
    for t in todos:
        if t.earliest_start_date and t.earliest_start_date > day:
            continue
        if t.due_date and t.due_date < day:
            # überfällig: trotzdem einplanbar (hohe Dringlichkeit)
            pass
        eligible.append(t)

    def _key(t: Todo) -> tuple:
        return (
            _TODO_PRIORITY_ORDER.get(t.priority, 2),
            t.due_date or date.max,
            t.estimated_minutes or DEFAULT_TODO_MINUTES,
        )

    eligible.sort(key=_key)
    return eligible


# Präferenz-bewusste Slot-Bewertung für Pool-Todos. Todos tragen keinen activity_type,
# daher dient der generische Tageszeit-Score (preferences.generic_time_curve) als bester
# „wann bin ich gut drauf?"-Proxy; ohne Lern-Daten greift eine Energie-Heuristik.
_TODO_ENERGY_WEIGHT = {"hoch": 1.5, "mittel": 1.0, "niedrig": 0.6}


def _slot_pref_score(todo: Todo, start: datetime, day: date, time_curve: dict) -> float:
    """Wie gut passt dieser Slot zur Aufgabe? Höher = besser. Deterministisch, None-safe."""
    from backend.preferences import bucket_for_hour

    hour = _ensure_aware(start).astimezone(BERLIN).hour
    gf = time_curve.get(bucket_for_hour(hour))  # None ohne genug Lern-Daten für den Bucket
    weight = _TODO_ENERGY_WEIGHT.get(todo.energy_required, 1.0)
    score = 0.0
    if gf is not None:
        score += gf * weight
    else:
        # Fallback: Anspruchsvolles in den frischen Vormittag, Lockeres eher später.
        if todo.energy_required == "hoch":
            score += 1.0 if hour < 13 else -0.6
        elif todo.energy_required == "niedrig":
            score += 0.3 if hour >= 14 else 0.0
    if todo.due_date and todo.due_date <= day:  # Fristsachen zuerst am Tag
        score += 0.4
    score -= max(0, hour - 8) * 0.02  # sanfter „früher ist besser"-Tiebreak
    return score


def _slot_reason(todo: Todo, start: datetime, day: date, time_curve: dict) -> str:
    """Menschenlesbare Begründung für die Slot-Wahl (immer sichtbar: Owner-Weiche)."""
    from backend.preferences import bucket_for_hour

    hour = _ensure_aware(start).astimezone(BERLIN).hour
    bucket = bucket_for_hour(hour)
    gf = time_curve.get(bucket)
    if todo.due_date and todo.due_date < day:
        return f"überfällig, in {bucket} eingeplant"
    if todo.energy_required == "hoch":
        if gf is not None and gf >= 0.3:
            return f"anspruchsvoll → {bucket}, wo du gut drauf bist"
        return f"anspruchsvoll → in den frischen {bucket}"
    if gf is not None and gf >= 0.3:
        return f"{bucket} passt dir erfahrungsgemäß gut"
    return f"in {bucket} eingeplant"


def auto_plan_todos(
    db: Session,
    day: date,
    commit: bool = False,
    capacity: dict | None = None,
    prefer_time: bool = False,
    fremde: list | None = None,
    belegt: list[tuple[datetime, datetime]] | None = None,
) -> dict:
    """Plane Pool-Todos in freie Slots ein (Vorschlag oder verbindlich bei commit).

    Kleine Todos zuerst in kleine Slots, große brauchen längere Slots. Respektiert
    estimated_minutes, due_date, earliest_start_date. Termine/Ziele/Habits bleiben unberührt.

    **Energie-bewusst (adaptive Sekretär):** Existiert für den Tag ein `DailyCheckIn`,
    wird die Tageskapazität berücksichtigt: Todos mit zu hoher `energy_required` werden
    an geschonten Tagen übersprungen und das geplante Gesamtvolumen bei `cap_minutes`
    gedeckelt (Burnout-Schutz: bewusst Luft lassen). **Ohne Check-in** greift nichts davon
    → identisches Verhalten wie vor der Epoche (rückwärtskompatibel).
    """
    from backend.daily_energy import compute_day_capacity, energy_fits
    from backend.preferences import generic_time_curve

    if capacity is None:
        capacity = compute_day_capacity(db, day)
    # Präferenz-Kurve nur bei prefer_time laden (ein Query), sonst Alt-Verhalten unberührt.
    time_curve = generic_time_curve(db, day) if prefer_time else {}
    # Adaptive Zwänge nur mit explizitem Tagessignal (Check-in), sonst Alt-Verhalten.
    apply_adaptive = bool(capacity.get("has_checkin"))
    max_energy = capacity.get("max_task_energy", "hoch")
    cap_minutes = capacity.get("cap_minutes")

    free_slots = compute_free_slots(db, day)
    if belegt:
        free_slots = _ohne_belegtes(free_slots, belegt)
    if fremde is not None:
        commit = False
        todos = fremde
    else:
        todos = _eligible_pool_todos(db, day)

    # verbleibende Kapazität je Slot
    slots = [[s, e, int((e - s).total_seconds() / 60)] for s, e in free_slots]
    suggestions: list[dict] = []
    deferred: list[dict] = []
    schon_geplant = _schon_geplant_minuten(db, day, belegt)
    planned_minutes = 0

    for todo in todos:
        need = todo.estimated_minutes or DEFAULT_TODO_MINUTES

        # Energie-Filter: an geschonten Tagen keine kraftraubenden Aufgaben einplanen.
        if apply_adaptive and not energy_fits(todo.energy_required, max_energy):
            deferred.append({"todo_id": todo.id, "title": todo.title, "reason": "energie"})
            continue
        # Kapazitäts-Deckel: den Tag bewusst nicht randvoll planen.
        if apply_adaptive and cap_minutes is not None and schon_geplant + planned_minutes + need > cap_minutes:
            deferred.append({"todo_id": todo.id, "title": todo.title, "reason": "kapazitaet"})
            continue

        fenster = getattr(todo, "fenster", None)
        fitting = []
        for s in slots:
            beginn = _beginn_im_fenster(s[0], s[1], need, fenster, day)
            if beginn is not None:
                fitting.append((s, beginn))
        if prefer_time:
            fitting.sort(key=lambda t: (-_slot_pref_score(todo, t[1], day, time_curve), t[0][2]))
        else:
            fitting.sort(key=lambda t: t[0][2])
        if not fitting:
            continue
        candidate, start = fitting[0]
        end = start + timedelta(minutes=need)
        if start > candidate[0]:
            # Der Teil vor dem Fenster bleibt frei, abzueglich der Pause davor.
            vorn_ende = start - timedelta(minutes=_budget.pause_nach(need))
            if vorn_ende > candidate[0]:
                slots.append([candidate[0], vorn_ende, int((vorn_ende - candidate[0]).total_seconds() / 60)])
        suggestions.append({
            "todo_id": todo.id,
            "title": todo.title,
            "start": start,
            "end": end,
            "minutes": need,
            "reason": _slot_reason(todo, start, day, time_curve) if prefer_time else None,
        })
        planned_minutes += need
        # Slot kürzen, die Aufgabe bekommt ihre Pause (budget.pause_nach)
        candidate[0] = end + timedelta(minutes=_budget.pause_nach(need))
        candidate[2] = int((candidate[1] - candidate[0]).total_seconds() / 60)

        if commit:
            todo.scheduling_mode = "planned_day"
            todo.planned_date = day
            todo.scheduled_start = start
            todo.scheduled_end = end
            todo.status = "scheduled"

    if commit:
        db.commit()

    return {
        "date": day,
        "free_slots": [
            {"start": s, "end": e, "minutes": int((e - s).total_seconds() / 60)}
            for s, e in free_slots
        ],
        "suggestions": suggestions,
        "deferred": deferred,
        "planned_minutes": planned_minutes,
        "schon_geplant_minuten": schon_geplant,
        "capacity": capacity,
        "committed": commit,
    }


def _schon_geplant_minuten(
    db: Session,
    day: date,
    belegt: list[tuple[datetime, datetime]] | None = None,
) -> int:
    """Minuten des Tages, die Aufgaben schon belegen, ohne Doppelzaehlung.

    Quellen: eigene Todos mit Zeitblock, gemeldete Aufgaben aus dem Aufgaben-
    Dienst (`fremde_belegungen`) und was der Aufrufer als `belegt` mitschickt.
    Dieselbe Aufgabe steht oft in zwei Quellen, deshalb wird vereinigt.
    """
    from backend import fremde_belegungen

    anfang = datetime(day.year, day.month, day.day, tzinfo=BERLIN)
    ende = anfang + timedelta(days=1)
    stuecke = [(_ensure_aware(a), _ensure_aware(b)) for a, b in (belegt or [])]
    stuecke += [(_ensure_aware(a), _ensure_aware(b))
                for a, b in fremde_belegungen.im_zeitraum(db, anfang, ende)]
    for t in (db.query(Todo)
              .filter(Todo.scheduled_start.isnot(None), Todo.scheduled_end.isnot(None),
                      Todo.scheduled_start < ende.replace(tzinfo=None),
                      Todo.scheduled_end > anfang.replace(tzinfo=None),
                      Todo.status.notin_(["done", "cancelled"]),
                      Todo.completed == False)  # noqa: E712
              .all()):
        stuecke.append((_ensure_aware(t.scheduled_start), _ensure_aware(t.scheduled_end)))
    stuecke = sorted((max(a, anfang), min(b, ende)) for a, b in stuecke if b > anfang and a < ende)
    summe = timedelta()
    cur_a = cur_b = None
    for a, b in stuecke:
        if cur_b is None or a > cur_b:
            if cur_b is not None:
                summe += cur_b - cur_a
            cur_a, cur_b = a, b
        else:
            cur_b = max(cur_b, b)
    if cur_b is not None:
        summe += cur_b - cur_a
    return int(summe.total_seconds() // 60)


def _beginn_im_fenster(
    slot_start: datetime,
    slot_ende: datetime,
    minuten: int,
    fenster: list[tuple[str, str]] | None,
    day: date,
) -> datetime | None:
    """Frueheste Zeit im Slot, ab der `minuten` ganz in eines der Fenster passen.

    Fenster sind Berliner Wanduhrzeiten ("HH:MM") des Tages `day`. Ohne Fenster
    ist es der Slot-Beginn, sofern der Slot lang genug ist.
    """
    dauer = timedelta(minutes=minuten)
    if not fenster:
        return slot_start if slot_ende - slot_start >= dauer else None
    for von, bis in fenster:
        f_von = datetime.combine(day, time.fromisoformat(von), tzinfo=BERLIN)
        f_bis = datetime.combine(day, time.fromisoformat(bis), tzinfo=BERLIN)
        if slot_start.tzinfo is None:
            f_von, f_bis = f_von.replace(tzinfo=None), f_bis.replace(tzinfo=None)
        beginn = max(slot_start, f_von)
        if min(slot_ende, f_bis) - beginn >= dauer:
            return beginn
    return None


def _ohne_belegtes(
    slots: list[tuple[datetime, datetime]],
    belegt: list[tuple[datetime, datetime]],
    min_minutes: int = 15,
) -> list[tuple[datetime, datetime]]:
    """Zieht belegte Zeiten von freien Fenstern ab; zu kurze Reste fallen weg.

    Gebraucht fuer Aufgaben, die anderswo schon eine Zeit haben: der Kalender
    kennt sie nicht als Termin, und ohne Abzug schluege er dieselbe Stunde
    zweimal vor.
    """
    rest = list(slots)
    for b_start, b_ende in belegt:
        b_start, b_ende = _ensure_aware(b_start), _ensure_aware(b_ende)
        neu: list[tuple[datetime, datetime]] = []
        for s, e in rest:
            if b_ende <= s or b_start >= e:
                neu.append((s, e))
                continue
            if b_start > s:
                neu.append((s, b_start))
            if b_ende < e:
                neu.append((b_ende, e))
        rest = neu
    return [(s, e) for s, e in rest if (e - s).total_seconds() >= min_minutes * 60]


def list_backlog(db: Session, threshold: int = 3) -> list[dict]:
    """Offene Aufgaben, die zu oft aufgeschoben wurden (`defer_count >= threshold`): read-only.

    Basis für die UI-Warnung und den Eskalations-Nudge. Sortiert nach Aufschub-Häufigkeit.
    """
    todos = (
        db.query(Todo)
        .filter(
            Todo.completed == False,  # noqa: E712
            Todo.status.notin_(["done", "cancelled"]),
            Todo.defer_count >= threshold,
        )
        .order_by(Todo.defer_count.desc())
        .all()
    )
    return [
        {
            "todo_id": t.id,
            "title": t.title,
            "defer_count": t.defer_count or 0,
            "due_date": t.due_date.isoformat() if t.due_date else None,
        }
        for t in todos
    ]


def escalate_backlog(db: Session, day: date) -> int:
    """Automatische Verfall-Erkennung: überfällige, unerledigte Aufgaben zählen **einmal pro
    Tag** als „wieder verschoben" (`defer_count += 1`). Idempotent über `last_deferred_at`
    (mehrere Tick-Läufe am selben Tag zählen nicht doppelt). Gibt die Zahl neu Hochgezählter
    zurück. Ergänzt das manuelle `POST /api/todos/{id}/defer` um die stille-Verrottung-Erkennung.
    """
    overdue = (
        db.query(Todo)
        .filter(
            Todo.completed == False,  # noqa: E712
            Todo.status.notin_(["done", "cancelled", "scheduled"]),
            Todo.due_date.isnot(None),
            Todo.due_date < day,
        )
        .all()
    )
    # Idempotenz über den realen Kalendertag der Zählung (nicht `day`): ein Aufschlag pro Tag,
    # egal wie oft der 60s-Tick läuft, und deckt sich mit dem manuellen `/defer` (gleicher Tag).
    now_day = datetime.now(BERLIN).date()
    bumped = 0
    for t in overdue:
        last = t.last_deferred_at
        last_day = _ensure_aware(last).astimezone(BERLIN).date() if last else None
        if last_day == now_day:
            continue  # heute schon erfasst
        t.defer_count = (t.defer_count or 0) + 1
        t.last_deferred_at = datetime.now(BERLIN)
        t.defer_reason = "überfällig, nicht erledigt"
        bumped += 1
    if bumped:
        db.commit()
    return bumped
