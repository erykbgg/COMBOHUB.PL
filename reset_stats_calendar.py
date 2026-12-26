import asyncio
import calendar as pycal
import datetime
import json
from zoneinfo import ZoneInfo
import aiosqlite

DB_PATH = "combohub.db"
PL_TZ = ZoneInfo("Europe/Warsaw")


async def main():
    now = datetime.datetime.now(PL_TZ)
    today_str = now.strftime("%Y-%m-%d")
    cur_ym = f"{now.year:04d}-{now.month:02d}"
    total_days = pycal.monthrange(now.year, now.month)[1]
    day_idx = max(0, min(total_days - 1, now.day - 1))

    async with aiosqlite.connect(DB_PATH, timeout=60.0) as conn:
        await conn.execute("PRAGMA busy_timeout=60000;")
        cur = await conn.execute(
            "SELECT user_id, daily_norm_pct, calendar_json, calendar_ym, last_reset_date FROM staff_stats"
        )
        rows = await cur.fetchall()

        for uid, d_pct, cal_json, cal_ym, last_reset in rows:
            try:
                old = json.loads(cal_json or "[]")
            except Exception:
                old = []

            cal = ["W"] * total_days
            if not cal_ym or cal_ym == cur_ym:
                for i in range(min(len(old), total_days)):
                    if old[i] in ("G", "R", "O", "W"):
                        cal[i] = old[i]

            if last_reset and last_reset != today_str and (not cal_ym or cal_ym == cur_ym):
                try:
                    prev_date = datetime.date.fromisoformat(last_reset)
                    if f"{prev_date.year:04d}-{prev_date.month:02d}" == cur_ym:
                        prev_idx = max(0, min(total_days - 1, prev_date.day - 1))
                        if cal[prev_idx] == "W":
                            cal[prev_idx] = "G" if d_pct >= 100 else ("O" if d_pct > 0 else "R")
                except ValueError:
                    pass

            if d_pct >= 100:
                cal[day_idx] = "G"
            elif d_pct > 0 and cal[day_idx] != "G":
                cal[day_idx] = "O"
            elif cal[day_idx] == "W":
                cal[day_idx] = "R"

            await conn.execute(
                """UPDATE staff_stats
                   SET message_id = NULL,
                       calendar_json = ?,
                       calendar_ym = ?,
                       last_reset_date = ?
                   WHERE user_id = ?""",
                (json.dumps(cal), cur_ym, today_str, uid),
            )

        await conn.commit()
    print(f"Zsynchronizowano kalendarz dla {len(rows)} osób ({cur_ym}, dni: {total_days}, dziś: {now.day}/{total_days}).")


if __name__ == "__main__":
    asyncio.run(main())
