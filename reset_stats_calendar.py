import asyncio
import calendar as pycal
import datetime
import json
from zoneinfo import ZoneInfo
import aiosqlite

DB_PATH = "combohub.db"
PL_TZ = ZoneInfo("Europe/Warsaw")


async def reset_calendar_to_current_month() -> None:
    now = datetime.datetime.now(PL_TZ)
    total_days = pycal.monthrange(now.year, now.month)[1]
    cur_ym = f"{now.year:04d}-{now.month:02d}"
    today_str = now.strftime("%Y-%m-%d")

    async with aiosqlite.connect(DB_PATH, timeout=60.0) as conn:
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.execute("PRAGMA busy_timeout=60000;")

        cur = await conn.execute("SELECT user_id, daily_norm_pct, calendar_json, calendar_ym FROM staff_stats")
        rows = await cur.fetchall()
        for user_id, d_pct, cal_json, cal_ym in rows:
            if cal_ym == cur_ym and cal_json:
                try:
                    raw = json.loads(cal_json)
                    cal = [c if c in {"G", "R", "O", "W"} else "W" for c in raw[:total_days]]
                except Exception:
                    cal = ["W"] * total_days
                while len(cal) < total_days:
                    cal.append("W")
            else:
                cal = ["W"] * total_days
            cal[now.day - 1] = "G" if (d_pct or 0) >= 100 else "O"
            await conn.execute(
                "UPDATE staff_stats SET calendar_json = ?, calendar_ym = ?, last_reset_date = ? WHERE user_id = ?",
                (json.dumps(cal), cur_ym, today_str, user_id),
            )
        await conn.commit()
    print(f"[OK] Zaktualizowano kalendarz dla {len(rows)} osób na {cur_ym} ({total_days} dni).")


if __name__ == "__main__":
    asyncio.run(reset_calendar_to_current_month())
