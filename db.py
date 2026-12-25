import aiosqlite

DB_PATH = "combohub.db"


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS guild_counters (
                guild_id INTEGER PRIMARY KEY,
                join_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS staff_stats (
                user_id INTEGER PRIMARY KEY,
                channel_id INTEGER,
                message_id INTEGER,
                daily_msgs INTEGER NOT NULL DEFAULT 0,
                daily_closed INTEGER NOT NULL DEFAULT 0,
                daily_norm_pct INTEGER NOT NULL DEFAULT 0,
                weekly_points INTEGER NOT NULL DEFAULT 0,
                calendar_json TEXT NOT NULL DEFAULT '[]'
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS top_board (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                message_id INTEGER,
                limit_count INTEGER NOT NULL DEFAULT 3
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                channel_id INTEGER PRIMARY KEY,
                author_id INTEGER NOT NULL,
                category_key TEXT NOT NULL,
                claimed_by INTEGER,
                closed INTEGER NOT NULL DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ticket_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        await db.execute("""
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
        await db.execute("""
            CREATE TABLE IF NOT EXISTS media_changelog (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                detail TEXT NOT NULL
            )
        """)
        await db.commit()
