"""
src/bot/bot.py

Full i18n Telegram bot.
Every user-visible string goes through t(lang, key).
Language detected from Telegram client on first /start,
persisted to DB, applied to all commands, callbacks, and notifications.
"""

import json
import logging
import re
import secrets
import threading
import time

import requests

from src.config import Settings
from src.db.database import (
    delete_user_by_chat_id, get_onboarding_token, get_user_by_chat_id,
    get_user_lang, save_onboarding_token, save_webapp_session,
    set_user_lang, upsert_user,
)
from src.utils.crypto import encrypt_password
from src.ai.gemini import ask as ai_ask
from src.i18n import t, LANGUAGES, detect_from_telegram, get_lang_info, SUPPORTED

log = logging.getLogger(__name__)
_TG          = "https://api.telegram.org/bot{token}/{method}"
POLL_TIMEOUT = 30


class TG:
    def __init__(self, token: str):
        self._token   = token
        self._session = requests.Session()

    def _url(self, m: str) -> str:
        return _TG.format(token=self._token, method=m)

    def call(self, method: str, **kw) -> dict:
        r = self._session.post(self._url(method), json=kw, timeout=35)
        r.raise_for_status()
        d = r.json()
        if not d.get("ok"):
            raise RuntimeError(f"TG [{method}]: {d.get('description')}")
        return d.get("result", {})

    def send(self, chat_id: str, text: str, parse_mode: str = "HTML",
             reply_markup: dict = None, **kw) -> dict:
        p = dict(chat_id=chat_id, text=text, parse_mode=parse_mode,
                 disable_web_page_preview=True, **kw)
        if reply_markup:
            p["reply_markup"] = reply_markup
        try:
            return self.call("sendMessage", **p)
        except Exception as e:
            if "parse" in str(e).lower():
                plain = re.sub(r"<[^>]+>|[*_`\[\]]", "", text)
                try:
                    return self.call("sendMessage", chat_id=chat_id, text=plain)
                except Exception as e2:
                    log.error("send fallback failed %s: %s", chat_id, e2)
            else:
                log.error("send failed %s: %s", chat_id, e)
        return {}

    def edit(self, chat_id: str, msg_id: int, text: str,
             parse_mode: str = "HTML", reply_markup: dict = None) -> None:
        p = dict(chat_id=chat_id, message_id=msg_id, text=text,
                 parse_mode=parse_mode, disable_web_page_preview=True)
        if reply_markup:
            p["reply_markup"] = reply_markup
        try:
            self.call("editMessageText", **p)
        except Exception as e:
            if "not modified" not in str(e).lower():
                log.error("edit failed: %s", e)

    def answer_cb(self, cb_id: str, text: str = "", alert: bool = False) -> None:
        try:
            self.call("answerCallbackQuery", callback_query_id=cb_id,
                      text=text, show_alert=alert)
        except Exception:
            pass

    def delete(self, chat_id: str, msg_id: int) -> None:
        try:
            self.call("deleteMessage", chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass

    def typing(self, chat_id: str) -> None:
        try:
            self.call("sendChatAction", chat_id=chat_id, action="typing")
        except Exception:
            pass

    def get_updates(self, offset: int) -> list[dict]:
        try:
            return self.call("getUpdates", offset=offset, timeout=POLL_TIMEOUT,
                             allowed_updates=["message", "callback_query", "my_chat_member"])
        except requests.Timeout:
            return []
        except Exception as e:
            log.warning("getUpdates: %s", e)
            return []

    def set_commands(self, commands: list[dict], lang_code: str = "") -> None:
        try:
            kw = {"commands": commands}
            if lang_code:
                kw["language_code"] = lang_code
            self.call("setMyCommands", **kw)
        except Exception as e:
            log.warning("setMyCommands(%s): %s", lang_code, e)


# ── Keyboard builders ──────────────────────────────────────────────────────────

def _inline(rows: list[list[tuple]]) -> dict:
    kb = []
    for row in rows:
        btns = []
        for item in row:
            if len(item) == 3 and item[2] == "webapp":
                btns.append({"text": item[0], "web_app": {"url": item[1]}})
            elif len(item) == 3 and item[2] == "url":
                btns.append({"text": item[0], "url": item[1]})
            else:
                btns.append({"text": item[0], "callback_data": item[1]})
        kb.append(btns)
    return {"inline_keyboard": kb}


def _lang_picker_kb(current_lang: str) -> dict:
    rows = []
    for lng in LANGUAGES:
        code  = lng["code"]
        label = f"{lng['flag']} {lng['name']}"
        if code == current_lang:
            label = f"✅ {label}"
        rows.append([(label, f"lang_set_{code}")])
    rows.append([("❌ Cancel", "lang_cancel")])
    return _inline(rows)


def _grade_main_kb(grade_data: dict, webapp_url: str, lang: str) -> dict:
    active = (grade_data or {}).get("filters", {}).get("active", {})
    filter_label = (
        f"📅 {active.get('year','')} — {active.get('semester','')}".strip(" —")
        if active.get("year") or active.get("semester")
        else t(lang, "btn_filter")
    )
    rows = [
        [(t(lang, "btn_overall"),  "grade_overall")],
        [(t(lang, "btn_passed"),   "grade_passed"),
         (t(lang, "btn_pending"),  "grade_pending")],
        [(t(lang, "btn_certs"),    "grade_certs"),
         (t(lang, "btn_training"), "grade_training")],
        [(t(lang, "btn_exams"),    "grade_exams"),
         (filter_label,            "grade_filter_menu")],
    ]
    if webapp_url:
        rows.append([(t(lang, "btn_miniapp"), webapp_url, "webapp")])
    return _inline(rows)


def _back_kb(lang: str) -> dict:
    return _inline([[( t(lang, "btn_back"), "grade_menu")]])


# ── Bot ────────────────────────────────────────────────────────────────────────

class Bot:
    def __init__(self, settings: Settings, webapp_url: str = ""):
        self._cfg          = settings
        self._tg           = TG(settings.telegram_token)
        self._webapp_url   = webapp_url
        self._running      = False
        self._sync_trigger = None

    def set_sync_trigger(self, fn) -> None:
        self._sync_trigger = fn

    def _lang(self, chat_id: str) -> str:
        return get_user_lang(chat_id)

    def notify(self, chat_id: str, text: str) -> None:
        """Raw text notify — used by scraper for already-localised strings."""
        self._tg.send(chat_id, text)

    def notify_t(self, chat_id: str, key: str, **kwargs) -> None:
        """Localised notify — translates key into user's language before sending."""
        lang = self._lang(chat_id)
        self._tg.send(chat_id, t(lang, key, **kwargs))

    # ── /start ────────────────────────────────────────────────────────────────

    def _on_start(self, chat_id: str, msg: dict) -> None:
        tg_lang  = (msg.get("from") or {}).get("language_code", "")
        detected = detect_from_telegram(tg_lang)
        stored   = get_user_lang(chat_id)
        # Respect stored pref; only auto-detect on very first visit (stored == default 'vi')
        lang = stored if (stored != "vi" or not tg_lang) else detected
        set_user_lang(chat_id, lang)

        user = get_user_by_chat_id(chat_id)
        if not user:
            self._tg.send(chat_id, t(lang, "start_welcome"),
                          reply_markup=_lang_picker_kb(lang))
        else:
            token = get_onboarding_token(chat_id) or secrets.token_urlsafe(16)
            save_onboarding_token(chat_id, token)
            session_tok = secrets.token_urlsafe(16)
            save_webapp_session(session_tok, chat_id)
            miniapp_btn = _inline([[
                (t(lang, "btn_miniapp"),
                 f"{self._webapp_url}?token={session_tok}", "webapp")
            ]]) if self._webapp_url else None
            self._tg.send(chat_id, t(lang, "start_returning", token=token),
                          reply_markup=miniapp_btn)

    # ── /help ─────────────────────────────────────────────────────────────────

    def _on_help(self, chat_id: str, _msg: dict) -> None:
        lang = self._lang(chat_id)
        self._tg.send(chat_id, f"{t(lang,'help_title')}\n\n{t(lang,'help_body')}")

    # ── /login ────────────────────────────────────────────────────────────────

    def _on_login(self, chat_id: str, msg: dict) -> None:
        lang = self._lang(chat_id)
        self._tg.delete(chat_id, msg["message_id"])
        parts = (msg.get("text") or "").split(maxsplit=2)
        if len(parts) != 3:
            self._tg.send(chat_id, t(lang, "login_prompt"))
            return
        _, student_id, password = parts
        try:
            enc = encrypt_password(password, self._cfg.secret_key)
            upsert_user(chat_id, student_id, enc)
        except Exception:
            log.exception("upsert_user failed for %s", chat_id)
            self._tg.send(chat_id, t(lang, "login_failed"))
            return
        self._tg.send(chat_id, t(lang, "login_verifying"))
        if self._sync_trigger:
            threading.Thread(target=self._sync_trigger, args=(chat_id,), daemon=True).start()

    # ── /logout ───────────────────────────────────────────────────────────────

    def _on_logout(self, chat_id: str, _msg: dict) -> None:
        lang = self._lang(chat_id)
        delete_user_by_chat_id(chat_id)
        self._tg.send(chat_id, t(lang, "logout_done"))

    # ── /info ─────────────────────────────────────────────────────────────────

    def _on_info(self, chat_id: str, msg: dict) -> None:
        lang = self._lang(chat_id)
        user = get_user_by_chat_id(chat_id)
        if not user or not user.get("last_info"):
            self._tg.send(chat_id, t(lang, "info_no_data"))
            return
        args = (msg.get("text") or "").split()
        mode = args[1].lower() if len(args) > 1 else "all"
        filtered = []
        for line in user["last_info"].splitlines():
            if ":" not in line:
                continue
            val = line.split(":", 1)[1].strip()
            has_val = bool(val and val.lower() not in ("none", ""))
            if mode == "value" and has_val:   filtered.append(line)
            elif mode == "empty" and not has_val: filtered.append(line)
            elif mode == "all":               filtered.append(line)
        if not filtered:
            self._tg.send(chat_id, t(lang, "info_no_match", mode=mode))
            return
        self._tg.send(chat_id, t(lang,"info_title",mode=mode)+"\n\n"+"\n".join(filtered))

    # ── /grade ────────────────────────────────────────────────────────────────

    def _on_grade(self, chat_id: str, _msg: dict) -> None:
        lang = self._lang(chat_id)
        user = get_user_by_chat_id(chat_id)
        if not user or not user.get("last_grades"):
            self._tg.send(chat_id, t(lang, "grade_no_data"))
            return
        try:
            grade_data = json.loads(user["last_grades"])
        except json.JSONDecodeError:
            grade_data = {}
        active = grade_data.get("filters", {}).get("active", {})
        filter_note = (
            f"\n📍 <i>{active.get('year','')} — {active.get('semester','')}</i>"
            if active.get("year") or active.get("semester") else ""
        )
        session_tok = secrets.token_urlsafe(16)
        save_webapp_session(session_tok, chat_id)
        miniapp_url = f"{self._webapp_url}?token={session_tok}" if self._webapp_url else ""
        self._tg.send(chat_id,
            t(lang, "grade_menu_title", filter_note=filter_note),
            reply_markup=_grade_main_kb(grade_data, miniapp_url, lang),
        )

    # ── /sync ─────────────────────────────────────────────────────────────────

    def _on_sync(self, chat_id: str, _msg: dict) -> None:
        lang = self._lang(chat_id)
        if not get_user_by_chat_id(chat_id):
            self._tg.send(chat_id, t(lang, "not_logged_in"))
            return
        self._tg.send(chat_id, t(lang, "sync_started"))
        if self._sync_trigger:
            threading.Thread(target=self._sync_trigger, args=(chat_id,), daemon=True).start()

    # ── /language ─────────────────────────────────────────────────────────────

    def _on_language(self, chat_id: str, _msg: dict) -> None:
        lang = self._lang(chat_id)
        info = get_lang_info(lang)
        self._tg.send(chat_id,
            t(lang, "lang_screen_title",
              current_flag=info["lang_flag"],
              current_name=info["lang_name"]),
            reply_markup=_lang_picker_kb(lang),
        )

    # ── Language callbacks ─────────────────────────────────────────────────────

    def _on_lang_callback(self, call: dict) -> None:
        chat_id = str(call["from"]["id"])
        msg_id  = call["message"]["message_id"]
        self._tg.answer_cb(call["id"])
        data    = call.get("data", "")

        if data == "lang_cancel":
            lang = self._lang(chat_id)
            info = get_lang_info(lang)
            self._tg.edit(chat_id, msg_id,
                t(lang,"lang_screen_title",
                  current_flag=info["lang_flag"], current_name=info["lang_name"]),
                reply_markup=_lang_picker_kb(lang))
            return

        if data == "lang_reopen":
            lang = self._lang(chat_id)
            info = get_lang_info(lang)
            self._tg.edit(chat_id, msg_id,
                t(lang,"lang_screen_title",
                  current_flag=info["lang_flag"], current_name=info["lang_name"]),
                reply_markup=_lang_picker_kb(lang))
            return

        new_lang = data.replace("lang_set_", "")
        if new_lang not in SUPPORTED:
            return

        old_lang = self._lang(chat_id)
        # Step 1: show "updating..." text immediately
        self._tg.edit(chat_id, msg_id, t(old_lang, "lang_updating"))

        def _finish():
            time.sleep(0.4)
            set_user_lang(chat_id, new_lang)
            # Step 2: show confirmation in new language
            self._tg.edit(chat_id, msg_id, t(new_lang, "lang_updated"),
                reply_markup=_inline([[
                    (f"🌍 {t(new_lang,'btn_language')}", "lang_reopen")
                ]]))
            # If brand-new user (no account), continue the start flow
            if not get_user_by_chat_id(chat_id):
                time.sleep(0.5)
                token = get_onboarding_token(chat_id) or secrets.token_urlsafe(16)
                save_onboarding_token(chat_id, token)
                self._tg.send(chat_id, t(new_lang, "start_returning", token=token))
            # Register commands in new language
            self._register_commands_for_lang(new_lang)

        threading.Thread(target=_finish, daemon=True).start()

    # ── Grade callbacks ────────────────────────────────────────────────────────

    def _on_grade_callback(self, call: dict) -> None:
        chat_id = str(call["from"]["id"])
        msg_id  = call["message"]["message_id"]
        cb_id   = call["id"]
        data    = call.get("data", "")
        lang    = self._lang(chat_id)

        user = get_user_by_chat_id(chat_id)
        if not user or not user.get("last_grades"):
            self._tg.answer_cb(cb_id, t(lang,"grade_data_unavailable"), alert=True)
            return
        try:
            grade_data = json.loads(user["last_grades"])
        except json.JSONDecodeError:
            self._tg.answer_cb(cb_id, t(lang,"grade_data_stale"), alert=True)
            return

        self._tg.answer_cb(cb_id)

        if data == "grade_menu":
            active = grade_data.get("filters",{}).get("active",{})
            filter_note = (
                f"\n📍 <i>{active.get('year','')} — {active.get('semester','')}</i>"
                if active.get("year") or active.get("semester") else ""
            )
            session_tok = secrets.token_urlsafe(16)
            save_webapp_session(session_tok, chat_id)
            miniapp_url = f"{self._webapp_url}?token={session_tok}" if self._webapp_url else ""
            self._tg.edit(chat_id, msg_id,
                t(lang,"grade_menu_title", filter_note=filter_note),
                reply_markup=_grade_main_kb(grade_data, miniapp_url, lang))
            return

        if data == "grade_filter_menu":
            semesters = grade_data.get("filters",{}).get("semesters",[])
            rows  = [[(f"📖 {s}", "grade_ignore")] for s in semesters[-5:]]
            rows += [
                [(t(lang,"btn_refresh"), "grade_sync_now")],
                [(t(lang,"btn_back"),    "grade_menu")],
            ]
            self._tg.edit(chat_id, msg_id,
                f"{t(lang,'grade_filter_title')}\n\n{t(lang,'grade_filter_sub')}",
                reply_markup=_inline(rows))
            return

        if data == "grade_sync_now":
            self._tg.answer_cb(cb_id, t(lang,"sync_refresh_requested"), alert=True)
            if self._sync_trigger:
                threading.Thread(target=self._sync_trigger,args=(chat_id,),daemon=True).start()
            return

        if data == "grade_ignore":
            self._tg.answer_cb(cb_id, t(lang,"grade_semester_wip"), alert=True)
            return

        text = ""
        if data == "grade_overall":
            info = grade_data.get("overall_info",{})
            text = f"{t(lang,'grade_overall_title')}\n\n"
            text += ("\n".join(f"• <b>{k}:</b> {v}" for k,v in info.items())
                     if info else t(lang,"grade_overall_empty"))

        elif data == "grade_passed":
            # Prefer rich new schema, fall back to legacy
            courses = grade_data.get("completed_grades") or []
            passed  = [c for c in courses if c.get("gpa_4") is not None or c.get("letter_grade")]
            if passed:
                text = t(lang, "grade_passed_title", count=len(passed)) + "\n\n"
                for c in passed:
                    name    = c.get("course_name", "N/A")
                    overall = c.get("overall_10")
                    letter  = c.get("letter_grade") or ""
                    gpa4    = c.get("gpa_4")
                    score_str = f"{overall}" if overall is not None else (str(gpa4) if gpa4 is not None else "")
                    badge   = f" (<code>{letter}</code>)" if letter else ""
                    text   += f"• <b>{name}</b>{' — ' + score_str if score_str else ''}{badge}\n"
            else:
                # legacy fallback
                legacy = [s for s in grade_data.get("learned_subjects", []) if s.get("grade") is not None]
                text   = t(lang, "grade_passed_title", count=len(legacy)) + "\n\n"
                text  += ("\n".join(
                    f"• {s.get('subject','N/A')}: <code>{s.get('grade','')}</code>"
                    for s in legacy) if legacy else t(lang, "grade_passed_empty"))

        elif data == "grade_pending":
            courses = grade_data.get("completed_grades") or []
            pending = [c for c in courses if c.get("gpa_4") is None and not c.get("letter_grade")]
            if pending:
                text = t(lang, "grade_pending_title", count=len(pending)) + "\n\n"
                for c in pending:
                    comp = c.get("components", {})
                    parts = []
                    if comp.get("tp1") is not None: parts.append(f"TP1: {comp['tp1']}")
                    if comp.get("tp2") is not None: parts.append(f"TP2: {comp['tp2']}")
                    tp_str = f" <i>({', '.join(parts)})</i>" if parts else ""
                    text += f"• {c.get('course_name','N/A')}{tp_str}\n"
            else:
                legacy = [s for s in grade_data.get("learned_subjects", []) if s.get("grade") is None]
                text   = t(lang, "grade_pending_title", count=len(legacy)) + "\n\n"
                text  += ("\n".join(
                    f"• {s.get('subject','N/A')}"
                    for s in legacy) if legacy else t(lang, "grade_pending_empty"))

        elif data == "grade_certs":
            # Prefer structured certifications, fall back to legacy certificates
            certs = grade_data.get("certifications") or grade_data.get("certificates") or []
            text  = f"{t(lang,'grade_certs_title')}\n\n"
            if certs:
                for c in certs:
                    done   = c.get("is_completed") or c.get("completed") or False
                    icon   = "✅" if done else "❌"
                    name   = c.get("cert_name") or c.get("name", "N/A")
                    code   = c.get("cert_code") or c.get("code", "")
                    rating = c.get("rating") or ""
                    rat_str = f" — <i>{rating}</i>" if rating else ""
                    text  += f"{icon} <b>{name}</b> (<code>{code}</code>){rat_str}\n"
            else:
                text += t(lang, "grade_certs_empty")

        elif data == "grade_training":
            tp = grade_data.get("training_points") or {}
            records  = tp.get("yearly_records", [])
            summary  = tp.get("program_summary", {})
            text     = f"{t(lang,'training_title')}\n\n"

            if not records and summary.get("total_score") is None:
                text += t(lang, "training_no_data")
            else:
                yr_hdr   = t(lang, "training_year")
                sem1_hdr = t(lang, "training_sem1")
                sem2_hdr = t(lang, "training_sem2")
                tot_hdr  = t(lang, "training_total")
                ev_hdr   = t(lang, "training_eval")

                for rec in records:
                    year    = rec.get("academic_year", "N/A")
                    s1      = rec.get("semester_1")
                    s2      = rec.get("semester_2")
                    tot     = rec.get("total")
                    ev      = rec.get("evaluation") or "–"
                    s1_str  = str(s1)  if s1  is not None else "–"
                    s2_str  = str(s2)  if s2  is not None else "–"
                    tot_str = str(tot) if tot is not None else "–"
                    text += (f"📅 <b>{year}</b>\n"
                             f"  {sem1_hdr}: <code>{s1_str}</code> | "
                             f"{sem2_hdr}: <code>{s2_str}</code>\n"
                             f"  {tot_hdr}: <b>{tot_str}</b> | {ev_hdr}: <i>{ev}</i>\n\n")

                p_tot = summary.get("total_score")
                p_ev  = summary.get("final_evaluation") or "–"
                text += (f"🏆 <b>{t(lang,'training_program_total')}:</b> "
                         f"<code>{p_tot if p_tot is not None else '–'}</code>\n"
                         f"🎖 <b>{t(lang,'training_program_eval')}:</b> <i>{p_ev}</i>")

        elif data == "grade_exams":
            from src.scraper.scraper import _days_until_exam
            exam_raw = user.get("last_exam") if user else None
            exam_data: dict = {}
            if exam_raw:
                try:
                    import json as _j
                    exam_data = _j.loads(exam_raw)
                except Exception:
                    pass

            exams = exam_data.get("exam_schedule", [])
            meta  = exam_data.get("meta", {})
            text  = f"{t(lang,'exam_title')}\n\n"

            if not exams:
                text += t(lang, "exam_no_data")
            else:
                # Sort by exam date, filter out past exams
                upcoming = []
                for e in exams:
                    days = _days_until_exam(e.get("exam_iso", ""))
                    if days is not None and days >= 0:
                        upcoming.append((days, e))
                upcoming.sort(key=lambda x: x[0])

                if not upcoming:
                    text += t(lang, "exam_no_data")
                else:
                    text += t(lang, "exam_upcoming", count=len(upcoming)) + "\n\n"
                    for days, e in upcoming:
                        if days == 0:
                            urgency = t(lang, "exam_today")
                        elif days == 1:
                            urgency = t(lang, "exam_tomorrow")
                        elif days == 7:
                            urgency = t(lang, "exam_week")
                        else:
                            urgency = t(lang, "exam_days_label", days=days)

                        text += (
                            f"📚 <b>{e.get('course_name','N/A')}</b> {urgency}\n"
                            f"📅 {e.get('exam_date_raw','')} {e.get('exam_time','')}"
                            f" | 📍 {e.get('room','')}"
                            f" | 🔢 {e.get('seat_number','')}\n"
                            f"📝 {e.get('format','')}\n\n"
                        )

                if meta.get("combinations_checked"):
                    text += f"\n<i>{t(lang,'exam_meta', total=meta['combinations_checked'], skipped=meta.get('empty_combinations_skipped',0))}</i>"

        if text:
            if len(text) > 4000:
                text = text[:3950] + t(lang,"grade_truncated")
            self._tg.edit(chat_id, msg_id, text, reply_markup=_back_kb(lang))

    # ── AI free text ──────────────────────────────────────────────────────────

    def _on_ai(self, chat_id: str, text: str) -> None:
        lang = self._lang(chat_id)
        user = get_user_by_chat_id(chat_id)
        if not user:
            return
        if not self._cfg.gemini_api_key:
            self._tg.send(chat_id, t(lang,"ai_disabled"))
            return
        if not user.get("last_grades") and not user.get("last_info"):
            self._tg.send(chat_id, t(lang,"ai_no_data"))
            return
        self._tg.typing(chat_id)

        def _do():
            reply = ai_ask(text, user, self._cfg.gemini_api_key, lang=lang)
            html  = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", reply)
            html  = re.sub(r"\*(.+?)\*",     r"<i>\1</i>", html)
            html  = re.sub(r"`(.+?)`",       r"<code>\1</code>", html)
            self._tg.send(chat_id, html)

        threading.Thread(target=_do, daemon=True).start()

    # ── my_chat_member ────────────────────────────────────────────────────────

    def _on_chat_member(self, upd: dict) -> None:
        if upd.get("new_chat_member",{}).get("status") == "kicked":
            chat_id = str(upd["chat"]["id"])
            delete_user_by_chat_id(chat_id)

    # ── Commands registration ─────────────────────────────────────────────────

    def _register_commands_for_lang(self, lang: str) -> None:
        self._tg.set_commands([
            {"command": "start",    "description": t(lang,"cmd_start")},
            {"command": "login",    "description": t(lang,"cmd_login")},
            {"command": "grade",    "description": t(lang,"cmd_grade")},
            {"command": "info",     "description": t(lang,"cmd_info")},
            {"command": "sync",     "description": t(lang,"cmd_sync")},
            {"command": "language", "description": t(lang,"cmd_language")},
            {"command": "logout",   "description": t(lang,"cmd_logout")},
            {"command": "help",     "description": t(lang,"cmd_help")},
        ], lang_code=lang)

    def _register_all_commands(self) -> None:
        for lang in SUPPORTED:
            self._register_commands_for_lang(lang)

    # ── Dispatch ──────────────────────────────────────────────────────────────

    _CMDS = {
        "/start":    "_on_start",
        "/help":     "_on_help",
        "/info":     "_on_info",
        "/grade":    "_on_grade",
        "/sync":     "_on_sync",
        "/logout":   "_on_logout",
        "/language": "_on_language",
        "/lang":     "_on_language",
    }

    def _dispatch_msg(self, msg: dict) -> None:
        chat_id = str(msg["chat"]["id"])
        text    = (msg.get("text") or "").strip()
        if not text:
            return
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/login":
            self._on_login(chat_id, msg)
            return
        handler = self._CMDS.get(cmd)
        if handler:
            getattr(self, handler)(chat_id, msg)
        elif not text.startswith("/"):
            self._on_ai(chat_id, text)

    def _dispatch_cb(self, call: dict) -> None:
        data = call.get("data","")
        if data.startswith("lang_"):
            self._on_lang_callback(call)
        elif data.startswith("grade_"):
            self._on_grade_callback(call)

    # ── Polling loop ──────────────────────────────────────────────────────────

    def run(self) -> None:
        self._running = True
        self._register_all_commands()
        log.info("Bot polling started")
        offset, errs = 0, 0
        while self._running:
            try:
                updates = self._tg.get_updates(offset)
                errs    = 0
                for upd in updates:
                    offset = upd["update_id"] + 1
                    try:
                        if "message"          in upd: self._dispatch_msg(upd["message"])
                        elif "callback_query"  in upd: self._dispatch_cb(upd["callback_query"])
                        elif "my_chat_member"  in upd: self._on_chat_member(upd["my_chat_member"])
                    except Exception as e:
                        log.exception("dispatch error: %s", e)
            except KeyboardInterrupt:
                break
            except Exception as e:
                errs += 1
                wait = min(2**errs, 60)
                log.error("poll error #%d: %s — retry in %ds", errs, e, wait)
                time.sleep(wait)
        log.info("Bot stopped")

    def stop(self) -> None:
        self._running = False
