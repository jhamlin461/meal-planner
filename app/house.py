"""House store: people, reminder state and flags (SQLite, created on first use)."""
import json
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

LOCK = threading.RLock()  # held across a reminder read-modify-write (the reminder loop, Home edits, Done / Snooze)


@dataclass
class Person:
    id: int
    name: str
    grocy_user_id: int
    ha_person: str
    notify_service: str


def gid(v) -> int | None:
    """A Grocy id as an int (Grocy may send "3"); None when blank or not a number."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def by_grocy_user(people: list[Person], uid) -> Person | None:
    """The person with Grocy user id `uid` (an int or Grocy's string), or None."""
    return next((p for p in people if uid is not None and p.grocy_user_id == gid(uid)), None)


@dataclass
class Reminder:
    key: str
    audience: str | None = None
    remind_at: str = "09:00"
    repeat_min: int | None = None
    snooze_until: datetime | None = None
    last_sent: datetime | None = None
    sent_to: list[str] = field(default_factory=list)
    verb: str | None = None
    sent_for: str | None = None  # the due date (ISO) the sent notifications are about


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class HouseStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS people (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, grocy_user_id INTEGER,
                    ha_person TEXT, notify_service TEXT);
                CREATE TABLE IF NOT EXISTS reminders (key TEXT PRIMARY KEY, audience TEXT, remind_at TEXT, repeat_min INTEGER,
                    snooze_until TEXT, last_sent TEXT, sent_to TEXT, verb TEXT, sent_for TEXT);
                CREATE TABLE IF NOT EXISTS flags (name TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS ai_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, month TEXT, kind TEXT,
                    model TEXT, input_tokens INTEGER, output_tokens INTEGER, cache_read INTEGER, cache_write_5m INTEGER,
                    cache_write_1h INTEGER, batch INTEGER, cost REAL);
                CREATE INDEX IF NOT EXISTS ai_usage_month ON ai_usage (month);
                CREATE TABLE IF NOT EXISTS ai_batches (id TEXT PRIMARY KEY, created TEXT, metered INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS meal_kits (id INTEGER PRIMARY KEY AUTOINCREMENT, recipe_id INTEGER,
                    product_id INTEGER, stock_id TEXT, transaction_id TEXT, amount REAL, added TEXT);
            """)
            if "sent_for" not in [c[1] for c in self._db.execute("PRAGMA table_info(reminders)")]:
                self._db.execute("ALTER TABLE reminders ADD COLUMN sent_for TEXT")  # house.db from before sent_for

    def _q(self, sql: str, *args) -> list[tuple]:
        with self._lock, self._db:
            return self._db.execute(sql, args).fetchall()

    def people(self) -> list[Person]:
        return [Person(*r) for r in self._q("SELECT id, name, grocy_user_id, ha_person, notify_service FROM people ORDER BY id")]

    def person(self, id: int) -> Person | None:
        return next((p for p in self.people() if p.id == id), None)

    def save_person(self, name: str, grocy_user_id: int, ha_person: str, notify_service: str, id: int | None = None) -> int:
        with self._lock, self._db:
            if id is None:
                return self._db.execute("INSERT INTO people (name, grocy_user_id, ha_person, notify_service) VALUES (?,?,?,?)",
                                        (name, grocy_user_id, ha_person, notify_service)).lastrowid
            self._db.execute("UPDATE people SET name=?, grocy_user_id=?, ha_person=?, notify_service=? WHERE id=?",
                             (name, grocy_user_id, ha_person, notify_service, id))
            return id

    def delete_person(self, id: int) -> None:
        self._q("DELETE FROM people WHERE id=?", id)

    def reminder(self, key: str) -> Reminder:
        rows = self._q("SELECT audience, remind_at, repeat_min, snooze_until, last_sent, sent_to, verb, sent_for "
                       "FROM reminders WHERE key=?", key)
        if not rows:
            return Reminder(key)
        a, at, rep, snz, last, sent, verb, sent_for = rows[0]
        return Reminder(key, a, at, rep, _dt(snz), _dt(last), json.loads(sent or "[]"), verb, sent_for)

    def save_reminder(self, r: Reminder) -> None:
        self._q("INSERT OR REPLACE INTO reminders (key, audience, remind_at, repeat_min, snooze_until, last_sent, sent_to, "
                "verb, sent_for) VALUES (?,?,?,?,?,?,?,?,?)", r.key, r.audience, r.remind_at, r.repeat_min,
                r.snooze_until and r.snooze_until.isoformat(), r.last_sent and r.last_sent.isoformat(),
                json.dumps(r.sent_to), r.verb, r.sent_for)

    def drop_reminder(self, key: str) -> None:
        self._q("DELETE FROM reminders WHERE key=?", key)

    def keys(self) -> list[str]:
        return [r[0] for r in self._q("SELECT key FROM reminders ORDER BY key")]

    def flag(self, name: str) -> str | None:
        rows = self._q("SELECT value FROM flags WHERE name=?", name)
        return rows[0][0] if rows else None

    def set_flag(self, name: str, value: str | None) -> None:
        if value is None:
            self._q("DELETE FROM flags WHERE name=?", name)
        else:
            self._q("INSERT OR REPLACE INTO flags VALUES (?,?)", name, value)

    # ---- meal kits: what each "Add ingredients to inventory" booking keeps for its recipe (app/inventory.py reads
    # how much of it is still in stock from Grocy's stock entries) ---------------------------------------------------
    def add_kit(self, recipe_id: int, product_id: int, transaction_id: str | None,
                entries: list[tuple[str, float]]) -> None:
        """One booking's stock entries, (Grocy stock_id, amount), kept for `recipe_id`."""
        added = datetime.now().isoformat()
        with self._lock, self._db:
            self._db.executemany("INSERT INTO meal_kits (recipe_id, product_id, stock_id, transaction_id, amount, added) "
                                 "VALUES (?,?,?,?,?,?)",
                                 [(recipe_id, product_id, sid, transaction_id, a, added) for sid, a in entries])

    def kit_items(self) -> list[dict]:
        """Every kept booking entry, oldest first."""
        cols = ("id", "recipe_id", "product_id", "stock_id", "transaction_id", "amount", "added")
        return [dict(zip(cols, r)) for r in self._q(f"SELECT {', '.join(cols)} FROM meal_kits ORDER BY id")]

    def drop_kit(self, transaction_id: str) -> None:
        """Forget a booking (its stock was undone)."""
        self._q("DELETE FROM meal_kits WHERE transaction_id=?", transaction_id)

    def clear_kits(self) -> None:
        """Forget every meal kit (app.reset: their recipes are gone)."""
        self._q("DELETE FROM meal_kits")

    # ---- the AI meter (app/ai.py prices each call) -----------------------------------------------------------------
    _USAGE = ("INSERT INTO ai_usage (at, month, kind, model, input_tokens, output_tokens, cache_read, cache_write_5m, "
              "cache_write_1h, batch, cost) VALUES (?,?,?,?,?,?,?,?,?,?,?)")

    @staticmethod
    def _usage_row(at: datetime, kind: str, model: str, tokens: dict, cost: float, batch: bool) -> tuple:
        t = [int(tokens.get(k, 0)) for k in ("input_tokens", "output_tokens", "cache_read", "cache_write_5m",
                                             "cache_write_1h")]
        return (at.isoformat(), at.strftime("%Y-%m"), kind, model, *t, int(batch), cost)

    def add_ai_usage(self, at: datetime, kind: str, model: str, tokens: dict, cost: float, batch: bool = False) -> None:
        """tokens: input_tokens, output_tokens, cache_read, cache_write_5m, cache_write_1h (missing ones are 0)."""
        self._q(self._USAGE, *self._usage_row(at, kind, model, tokens, cost, batch))

    def add_batch(self, batch_id: str) -> None:
        """A submitted Message Batch, to be metered once when it ends (even if its imports were discarded)."""
        self._q("INSERT OR IGNORE INTO ai_batches (id, created) VALUES (?,?)", batch_id, datetime.now().isoformat())

    def open_batches(self) -> list[str]:
        return [r[0] for r in self._q("SELECT id FROM ai_batches WHERE metered=0 ORDER BY created")]

    def meter_batch(self, batch_id: str, at: datetime, rows: list[tuple[str, str, dict, float]]) -> bool:
        """Record an ended batch's usage, rows of (kind, model, tokens, cost), and mark it metered, in one
        transaction; False (nothing recorded) when it was metered before."""
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO ai_batches (id, created) VALUES (?,?)", (batch_id, at.isoformat()))
            if self._db.execute("UPDATE ai_batches SET metered=1 WHERE id=? AND metered=0", (batch_id,)).rowcount == 0:
                return False
            self._db.executemany(self._USAGE, [self._usage_row(at, k, m, t, c, True) for k, m, t, c in rows])
            return True

    def ai_spent(self, month: str) -> float:
        """Dollars spent on Claude in `month` ('YYYY-MM')."""
        return self._q("SELECT COALESCE(SUM(cost), 0) FROM ai_usage WHERE month=?", month)[0][0]
