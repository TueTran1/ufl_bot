"""
main.py — UFL Student Assistant Bot v4

Three components run concurrently:
  1. Flask Mini App server            (daemon thread)
  2. Periodic background scraper      (daemon thread, asyncio event loop)
  3. Telegram bot long-poll loop      (main thread)

The sync_trigger bridges the sync thread's asyncio loop with the
bot's notify() method so alerts reach users immediately.
"""

import asyncio
import logging
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(__file__))

from src.config import load_settings
from src.db.database import initialize_database, set_db_path, get_user_by_chat_id, get_active_users
from src.scraper.scraper import run_for_users, set_secret_key
from src.bot.bot import Bot
from src.webapp.server import init_webapp, run_webapp


def setup_logging(level: str) -> None:
    import logging.handlers
    from pathlib import Path
    Path("logs").mkdir(exist_ok=True)
    fmt = logging.Formatter(
        "[%(asctime)s] %(levelname)-8s %(name)s — %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    ch = logging.StreamHandler(); ch.setFormatter(fmt); root.addHandler(ch)
    fh = logging.handlers.RotatingFileHandler(
        "logs/bot.log", maxBytes=10*1024*1024, backupCount=3, encoding="utf-8"
    ); fh.setFormatter(fmt); root.addHandler(fh)


def main() -> None:
    try:
        cfg = load_settings()
    except EnvironmentError as e:
        print(f"\n❌ {e}\n", file=sys.stderr)
        sys.exit(1)

    setup_logging(cfg.log_level)
    log = logging.getLogger(__name__)
    log.info("UFL Student Assistant Bot v4 starting...")

    # ── DB ──
    set_db_path(cfg.db_path)
    initialize_database()

    # ── Inject secret key into scraper module ──
    set_secret_key(cfg.secret_key)

    # ── Bot ──
    webapp_url = f"{cfg.webapp_public_url}/app"
    bot        = Bot(cfg, webapp_url=webapp_url)

    # ── Async event loop for scraper (runs in its own thread) ──
    _loop = asyncio.new_event_loop()

    def _run_loop():
        asyncio.set_event_loop(_loop)
        _loop.run_forever()

    loop_thread = threading.Thread(target=_run_loop, name="async-loop", daemon=True)
    loop_thread.start()

    # ── sync_trigger: called from bot thread, schedules scrape on the async loop ──
    def sync_trigger(chat_id: str | None = None) -> None:
        """
        If chat_id is given → sync just that user (e.g. after /login).
        If None → sync all active users (periodic tick).
        """
        if chat_id:
            user = get_user_by_chat_id(chat_id)
            users = [user] if user else []
        else:
            users = get_active_users()

        if not users:
            return

        async def _notify(cid: str, msg: str) -> None:
            bot.notify(cid, msg)

        future = asyncio.run_coroutine_threadsafe(
            run_for_users(
                users,
                check_schedule=True,
                check_grades=True,
                check_info=True,
                notify_fn=_notify,
            ),
            _loop,
        )
        # Block the calling thread until done (for the /login verification flow)
        # but use a generous timeout so we don't hang the bot poll loop
        if chat_id:
            try:
                future.result(timeout=120)
            except Exception as e:
                log.error("sync_trigger(%s) error: %s", chat_id, e)

    bot.set_sync_trigger(sync_trigger)

    # ── Periodic scheduler (every N minutes, sync all) ──
    def _scheduler() -> None:
        interval = cfg.scrape_interval * 60
        log.info("Scheduler: sync every %d min", cfg.scrape_interval)
        time.sleep(20)  # small startup delay
        while True:
            try:
                sync_trigger(chat_id=None)
            except Exception as e:
                log.exception("Scheduler error: %s", e)
            time.sleep(interval)

    threading.Thread(target=_scheduler, name="scheduler", daemon=True).start()

    # ── Morning exam reminder (07:00 AM daily) ──
    def _morning_reminder() -> None:
        """
        Every morning at 07:00 (Vietnam time), check each active student's
        saved exam schedule and fire a notification for any exam exactly 7 days away.
        """
        import json as _json
        from datetime import datetime, timezone, timedelta
        from src.scraper.scraper import find_upcoming_exams
        from src.i18n import t
        from src.db.database import get_active_users, get_user_lang

        _VN_TZ = timezone(timedelta(hours=7))

        while True:
            # Sleep until next 07:00 Vietnam time
            now    = datetime.now(tz=_VN_TZ)
            target = now.replace(hour=7, minute=0, second=0, microsecond=0)
            if target <= now:
                target = target.replace(day=target.day + 1)
            wait_secs = (target - now).total_seconds()
            log.info("Morning reminder: next run in %.0f seconds", wait_secs)
            time.sleep(wait_secs)

            log.info("Morning reminder: checking exam schedules")
            for user in get_active_users():
                try:
                    exam_raw = user.get("last_exam")
                    if not exam_raw:
                        continue
                    exam_data    = _json.loads(exam_raw)
                    upcoming     = find_upcoming_exams(exam_data, days_ahead=7)
                    lang         = get_user_lang(user["telegram_chat_id"])
                    for e in upcoming:
                        bot.notify(user["telegram_chat_id"],
                            t(lang, "notify_exam_reminder",
                              course=e.get("course_name", "N/A"),
                              date=e.get("exam_date_raw", ""),
                              time=e.get("exam_time", ""),
                              room=e.get("room", ""),
                              seat=e.get("seat_number", "")))
                        log.info("Exam 7-day reminder sent to %s: %s",
                                 user["telegram_chat_id"], e.get("course_name"))
                except Exception as e:
                    log.exception("Morning reminder error for %s: %s",
                                  user["telegram_chat_id"], e)

    threading.Thread(target=_morning_reminder, name="morning-reminder", daemon=True).start()

    # ── Mini App ──
    init_webapp(sync_trigger)
    threading.Thread(
        target=run_webapp, args=(cfg.webapp_host, cfg.webapp_port),
        name="webapp", daemon=True,
    ).start()
    log.info("Mini App on %s", webapp_url)

    # ── Graceful shutdown ──
    def _shutdown(sig, _):
        log.info("Signal %s — shutting down", sig)
        bot.stop()
        _loop.call_soon_threadsafe(_loop.stop)
        sys.exit(0)

    signal.signal(signal.SIGINT,  _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    log.info("🚀 Bot running. Ctrl+C to stop.")
    bot.run()


if __name__ == "__main__":
    main()
