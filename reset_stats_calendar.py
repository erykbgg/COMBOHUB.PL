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

    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        cur = await db.execute(
            "SELECT user_id, daily_norm_pct, calendar_json, last_reset_date FROM staff_stats"
        )
        rows = await cur.fetchall()

        for uid, d_pct, cal_json, last_reset in rows:
            try:
                old = json.loads(cal_json or "[]")
            except Exception:
                old = []
            cal = ["W"] * total_days
            for i in range(min(len(old), total_days)):
                if old[i] in ("G", "R", "O", "W"):
                    cal[i] = old[i]

            # Jeśli wczoraj był ten sam miesiąc i nie było jeszcze zapisu dnia wczorajszego, oceń po d_pct
            if day_idx > 0 and cal[day_idx - 1] == "W":
                if d_pct >= 100:
                    cal[day_idx - 1] = "G"
                elif d_pct > 0:
                    cal[day_idx - 1] = "O"
                else:
                    cal[day_idx - 1] = "R"

            # Dzisiejszy dzień startuje od R (0%), jeśli nic jeszcze nie nabił
            cal[day_idx] = "G" if d_pct >= 100 else ("O" if d_pct > 0 else "R")

            await db.execute(
                """UPDATE staff_stats
                   SET message_id = NULL,
                       calendar_json = ?,
                       calendar_ym = ?,
                       last_reset_date = ?
                   WHERE user_id = ?""",
                (json.dumps(cal), cur_ym, today_str, uid),
            )

        await db.commit()
    print(f"Zresetowano kalendarz dla {len(rows)} osób ({cur_ym}, dni: {total_days}, dziś: {now.day}/{total_days}).")


if __name__ == "__main__":
    asyncio.run(main())
