from zoneinfo import ZoneInfo
import aiosqlite

DB_PATH = "combohub.db"
PL_TZ = ZoneInfo("Europe/Warsaw")


async def _ensure_column(conn: aiosqlite.Connection, table: str, column: str, ddl: str) -> None:
    cur = await conn.execute(f"PRAGMA table_info({table})")
    cols = {row[1] for row in await cur.fetchall()}
    if column not in cols:
        await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH, timeout=60.0) as conn:
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.execute("PRAGMA busy_timeout=60000;")

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS guild_counters (
                guild_id INTEGER PRIMARY KEY,
                join_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS staff_stats (
                user_id INTEGER PRIMARY KEY,
                channel_id INTEGER,
                message_id INTEGER,
                daily_msgs INTEGER NOT NULL DEFAULT 0,
                daily_closed INTEGER NOT NULL DEFAULT 0,
                daily_norm_pct INTEGER NOT NULL DEFAULT 0,
                weekly_points INTEGER NOT NULL DEFAULT 0,
                calendar_json TEXT NOT NULL DEFAULT '[]',
                calendar_ym TEXT NOT NULL DEFAULT '',
                last_reset_date TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS top_board (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                message_id INTEGER,
                limit_count INTEGER NOT NULL DEFAULT 3
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                channel_id INTEGER PRIMARY KEY,
                author_id INTEGER NOT NULL,
                category_key TEXT NOT NULL,
                claimed_by INTEGER,
                closed INTEGER NOT NULL DEFAULT 0,
                closed_by INTEGER,
                close_at INTEGER,
                transcript_sent INTEGER NOT NULL DEFAULT 0
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_author ON tickets(author_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_closed_at ON tickets(closed, close_at)")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS ticket_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_ticket_messages_ch ON ticket_messages(channel_id)")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS media_applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER,
                stage_index INTEGER NOT NULL DEFAULT 0,
                claimed_by INTEGER,
                mc_nick TEXT NOT NULL,
                social_link TEXT NOT NULL,
                frequency TEXT NOT NULL,
                extra_info TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'OPEN'
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS media_changelog (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                detail TEXT NOT NULL
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS suggestions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                message_id INTEGER UNIQUE,
                author_id INTEGER NOT NULL,
                author_name TEXT NOT NULL,
                author_avatar_url TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                created_at_str TEXT NOT NULL,
                yes_count INTEGER NOT NULL DEFAULT 0,
                no_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS suggestion_votes (
                suggestion_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                vote TEXT NOT NULL,
                PRIMARY KEY (suggestion_id, user_id)
            )
        """)

        await _ensure_column(conn, "staff_stats", "calendar_ym", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "staff_stats", "last_reset_date", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "staff_stats", "is_active", "INTEGER NOT NULL DEFAULT 1")
        await _ensure_column(conn, "tickets", "closed_by", "INTEGER")
        await _ensure_column(conn, "tickets", "close_at", "INTEGER")
        await _ensure_column(conn, "tickets", "transcript_sent", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(conn, "media_applications", "message_id", "INTEGER")
        await _ensure_column(conn, "media_applications", "claimed_by", "INTEGER")
        await _ensure_column(conn, "media_applications", "extra_info", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "media_applications", "status", "TEXT NOT NULL DEFAULT 'OPEN'")
        await conn.commit()
