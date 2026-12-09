import time

NO_MAIL = "no_mail"  # категория: не слать рассылки и напоминания

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,
    username    TEXT,
    first_name  TEXT,
    start_param TEXT,
    created_at  INTEGER NOT NULL,
    last_seen   INTEGER NOT NULL,
    blocked     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS user_categories (
    user_id   INTEGER NOT NULL,
    category  TEXT NOT NULL,
    added_at  INTEGER NOT NULL,
    PRIMARY KEY (user_id, category)
);
CREATE TABLE IF NOT EXISTS payments (
    order_id    TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    tariff      TEXT NOT NULL,
    amount      REAL NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  INTEGER NOT NULL,
    paid_at     INTEGER,
    raw         TEXT
);
CREATE INDEX IF NOT EXISTS idx_cat ON user_categories(category);
CREATE TABLE IF NOT EXISTS events (
    user_id  INTEGER NOT NULL,
    name     TEXT NOT NULL,
    ts       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events ON events(name, ts);
CREATE TABLE IF NOT EXISTS question_threads (
    chat_id     INTEGER NOT NULL,   -- where the question was forwarded (admin or support chat)
    message_id  INTEGER NOT NULL,   -- forwarded message id
    user_id     INTEGER NOT NULL,   -- who asked
    ts          INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
"""


class DB:
    def __init__(self, path: str):
        self.path = path
        self.conn: aiosqlite.Connection | None = None

    async def connect(self):
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(SCHEMA)
        # migrations for databases created by older versions
        cur = await self.conn.execute("PRAGMA table_info(payments)")
        cols = {r["name"] for r in await cur.fetchall()}
        if "reminded_at" not in cols:
            await self.conn.execute("ALTER TABLE payments ADD COLUMN reminded_at INTEGER")
        await self.conn.commit()

    async def close(self):
        if self.conn:
            await self.conn.close()

    # ---------- users ----------
    async def upsert_user(self, uid: int, username: str | None, first_name: str | None,
                          start_param: str | None = None) -> bool:
        """Returns True if the user is new."""
        now = int(time.time())
        cur = await self.conn.execute("SELECT 1 FROM users WHERE id=?", (uid,))
        exists = await cur.fetchone()
        if exists:
            await self.conn.execute(
                "UPDATE users SET username=?, first_name=?, last_seen=?, blocked=0 WHERE id=?",
                (username, first_name, now, uid))
        else:
            await self.conn.execute(
                "INSERT INTO users (id, username, first_name, start_param, created_at, last_seen)"
                " VALUES (?,?,?,?,?,?)",
                (uid, username, first_name, start_param, now, now))
        await self.conn.commit()
        return not exists

    async def get_user(self, uid: int):
        cur = await self.conn.execute("SELECT * FROM users WHERE id=?", (uid,))
        return await cur.fetchone()

    async def find_user(self, query: str):
        q = query.lstrip("@")
        if q.isdigit():
            return await self.get_user(int(q))
        cur = await self.conn.execute("SELECT * FROM users WHERE lower(username)=lower(?)", (q,))
        return await cur.fetchone()

    async def set_blocked(self, uid: int, blocked: bool = True):
        await self.conn.execute("UPDATE users SET blocked=? WHERE id=?", (int(blocked), uid))
        await self.conn.commit()

    # ---------- categories ----------
    async def categories(self, uid: int) -> set[str]:
        cur = await self.conn.execute("SELECT category FROM user_categories WHERE user_id=?", (uid,))
        return {r["category"] for r in await cur.fetchall()}

    async def add_categories(self, uid: int, cats):
        now = int(time.time())
        await self.conn.executemany(
            "INSERT OR IGNORE INTO user_categories (user_id, category, added_at) VALUES (?,?,?)",
            [(uid, c, now) for c in cats])
        await self.conn.commit()

    async def remove_categories(self, uid: int, cats):
        await self.conn.executemany(
            "DELETE FROM user_categories WHERE user_id=? AND category=?", [(uid, c) for c in cats])
        await self.conn.commit()

    async def audience(self, any_of: list[str] | None = None, none_of: list[str] | None = None) -> list[int]:
        """Active (not blocked) users filtered by categories. any_of=None → all.
        Те, кому админ отключил рассылки (/nomail), не попадают никогда."""
        sql = ("SELECT id FROM users u WHERE blocked=0 AND NOT EXISTS (SELECT 1 FROM user_categories c"
               " WHERE c.user_id=u.id AND c.category=?)")
        args: list = [NO_MAIL]
        if any_of:
            sql += f" AND EXISTS (SELECT 1 FROM user_categories c WHERE c.user_id=u.id" \
                   f" AND c.category IN ({','.join('?' * len(any_of))}))"
            args += any_of
        if none_of:
            sql += f" AND NOT EXISTS (SELECT 1 FROM user_categories c WHERE c.user_id=u.id" \
                   f" AND c.category IN ({','.join('?' * len(none_of))}))"
            args += none_of
        cur = await self.conn.execute(sql, args)
        return [r["id"] for r in await cur.fetchall()]

    # ---------- payments ----------
    async def create_payment(self, order_id: str, uid: int, tariff: str, amount: float):
        await self.conn.execute(
            "INSERT INTO payments (order_id, user_id, tariff, amount, created_at) VALUES (?,?,?,?,?)",
            (order_id, uid, tariff, amount, int(time.time())))
        await self.conn.commit()

    async def get_payment(self, order_id: str):
        cur = await self.conn.execute("SELECT * FROM payments WHERE order_id=?", (order_id,))
        return await cur.fetchone()

    async def mark_paid(self, order_id: str, raw: str) -> bool:
        """Returns True only on the first transition to 'paid' (idempotent)."""
        cur = await self.conn.execute(
            "UPDATE payments SET status='paid', paid_at=?, raw=? WHERE order_id=? AND status!='paid'",
            (int(time.time()), raw, order_id))
        await self.conn.commit()
        return cur.rowcount > 0

    # ---------- funnel events ----------
    async def log_event(self, uid: int, name: str):
        await self.conn.execute("INSERT INTO events (user_id, name, ts) VALUES (?,?,?)",
                                (uid, name, int(time.time())))
        await self.conn.commit()

    async def funnel(self, steps: list[str], since: int, exclude_users=()) -> dict[str, int]:
        """Unique users per event name since `since` (users who came in the period)."""
        ex = f" AND user_id NOT IN ({','.join('?' * len(exclude_users))})" if exclude_users else ""
        res = {}
        for name in steps:
            cur = await self.conn.execute(
                f"SELECT COUNT(DISTINCT user_id) FROM events WHERE name=? AND ts>=?{ex}",
                [name, since, *exclude_users])
            res[name] = (await cur.fetchone())[0]
        return res

    # ---------- questions ----------
    async def save_thread(self, chat_id: int, message_id: int, user_id: int):
        await self.conn.execute(
            "INSERT OR REPLACE INTO question_threads (chat_id, message_id, user_id, ts) VALUES (?,?,?,?)",
            (chat_id, message_id, user_id, int(time.time())))
        await self.conn.commit()

    async def thread_user(self, chat_id: int, message_id: int) -> int | None:
        cur = await self.conn.execute(
            "SELECT user_id FROM question_threads WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        row = await cur.fetchone()
        return row["user_id"] if row else None

    # ---------- abandoned payments ----------
    async def due_reminders(self, older_than: int, buyer_categories, skip_tariffs=()) -> list[int]:
        """Users with an unpaid order created before `older_than`, never reminded,
        not blocked, and not already buyers."""
        cats = list(buyer_categories) or ["__none__"]
        skip = list(skip_tariffs) or ["__none__"]
        cur = await self.conn.execute(f"""
            SELECT DISTINCT p.user_id FROM payments p JOIN users u ON u.id = p.user_id
            WHERE p.status='pending' AND p.created_at < ? AND u.blocked = 0
              AND p.tariff NOT IN ({','.join('?' * len(skip))})
              AND NOT EXISTS (SELECT 1 FROM payments r WHERE r.user_id = p.user_id AND r.reminded_at IS NOT NULL)
              AND NOT EXISTS (SELECT 1 FROM payments q WHERE q.user_id = p.user_id AND q.status = 'paid'
                              AND q.tariff NOT IN ({','.join('?' * len(skip))}))
              AND NOT EXISTS (SELECT 1 FROM user_categories c WHERE c.user_id = p.user_id
                              AND c.category IN ({','.join('?' * len(cats))}))""",
            [older_than, *skip, *skip, *cats])
        return [r["user_id"] for r in await cur.fetchall()]

    async def mark_reminded(self, uid: int):
        await self.conn.execute("UPDATE payments SET reminded_at=? WHERE user_id=? AND status='pending'",
                                (int(time.time()), uid))
        await self.conn.commit()

    async def paid_summary(self, since: int = 0, exclude_tariffs=()) -> tuple[int, float]:
        sql = "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM payments WHERE status='paid' AND paid_at>=?"
        args = [since]
        if exclude_tariffs:
            sql += f" AND tariff NOT IN ({','.join('?' * len(exclude_tariffs))})"
            args += list(exclude_tariffs)
        cur = await self.conn.execute(sql, args)
        n, total = await cur.fetchone()
        return n, total

    # ---------- stats / export ----------
    async def stats(self) -> dict:
        async def one(sql, *a):
            cur = await self.conn.execute(sql, a)
            return (await cur.fetchone())[0]
        day_ago = int(time.time()) - 86400
        res = {
            "users": await one("SELECT COUNT(*) FROM users"),
            "active": await one("SELECT COUNT(*) FROM users WHERE blocked=0"),
            "new_24h": await one("SELECT COUNT(*) FROM users WHERE created_at>?", day_ago),
            "paid_count": await one("SELECT COUNT(*) FROM payments WHERE status='paid'"),
            "paid_sum": await one("SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='paid'"),
        }
        cur = await self.conn.execute(
            "SELECT category, COUNT(*) n FROM user_categories GROUP BY category ORDER BY n DESC")
        res["categories"] = [(r["category"], r["n"]) for r in await cur.fetchall()]
        return res

    async def export_rows(self):
        cur = await self.conn.execute("""
            SELECT u.id, u.username, u.first_name, u.start_param, u.created_at, u.blocked,
                   COALESCE(GROUP_CONCAT(c.category, ' '), '') AS categories
            FROM users u LEFT JOIN user_categories c ON c.user_id=u.id
            GROUP BY u.id ORDER BY u.created_at""")
        return await cur.fetchall()
