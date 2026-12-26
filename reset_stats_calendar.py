import asyncio
import calendar as pycal
import datetime
import json
from zoneinfo import ZoneInfo
import aiosqlite

DB_PATH = "combohub.db"
PL_TZ = ZoneInfo("Europe/Warsaw")


def _ym_key(dt: datetime.datetime | datetime.date) -> str:
    return f"{dt.year:04d}-{dt.month:02d}"


def _normalize_calendar(cal_json: str | None, total_days: int, day_of_month: int) -> list[str]:
    try:
        raw = json.loads(cal_json or "[]")
    except Exception:
        raw = []
    if not isinstance(raw, list):
        raw = []

    cal: list[str] = []
    for i in range(total_days):
        val = raw[i] if i < len(raw) else None
        if val in ("G", "R", "O", "W"):
            cal.append(val)
        else:
            cal.append("W" if (i + 1) > day_of_month else "O")
    return cal


def _day_state_during_day(d_pct: int, current_state: str = "O") -> str:
    if d_pct >= 100 or current_state == "G":
        return "G"
    return "O"


def _day_state_at_midnight(d_pct: int, current_state: str = "O") -> str:
    if d_pct >= 100 or current_state == "G":
        return "G"
    return "R"


async def main(reset_message_ids: bool = False):
    now = datetime.datetime.now(PL_TZ)
    today_str = now.strftime("%Y-%m-%d")
    cur_ym = _ym_key(now)
    total_days = pycal.monthrange(now.year, now.month)[1]
    day_idx = max(0, min(total_days - 1, now.day - 1))

    async with aiosqlite.connect(DB_PATH, timeout=60.0) as conn:
        await conn.execute("PRAGMA busy_timeout=60000;")
        cur = await conn.execute(
            "SELECT user_id, daily_norm_pct, calendar_json, calendar_ym, last_reset_date FROM staff_stats"
        )
        rows = await cur.fetchall()

        for uid, d_pct, cal_json, cal_ym, last_reset in rows:
            month_changed = bool(cal_ym and cal_ym != cur_ym)
            if month_changed:
                cal = ["O" if i < now.day else "W" for i in range(total_days)]
            else:
                cal = _normalize_calendar(cal_json, total_days, now.day)

            day_changed = bool(last_reset and last_reset != today_str)
            if day_changed and not month_changed:
                try:
                    prev_date = datetime.date.fromisoformat(last_reset)
                    if _ym_key(prev_date) == cur_ym:
                        prev_idx = max(0, min(total_days - 1, prev_date.day - 1))
                        cal[prev_idx] = _day_state_at_midnight(d_pct, cal[prev_idx])
                except ValueError:
                    pass

            if day_changed or month_changed:
                cal[day_idx] = "O"
                await conn.execute(
                    """UPDATE staff_stats
                       SET daily_msgs = 0,
                           daily_closed = 0,
                           daily_norm_pct = 0,
                           calendar_json = ?,
                           calendar_ym = ?,
                           last_reset_date = ?
                       WHERE user_id = ?""",
                    (json.dumps(cal), cur_ym, today_str, uid),
                )
            else:
                cal[day_idx] = _day_state_during_day(d_pct, cal[day_idx])
                await conn.execute(
                    """UPDATE staff_stats
                       SET calendar_json = ?,
                           calendar_ym = ?,
                           last_reset_date = ?
                       WHERE user_id = ?""",
                    (json.dumps(cal), cur_ym, today_str, uid),
                )

            if reset_message_ids:
                await conn.execute("UPDATE staff_stats SET message_id = NULL WHERE user_id = ?", (uid,))

        await conn.commit()

    print(
        f"Zsynchronizowano kalendarz dla {len(rows)} osób "
        f"({cur_ym}, dni: {total_days}, dziś: {now.day}/{total_days})."
    )


if __name__ == "__main__":
    asyncio.run(main(reset_message_ids=False))
