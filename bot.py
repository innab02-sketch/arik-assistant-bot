"""
Personal Assistant Telegram Bot - v5 (Per-User Google Calendar OAuth)
======================================================================
Features:
- Multi-user support: each user has their own task list
- Admin approval system: new users request access, admin approves/denies
- Add tasks freely in natural language (Hebrew/English)
- Per-task reminders with ✅ Done / ⏩ Postpone buttons
- Daily morning summary at 6:00 AM (per user)
- Midday check-in at 13:00 with ✅ Done / ⏩ Postpone buttons
- Google Calendar integration: each user connects their OWN calendar via OAuth
- SQLite for persistent storage
- OpenAI GPT for natural language parsing
- Built-in OAuth callback server (aiohttp) for Google Calendar auth
"""

import os
import sqlite3
import logging
import asyncio
import threading
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from openai import OpenAI
import json
import re

# Google Calendar
try:
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import Flow
    from googleapiclient.discovery import build
    GCAL_AVAILABLE = True
except ImportError:
    GCAL_AVAILABLE = False

# aiohttp for OAuth callback server
try:
    from aiohttp import web as aiohttp_web
    AIOHTTP_AVAILABLE = True
except ImportError:
    AIOHTTP_AVAILABLE = False

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ─── Configuration ────────────────────────────────────────────────────────────
BOT_TOKEN = os.environ.get("ASSISTANT_BOT_TOKEN", "8672163307:AAE3HwngsSb5rpX1n8Z3mH3KYIZNz84wqcg")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
ADMIN_USER_ID = int(os.environ.get("ADMIN_USER_ID", "217115778"))
TIMEZONE = ZoneInfo("Asia/Jerusalem")

DB_PATH = os.environ.get("DB_PATH", "/data/tasks.db")

MORNING_SUMMARY_HOUR = 6
MORNING_SUMMARY_MINUTE = 0
MIDDAY_CHECKIN_HOUR = 13
MIDDAY_CHECKIN_MINUTE = 0

# OAuth Web Client credentials (Web application type)
# Variable names are intentionally neutral to avoid Railway treating them as file-based secrets
GCAL_WEB_CLIENT_ID = os.environ.get("OAUTH_CLIENT_ID", "")
GCAL_WEB_CLIENT_SECRET = os.environ.get("OAUTH_CLIENT_PWD", "")
GCAL_REDIRECT_URI = "https://worker-production-87ab.up.railway.app/oauth/callback"
OAUTH_PORT = int(os.environ.get("OAUTH_PORT", "8443"))

GCAL_SCOPES = ["https://www.googleapis.com/auth/calendar"]

# Legacy single-user token support (for admin backward compat)
GCAL_TOKEN_JSON_ENV = os.environ.get("GCAL_TOKEN_JSON", "").strip()
GCAL_CALENDAR_ID_DEFAULT = os.environ.get("GCAL_CALENDAR_ID", "primary")

# ─── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ─── OpenAI Client ────────────────────────────────────────────────────────────
client = OpenAI(api_key=OPENAI_API_KEY)

# ─── In-memory OAuth state store: state_token → user_id ──────────────────────
oauth_state_store = {}

# ─── Google Calendar Keywords ─────────────────────────────────────────────────
CAL_KEYWORDS = ["תור", "פגישה", "ביקור", "טיפול", "appointment", "meeting"]


def should_sync_to_calendar(task_text: str, due_date: str) -> bool:
    if due_date:
        return True
    text_lower = task_text.lower()
    for kw in CAL_KEYWORDS:
        if kw in text_lower:
            return True
    return False


# ─── Database Setup ───────────────────────────────────────────────────────────
def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            task_text TEXT NOT NULL,
            due_date TEXT,
            due_time TEXT,
            created_at TEXT NOT NULL,
            completed INTEGER DEFAULT 0,
            completed_at TEXT,
            reminder_sent INTEGER DEFAULT 0
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            first_name TEXT,
            username TEXT,
            approved INTEGER DEFAULT 0,
            approved_at TEXT,
            joined_at TEXT NOT NULL
        )
    """)

    # Per-user Google Calendar tokens
    c.execute("""
        CREATE TABLE IF NOT EXISTS gcal_tokens (
            user_id INTEGER PRIMARY KEY,
            token_json TEXT NOT NULL,
            calendar_id TEXT DEFAULT 'primary',
            updated_at TEXT NOT NULL
        )
    """)

    conn.commit()
    conn.close()

    if ADMIN_USER_ID:
        approve_user(ADMIN_USER_ID, "Admin", "admin")
        # Migrate legacy GCAL_TOKEN_JSON to DB for admin
        if GCAL_TOKEN_JSON_ENV:
            _migrate_admin_token()

    logger.info("Database initialized (v5 - per-user calendar).")


def _migrate_admin_token():
    """Migrate the old GCAL_TOKEN_JSON env var to the new per-user DB table."""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT user_id FROM gcal_tokens WHERE user_id = ?", (ADMIN_USER_ID,))
    if not c.fetchone():
        c.execute(
            "INSERT INTO gcal_tokens (user_id, token_json, calendar_id, updated_at) VALUES (?, ?, ?, ?)",
            (ADMIN_USER_ID, GCAL_TOKEN_JSON_ENV, GCAL_CALENDAR_ID_DEFAULT, datetime.now(TIMEZONE).isoformat()),
        )
        conn.commit()
        logger.info(f"Migrated legacy GCAL_TOKEN_JSON to DB for admin user {ADMIN_USER_ID}")
    conn.close()


# ─── Per-User Calendar Token Functions ───────────────────────────────────────
def save_user_gcal_token(user_id: int, token_json: str, calendar_id: str = "primary"):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        INSERT INTO gcal_tokens (user_id, token_json, calendar_id, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            token_json = excluded.token_json,
            calendar_id = excluded.calendar_id,
            updated_at = excluded.updated_at
    """, (user_id, token_json, calendar_id, datetime.now(TIMEZONE).isoformat()))
    conn.commit()
    conn.close()


def get_user_gcal_token(user_id: int):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT token_json, calendar_id FROM gcal_tokens WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    conn.close()
    return row  # (token_json, calendar_id) or None


def has_calendar_connected(user_id: int) -> bool:
    return get_user_gcal_token(user_id) is not None


# ─── Per-User Google Calendar Service ────────────────────────────────────────
def get_gcal_service_for_user(user_id: int):
    """Get authenticated Google Calendar service for a specific user."""
    if not GCAL_AVAILABLE:
        return None, None

    row = get_user_gcal_token(user_id)
    if not row:
        logger.info(f"No calendar token for user {user_id}")
        return None, None

    token_json, calendar_id = row
    try:
        token_data = json.loads(token_json)
        creds = Credentials.from_authorized_user_info(token_data, GCAL_SCOPES)

        if creds.expired and creds.refresh_token:
            logger.info(f"Refreshing token for user {user_id}")
            creds.refresh(Request())
            # Save refreshed token
            save_user_gcal_token(user_id, creds.to_json(), calendar_id)

        if not creds.valid:
            logger.warning(f"Invalid credentials for user {user_id}")
            return None, None

        service = build("calendar", "v3", credentials=creds)
        return service, calendar_id
    except Exception as e:
        logger.error(f"Calendar service error for user {user_id}: {e}", exc_info=True)
        return None, None


def create_gcal_event_for_user(user_id: int, task_text: str, due_date: str, due_time: str = None) -> str:
    service, calendar_id = get_gcal_service_for_user(user_id)
    if not service:
        return None
    try:
        if due_time:
            start_dt = datetime.strptime(f"{due_date} {due_time}", "%Y-%m-%d %H:%M").replace(tzinfo=TIMEZONE)
            end_dt = start_dt + timedelta(hours=1)
            event_body = {
                "summary": task_text,
                "start": {"dateTime": start_dt.isoformat(), "timeZone": "Asia/Jerusalem"},
                "end": {"dateTime": end_dt.isoformat(), "timeZone": "Asia/Jerusalem"},
                "reminders": {"useDefault": True},
            }
        else:
            event_body = {
                "summary": task_text,
                "start": {"date": due_date},
                "end": {"date": due_date},
            }
        event = service.events().insert(calendarId=calendar_id, body=event_body).execute()
        return event.get("htmlLink")
    except Exception as e:
        logger.error(f"Calendar event creation error for user {user_id}: {e}")
        return None


def get_gcal_events_for_user(user_id: int, target_date: str) -> list:
    service, calendar_id = get_gcal_service_for_user(user_id)
    if not service:
        return []
    try:
        day_start = datetime.strptime(target_date, "%Y-%m-%d").replace(hour=0, minute=0, second=0, tzinfo=TIMEZONE)
        day_end = day_start.replace(hour=23, minute=59, second=59)
        result = service.events().list(
            calendarId=calendar_id,
            timeMin=day_start.isoformat(),
            timeMax=day_end.isoformat(),
            singleEvents=True,
            orderBy="startTime",
        ).execute()
        events = []
        for e in result.get("items", []):
            summary = e.get("summary", "(ללא כותרת)")
            start = e.get("start", {})
            time_str = datetime.fromisoformat(start["dateTime"]).strftime("%H:%M") if "dateTime" in start else "כל היום"
            events.append({"summary": summary, "time": time_str})
        return events
    except Exception as e:
        logger.error(f"Calendar fetch error for user {user_id}: {e}")
        return []


# ─── OAuth Flow ───────────────────────────────────────────────────────────────
def build_oauth_flow():
    """Build a Google OAuth Flow using Web client credentials."""
    if not GCAL_AVAILABLE or not GCAL_WEB_CLIENT_ID or not GCAL_WEB_CLIENT_SECRET:
        return None
    client_config = {
        "web": {
            "client_id": GCAL_WEB_CLIENT_ID,
            "client_secret": GCAL_WEB_CLIENT_SECRET,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [GCAL_REDIRECT_URI],
        }
    }
    flow = Flow.from_client_config(client_config, scopes=GCAL_SCOPES)
    flow.redirect_uri = GCAL_REDIRECT_URI
    return flow


def get_oauth_url(user_id: int) -> str:
    """Generate an OAuth authorization URL for a user."""
    flow = build_oauth_flow()
    if not flow:
        return None
    import secrets
    state = secrets.token_urlsafe(16)
    oauth_state_store[state] = user_id
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
        state=state,
    )
    return auth_url


# ─── OAuth Callback HTTP Server ───────────────────────────────────────────────
_telegram_app = None  # Will be set in main()


async def oauth_callback_handler(request):
    """Handle the OAuth callback from Google."""
    code = request.rel_url.query.get("code")
    state = request.rel_url.query.get("state")
    error = request.rel_url.query.get("error")

    if error:
        logger.error(f"OAuth error: {error}")
        return aiohttp_web.Response(
            text="<html><body><h2>❌ שגיאה בחיבור לגוגל קלנדר.</h2><p>סגור/י חלון זה ונסה/י שוב.</p></body></html>",
            content_type="text/html"
        )

    user_id = oauth_state_store.pop(state, None)
    if not user_id:
        return aiohttp_web.Response(
            text="<html><body><h2>❌ קישור לא תקין או פג תוקף.</h2></body></html>",
            content_type="text/html"
        )

    try:
        flow = build_oauth_flow()
        flow.fetch_token(code=code)
        creds = flow.credentials

        # Get the user's primary calendar email
        service = build("calendar", "v3", credentials=creds)
        cal_list = service.calendarList().get(calendarId="primary").execute()
        calendar_id = cal_list.get("id", "primary")

        # Save token to DB
        save_user_gcal_token(user_id, creds.to_json(), calendar_id)
        logger.info(f"Calendar connected for user {user_id}: {calendar_id}")

        # Notify user via Telegram
        if _telegram_app:
            try:
                await _telegram_app.bot.send_message(
                    chat_id=user_id,
                    text=f"✅ *גוגל קלנדר חובר בהצלחה!*\n\n📅 קלנדר: `{calendar_id}`\n\nמעכשיו המשימות שלך עם תאריך יתווספו אוטומטית לקלנדר שלך! 🎉",
                    parse_mode="Markdown"
                )
            except Exception as e:
                logger.error(f"Failed to notify user {user_id}: {e}")

        return aiohttp_web.Response(
            text=f"""<html><body style="font-family:Arial;text-align:center;padding:50px">
            <h2>✅ גוגל קלנדר חובר בהצלחה!</h2>
            <p>הקלנדר <b>{calendar_id}</b> חובר לבוט.</p>
            <p>תוכל/י לסגור חלון זה ולחזור לטלגרם.</p>
            </body></html>""",
            content_type="text/html"
        )
    except Exception as e:
        logger.error(f"OAuth callback error for user {user_id}: {e}", exc_info=True)
        return aiohttp_web.Response(
            text=f"<html><body><h2>❌ שגיאה: {e}</h2></body></html>",
            content_type="text/html"
        )


async def start_oauth_server():
    """Start the aiohttp OAuth callback server."""
    if not AIOHTTP_AVAILABLE:
        logger.warning("aiohttp not available - OAuth server disabled")
        return
    app = aiohttp_web.Application()
    app.router.add_get("/oauth/callback", oauth_callback_handler)
    app.router.add_get("/health", lambda r: aiohttp_web.Response(text="OK"))
    runner = aiohttp_web.AppRunner(app)
    await runner.setup()
    site = aiohttp_web.TCPSite(runner, "0.0.0.0", OAUTH_PORT)
    await site.start()
    logger.info(f"OAuth server started on port {OAUTH_PORT}")


# ─── User Management ──────────────────────────────────────────────────────────
def is_approved(user_id: int) -> bool:
    if user_id == ADMIN_USER_ID:
        return True
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT approved FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    conn.close()
    return row is not None and row[0] == 1


def register_user(user_id: int, first_name: str, username: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
    if not c.fetchone():
        c.execute(
            "INSERT INTO users (user_id, first_name, username, approved, joined_at) VALUES (?, ?, ?, 0, ?)",
            (user_id, first_name, username or "", datetime.now(TIMEZONE).isoformat()),
        )
        conn.commit()
    conn.close()


def approve_user(user_id: int, first_name: str = None, username: str = None) -> bool:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
    if c.fetchone():
        c.execute(
            "UPDATE users SET approved = 1, approved_at = ? WHERE user_id = ?",
            (datetime.now(TIMEZONE).isoformat(), user_id),
        )
    else:
        c.execute(
            "INSERT INTO users (user_id, first_name, username, approved, joined_at, approved_at) VALUES (?, ?, ?, 1, ?, ?)",
            (user_id, first_name or "", username or "", datetime.now(TIMEZONE).isoformat(), datetime.now(TIMEZONE).isoformat()),
        )
    affected = c.rowcount
    conn.commit()
    conn.close()
    return affected > 0


def deny_user(user_id: int) -> bool:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
    affected = c.rowcount
    conn.commit()
    conn.close()
    return affected > 0


def get_all_approved_users() -> list:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT user_id FROM users WHERE approved = 1")
    rows = c.fetchall()
    conn.close()
    return [r[0] for r in rows]


# ─── Task Functions ───────────────────────────────────────────────────────────
def add_task(user_id: int, task_text: str, due_date: str = None, due_time: str = None) -> int:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "INSERT INTO tasks (user_id, task_text, due_date, due_time, created_at) VALUES (?, ?, ?, ?, ?)",
        (user_id, task_text, due_date, due_time, datetime.now(TIMEZONE).isoformat()),
    )
    task_id = c.lastrowid
    conn.commit()
    conn.close()
    return task_id


def get_all_pending_tasks(user_id: int) -> list:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT id, task_text, due_date, due_time, completed FROM tasks WHERE user_id = ? AND completed = 0 ORDER BY due_date ASC, due_time ASC",
        (user_id,),
    )
    rows = c.fetchall()
    conn.close()
    return rows


def get_tasks_for_date(user_id: int, target_date: str) -> list:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT id, task_text, due_date, due_time, completed FROM tasks WHERE user_id = ? AND due_date = ? AND completed = 0 ORDER BY due_time ASC",
        (user_id, target_date),
    )
    rows = c.fetchall()
    conn.close()
    return rows


def complete_task(task_id: int, user_id: int) -> bool:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "UPDATE tasks SET completed = 1, completed_at = ? WHERE id = ? AND user_id = ?",
        (datetime.now(TIMEZONE).isoformat(), task_id, user_id),
    )
    affected = c.rowcount
    conn.commit()
    conn.close()
    return affected > 0


def postpone_task(task_id: int, user_id: int) -> bool:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    c.execute(
        "UPDATE tasks SET due_date = ?, reminder_sent = 0 WHERE id = ? AND user_id = ?",
        (tomorrow, task_id, user_id),
    )
    affected = c.rowcount
    conn.commit()
    conn.close()
    return affected > 0


def delete_task(task_id: int, user_id: int) -> bool:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id))
    affected = c.rowcount
    conn.commit()
    conn.close()
    return affected > 0


def get_tasks_due_now(user_id: int) -> list:
    now = datetime.now(TIMEZONE)
    today = now.strftime("%Y-%m-%d")
    past_times = [(now - timedelta(minutes=d)).strftime("%H:%M") for d in range(0, 11)]
    placeholders = ",".join(["?"] * len(past_times))
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(f"""
        SELECT id, task_text, due_date, due_time
        FROM tasks
        WHERE user_id = ? AND completed = 0 AND reminder_sent = 0
          AND due_date = ? AND due_time IN ({placeholders})
    """, [user_id, today] + past_times)
    rows = c.fetchall()
    conn.close()
    return rows


def mark_reminder_sent(task_id: int):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("UPDATE tasks SET reminder_sent = 1 WHERE id = ?", (task_id,))
    conn.commit()
    conn.close()


# ─── OpenAI Helpers ───────────────────────────────────────────────────────────
def parse_task_with_ai(message: str) -> dict:
    today = date.today().isoformat()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    now_time = datetime.now(TIMEZONE).strftime("%H:%M")

    system_prompt = f"""You are a task parser. Today is {today} (Israel time, currently {now_time}).
Extract from the user message:
1. The task description (in the original language, Hebrew or English)
2. The due date (if mentioned) - convert to YYYY-MM-DD. "מחר"/"tomorrow" = {tomorrow}, "היום"/"today" = {today}
   For dates like "23/3" or "2303" or "23.3" interpret as DD/MM of current or next year.
3. The due time (if mentioned) - convert to HH:MM 24h format

Return ONLY valid JSON:
{{"task": "task description", "due_date": "YYYY-MM-DD or null", "due_time": "HH:MM or null"}}

Examples:
- "להזין תור לטסט ביום שני 23/3" → {{"task": "להזין תור לטסט ורכב", "due_date": "2026-03-23", "due_time": null}}
- "תזכירי לי לקנות חלב מחר ב-10" → {{"task": "לקנות חלב", "due_date": "{tomorrow}", "due_time": "10:00"}}
- "פגישה עם דנה ב-25/4 ב-14:30" → {{"task": "פגישה עם דנה", "due_date": "2026-04-25", "due_time": "14:30"}}
"""
    try:
        response = client.chat.completions.create(
            model="gpt-4.1-mini",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": message},
            ],
            temperature=0,
            max_tokens=200,
        )
        result = response.choices[0].message.content.strip()
        json_match = re.search(r'\{.*\}', result, re.DOTALL)
        if json_match:
            parsed = json.loads(json_match.group())
            return {
                "task": parsed.get("task", message),
                "due_date": parsed.get("due_date") if parsed.get("due_date") not in (None, "null") else None,
                "due_time": parsed.get("due_time") if parsed.get("due_time") not in (None, "null") else None,
            }
    except Exception as e:
        logger.error(f"AI parsing error: {e}")
    return {"task": message, "due_date": None, "due_time": None}


def classify_message_with_ai(message: str) -> str:
    try:
        response = client.chat.completions.create(
            model="gpt-4.1-mini",
            messages=[
                {
                    "role": "system",
                    "content": """Classify this message into one of: add_task, query, complete, delete, other.
- add_task: user wants to add/remember a task or reminder
- query: user asks to see/list tasks (today, tomorrow, all, etc.)
- complete: user says a task is done/finished
- delete: user wants to remove a task
- other: greeting, thanks, question about bot, etc.
Return ONLY the category word.""",
                },
                {"role": "user", "content": message},
            ],
            temperature=0,
            max_tokens=10,
        )
        return response.choices[0].message.content.strip().lower()
    except Exception:
        return "add_task"


# ─── Inline Keyboard Builders ─────────────────────────────────────────────────
def make_task_buttons(task_id: int) -> InlineKeyboardMarkup:
    keyboard = [[
        InlineKeyboardButton("✅ בוצע!", callback_data=f"done:{task_id}"),
        InlineKeyboardButton("⏩ לדחות למחר", callback_data=f"postpone:{task_id}"),
    ]]
    return InlineKeyboardMarkup(keyboard)


def make_approval_buttons(user_id: int) -> InlineKeyboardMarkup:
    keyboard = [[
        InlineKeyboardButton("✅ אשר גישה", callback_data=f"approve:{user_id}"),
        InlineKeyboardButton("❌ דחה", callback_data=f"deny:{user_id}"),
    ]]
    return InlineKeyboardMarkup(keyboard)


# ─── Formatting ───────────────────────────────────────────────────────────────
def format_date(due_date: str) -> str:
    try:
        d = datetime.strptime(due_date, "%Y-%m-%d")
        return d.strftime('%d/%m/%Y')
    except Exception:
        return due_date


def format_tasks_list(tasks: list, title: str = "המשימות שלך") -> str:
    if not tasks:
        return "✅ אין משימות פתוחות כרגע!"
    lines = [f"📋 *{title}*\n"]
    for task in tasks:
        task_id, text, due_date, due_time, completed = task
        status = "✅" if completed else "⬜"
        date_str = f" | 📅 {format_date(due_date)}" if due_date else ""
        time_str = f" ⏰ {due_time}" if due_time else ""
        lines.append(f"{status} `[{task_id}]` {text}{date_str}{time_str}")
    lines.append("\n_/done [מספר] לסימון בוצע | /delete [מספר] למחיקה_")
    return "\n".join(lines)


# ─── Callback Query Handler ───────────────────────────────────────────────────
async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    data = query.data

    if data.startswith("approve:") or data.startswith("deny:"):
        if user_id != ADMIN_USER_ID:
            await query.answer("רק המנהל יכול לאשר משתמשים.", show_alert=True)
            return

        action, target_id_str = data.split(":", 1)
        target_id = int(target_id_str)

        if action == "approve":
            approve_user(target_id)
            await query.edit_message_text(f"✅ משתמש {target_id} אושר!")
            try:
                await context.bot.send_message(
                    chat_id=target_id,
                    text="🎉 *הגישה שלך אושרה!*\n\nעכשיו תוכל/י להשתמש בבוט.\n\n📅 *חיבור גוגל קלנדר (אופציונלי):*\nשלח/י /connectcal כדי לחבר את הקלנדר שלך.",
                    parse_mode="Markdown",
                )
            except Exception:
                pass
        elif action == "deny":
            deny_user(target_id)
            await query.edit_message_text(f"❌ משתמש {target_id} נדחה.")
            try:
                await context.bot.send_message(chat_id=target_id, text="😔 הבקשה שלך נדחתה.")
            except Exception:
                pass
        return

    if not is_approved(user_id):
        return

    action, task_id_str = data.split(":", 1)
    task_id = int(task_id_str)

    if action == "done":
        if complete_task(task_id, user_id):
            await query.edit_message_text(
                text=f"✅ *משימה #{task_id} סומנה כבוצעת! כל הכבוד!* 🎉",
                parse_mode="Markdown",
            )
        else:
            await query.edit_message_text(text=f"❌ לא מצאתי משימה #{task_id}.")

    elif action == "delete":
        if delete_task(task_id, user_id):
            await query.edit_message_text(text=f"🗑 *משימה #{task_id} נמחקה.*", parse_mode="Markdown")
        else:
            await query.edit_message_text(text=f"❌ לא מצאתי משימה #{task_id}.")

    elif action == "postpone":
        if postpone_task(task_id, user_id):
            tomorrow_display = (date.today() + timedelta(days=1)).strftime('%d/%m/%Y')
            await query.edit_message_text(
                text=f"⏩ *משימה #{task_id} נדחתה למחר ({tomorrow_display}).*",
                parse_mode="Markdown",
            )
        else:
            await query.edit_message_text(text=f"❌ לא מצאתי משימה #{task_id}.")


# ─── Command Handlers ─────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if is_approved(user.id):
        cal_status = "✅ מחובר" if has_calendar_connected(user.id) else "❌ לא מחובר - /connectcal לחיבור"
        welcome = f"""👋 שלום {user.first_name}! אני העוזרת האישית שלך.

*מה אני יכולה לעשות:*
📝 פשוט כתוב/י לי משימה בטקסט חופשי ואשמור אותה
📋 /tasks - כל המשימות הפתוחות
📅 /today - משימות להיום
🌅 /tomorrow - משימות למחר
✅ /done 3 5 7 - סימון משימות כבוצעות
🗑 /delete 3 5 7 - מחיקת משימות
🔧 /manage - ניהול ויזואלי עם כפתורים
📆 /connectcal - חיבור גוגל קלנדר שלך
ℹ️ /help - עזרה

*גוגל קלנדר:* {cal_status}

*תזכורות אוטומטיות:*
🌅 6:00 - סיכום בוקר
☀️ 13:00 - בדיקת ביצוע משימות"""
        await update.message.reply_text(welcome, parse_mode="Markdown")
        return

    register_user(user.id, user.first_name, user.username)
    await update.message.reply_text(
        f"👋 שלום {user.first_name}!\n\nהבקשה שלך לגישה נשלחה למנהל. תקבל/י הודעה ברגע שהגישה תאושר. 🙏"
    )

    if ADMIN_USER_ID:
        username_str = f"@{user.username}" if user.username else "ללא שם משתמש"
        try:
            await context.bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=f"🔔 *בקשת גישה חדשה!*\n\n👤 שם: {user.first_name}\n🆔 ID: `{user.id}`\n📛 שם משתמש: {username_str}\n\nהאם לאשר גישה?",
                parse_mode="Markdown",
                reply_markup=make_approval_buttons(user.id),
            )
        except Exception as e:
            logger.error(f"Failed to notify admin: {e}")


async def connectcal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send user an OAuth link to connect their Google Calendar."""
    user_id = update.effective_user.id
    if not is_approved(user_id):
        return

    if not GCAL_AVAILABLE:
        await update.message.reply_text("❌ גוגל קלנדר לא זמין בשרת.")
        return

    if not GCAL_WEB_CLIENT_ID or not GCAL_WEB_CLIENT_SECRET:
        await update.message.reply_text("❌ הגדרות OAuth חסרות. פנה/י למנהל.")
        return

    auth_url = get_oauth_url(user_id)
    if not auth_url:
        await update.message.reply_text("❌ לא הצלחתי ליצור קישור חיבור. פנה/י למנהל.")
        return

    keyboard = [[InlineKeyboardButton("📅 חבר/י את גוגל קלנדר שלך", url=auth_url)]]
    await update.message.reply_text(
        "📅 *חיבור גוגל קלנדר*\n\n"
        "לחצ/י על הכפתור למטה כדי לחבר את הקלנדר שלך.\n"
        "לאחר האישור, המשימות שלך עם תאריך יתווספו אוטומטית לקלנדר! 🗓",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def disconnectcal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Disconnect user's Google Calendar."""
    user_id = update.effective_user.id
    if not is_approved(user_id):
        return
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM gcal_tokens WHERE user_id = ?", (user_id,))
    affected = c.rowcount
    conn.commit()
    conn.close()
    if affected:
        await update.message.reply_text("✅ גוגל קלנדר נותק.")
    else:
        await update.message.reply_text("ℹ️ לא היה קלנדר מחובר.")


async def testcal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Test Google Calendar connection."""
    user_id = update.effective_user.id
    if not is_approved(user_id):
        return

    await update.message.reply_text("🔍 בודקת חיבור לגוגל קלנדר...")

    if not has_calendar_connected(user_id):
        await update.message.reply_text(
            "❌ *אין קלנדר מחובר.*\n\nשלח/י /connectcal כדי לחבר את הקלנדר שלך.",
            parse_mode="Markdown"
        )
        return

    try:
        service, calendar_id = get_gcal_service_for_user(user_id)
        if not service:
            await update.message.reply_text("❌ לא הצלחתי להתחבר. נסה/י /connectcal מחדש.")
            return

        now_iso = datetime.now(TIMEZONE).isoformat()
        result = service.events().list(
            calendarId=calendar_id,
            timeMin=now_iso,
            maxResults=3,
            singleEvents=True,
            orderBy="startTime",
        ).execute()
        events = result.get("items", [])
        msg = f"✅ *חיבור לגוגל קלנדר תקין!*\n\n📅 קלנדר: `{calendar_id}`\n"
        if events:
            msg += "\n*3 אירועים קרובים:*\n"
            for ev in events:
                summary = ev.get("summary", "(ללא כותרת)")
                start = ev.get("start", {})
                start_str = start.get("dateTime", start.get("date", "?"))
                msg += f"• {summary} | {start_str[:16]}\n"
        else:
            msg += "\n📭 אין אירועים קרובים."

        await update.message.reply_text(msg, parse_mode="Markdown")

        test_link = create_gcal_event_for_user(user_id, "🧪 בדיקת חיבור בוט", date.today().isoformat(), None)
        if test_link:
            await update.message.reply_text(
                f"✅ *אירוע בדיקה נוצר!*\n[לחצ/י כאן לראות]({test_link})",
                parse_mode="Markdown"
            )
        else:
            await update.message.reply_text("⚠️ קריאת הקלנדר עבדה, אבל יצירת אירוע נכשלה.")
    except Exception as e:
        await update.message.reply_text(f"❌ שגיאה: `{e}`", parse_mode="Markdown")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_approved(update.effective_user.id):
        return
    help_text = """*פקודות זמינות:*

/start - ברוכה הבאה
/tasks - כל המשימות הפתוחות
/today - משימות להיום
/tomorrow - משימות למחר
/done 3 5 7 - סמן/י משימות כבוצעות
/done all - סמן/י את כל המשימות
/delete 3 5 7 - מחק/י משימות
/delete all - מחק/י את כל המשימות
/manage - ניהול ויזואלי עם כפתורים
/connectcal - חבר/י את גוגל קלנדר שלך
/disconnectcal - נתק/י את הקלנדר
/testcal - בדיקת חיבור קלנדר
/help - עזרה זו

*הוספת משימה - פשוט כתוב/י בחופשיות:*
• "להזין תור לטסט ביום שני 23/3"
• "פגישה עם דנה מחר ב-15:00"
• "לקנות חלב"
"""
    await update.message.reply_text(help_text, parse_mode="Markdown")


async def tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_approved(update.effective_user.id):
        return
    tasks = get_all_pending_tasks(update.effective_user.id)
    await update.message.reply_text(format_tasks_list(tasks, "כל המשימות הפתוחות"), parse_mode="Markdown")


async def today_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_approved(update.effective_user.id):
        return
    today_str = date.today().isoformat()
    tasks = get_tasks_for_date(update.effective_user.id, today_str)
    await update.message.reply_text(
        format_tasks_list(tasks, f"משימות להיום ({date.today().strftime('%d/%m/%Y')})"),
        parse_mode="Markdown",
    )


async def tomorrow_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_approved(update.effective_user.id):
        return
    tomorrow_str = (date.today() + timedelta(days=1)).isoformat()
    tasks = get_tasks_for_date(update.effective_user.id, tomorrow_str)
    tomorrow_display = (date.today() + timedelta(days=1)).strftime('%d/%m/%Y')
    await update.message.reply_text(
        format_tasks_list(tasks, f"משימות למחר ({tomorrow_display})"),
        parse_mode="Markdown",
    )


async def done_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_approved(update.effective_user.id):
        return
    user_id = update.effective_user.id

    if not context.args:
        await update.message.reply_text(
            "❓ *שימוש:*\n• `/done 3` - משימה אחת\n• `/done 3 5 7` - כמה משימות\n• `/done all` - כל המשימות",
            parse_mode="Markdown"
        )
        return

    if context.args[0].lower() in ("all", "הכל", "כל"):
        tasks = get_all_pending_tasks(user_id)
        if not tasks:
            await update.message.reply_text("✅ אין משימות פתוחות.")
            return
        count = sum(1 for t in tasks if complete_task(t[0], user_id))
        await update.message.reply_text(f"✅ *{count} משימות סומנו כבוצעות! כל הכבוד!* 🎉", parse_mode="Markdown")
        return

    ids = [int(a) for a in context.args if a.isdigit()]
    if not ids:
        await update.message.reply_text("❓ אנא הכנס/י מספרי משימות תקינים.")
        return

    done_ids = [i for i in ids if complete_task(i, user_id)]
    not_found = [i for i in ids if i not in done_ids]
    lines = []
    if done_ids:
        lines.append(f"✅ *בוצעו: {', '.join(f'#{i}' for i in done_ids)}* 🎉")
    if not_found:
        lines.append(f"❌ לא נמצאו: {', '.join(f'#{i}' for i in not_found)}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_approved(update.effective_user.id):
        return
    user_id = update.effective_user.id

    if not context.args:
        await update.message.reply_text(
            "❓ *שימוש:*\n• `/delete 3` - משימה אחת\n• `/delete 3 5 7` - כמה משימות\n• `/delete all` - כל המשימות",
            parse_mode="Markdown"
        )
        return

    if context.args[0].lower() in ("all", "הכל", "כל"):
        tasks = get_all_pending_tasks(user_id)
        if not tasks:
            await update.message.reply_text("✅ אין משימות פתוחות.")
            return
        count = sum(1 for t in tasks if delete_task(t[0], user_id))
        await update.message.reply_text(f"🗑 *{count} משימות נמחקו.*", parse_mode="Markdown")
        return

    ids = [int(a) for a in context.args if a.isdigit()]
    if not ids:
        await update.message.reply_text("❓ אנא הכנס/י מספרי משימות תקינים.")
        return

    deleted_ids = [i for i in ids if delete_task(i, user_id)]
    not_found = [i for i in ids if i not in deleted_ids]
    lines = []
    if deleted_ids:
        lines.append(f"🗑 *נמחקו: {', '.join(f'#{i}' for i in deleted_ids)}*")
    if not_found:
        lines.append(f"❌ לא נמצאו: {', '.join(f'#{i}' for i in not_found)}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def manage_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_approved(update.effective_user.id):
        return
    user_id = update.effective_user.id
    tasks = get_all_pending_tasks(user_id)

    if not tasks:
        await update.message.reply_text("✅ אין משימות פתוחות כרגע!")
        return

    await update.message.reply_text("📋 *ניהול משימות* - בחר/י פעולה לכל משימה:", parse_mode="Markdown")

    for task in tasks:
        task_id, text, due_date, due_time, _ = task
        date_str = f" | 📅 {format_date(due_date)}" if due_date else ""
        time_str = f" ⏰ {due_time}" if due_time else ""
        keyboard = [[
            InlineKeyboardButton("✅ בוצע", callback_data=f"done:{task_id}"),
            InlineKeyboardButton("🗑 מחק", callback_data=f"delete:{task_id}"),
            InlineKeyboardButton("⏩ למחר", callback_data=f"postpone:{task_id}"),
        ]]
        await update.message.reply_text(
            f"⬜ `[{task_id}]` *{text}*{date_str}{time_str}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT user_id, first_name, username, approved, joined_at FROM users ORDER BY joined_at DESC")
    rows = c.fetchall()
    conn.close()
    if not rows:
        await update.message.reply_text("אין משתמשים רשומים עדיין.")
        return
    lines = ["👥 *משתמשים רשומים:*\n"]
    for uid, fname, uname, approved, joined in rows:
        status = "✅" if approved else "⏳"
        cal_status = "📅" if has_calendar_connected(uid) else "📵"
        uname_str = f"@{uname}" if uname else ""
        lines.append(f"{status}{cal_status} {fname} {uname_str} | ID: `{uid}`")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ─── Message Handler ──────────────────────────────────────────────────────────
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_approved(user.id):
        await update.message.reply_text("⏳ הבקשה שלך עדיין ממתינה לאישור.")
        return

    user_id = user.id
    message = update.message.text.strip()

    intent = classify_message_with_ai(message)
    logger.info(f"User {user_id}: '{message}' → Intent: {intent}")

    if intent == "query":
        msg_lower = message.lower()
        if "מחר" in msg_lower or "tomorrow" in msg_lower:
            tomorrow_str = (date.today() + timedelta(days=1)).isoformat()
            tasks = get_tasks_for_date(user_id, tomorrow_str)
            tomorrow_display = (date.today() + timedelta(days=1)).strftime('%d/%m/%Y')
            await update.message.reply_text(
                format_tasks_list(tasks, f"משימות למחר ({tomorrow_display})"), parse_mode="Markdown"
            )
        elif "היום" in msg_lower or "today" in msg_lower:
            tasks = get_tasks_for_date(user_id, date.today().isoformat())
            await update.message.reply_text(
                format_tasks_list(tasks, f"משימות להיום ({date.today().strftime('%d/%m/%Y')})"), parse_mode="Markdown"
            )
        else:
            tasks = get_all_pending_tasks(user_id)
            await update.message.reply_text(format_tasks_list(tasks, "כל המשימות הפתוחות"), parse_mode="Markdown")

    elif intent == "complete":
        numbers = re.findall(r'\d+', message)
        if numbers:
            task_id = int(numbers[0])
            if complete_task(task_id, user_id):
                await update.message.reply_text(f"✅ משימה #{task_id} בוצעה! 🎉")
            else:
                await update.message.reply_text(f"❌ לא מצאתי משימה #{task_id}.")
        else:
            await update.message.reply_text("❓ איזו משימה לסמן? /tasks לרשימה")

    elif intent == "delete":
        numbers = re.findall(r'\d+', message)
        if numbers:
            task_id = int(numbers[0])
            if delete_task(task_id, user_id):
                await update.message.reply_text(f"🗑 משימה #{task_id} נמחקה.")
            else:
                await update.message.reply_text(f"❌ לא מצאתי משימה #{task_id}.")
        else:
            await update.message.reply_text("❓ איזו משימה למחוק? /tasks לרשימה")

    elif intent == "add_task":
        parsed = parse_task_with_ai(message)
        task_id = add_task(user_id, parsed["task"], parsed["due_date"], parsed["due_time"])

        confirm = f"✅ שמרתי! משימה #{task_id}: *{parsed['task']}*"
        if parsed["due_date"]:
            confirm += f"\n📅 תאריך: {format_date(parsed['due_date'])}"
        if parsed["due_time"]:
            confirm += f"\n⏰ שעה: {parsed['due_time']} (אשלח תזכורת!)"

        # Google Calendar sync: for users with connected calendar
        if has_calendar_connected(user_id) and should_sync_to_calendar(parsed["task"], parsed["due_date"]):
            cal_date = parsed["due_date"] or date.today().isoformat()
            gcal_link = create_gcal_event_for_user(user_id, parsed["task"], cal_date, parsed["due_time"])
            if gcal_link:
                confirm += f"\n📆 [נוסף לגוגל קלנדר!]({gcal_link})"
            else:
                logger.warning(f"Calendar sync failed for user {user_id}, task: {parsed['task']}")

        confirm += "\n\n_/tasks לכל המשימות_"
        await update.message.reply_text(confirm, parse_mode="Markdown")

    else:
        await update.message.reply_text(
            "👋 היי! פשוט כתוב/י לי משימה ואשמור אותה, או /help לרשימת הפקודות."
        )


# ─── Scheduled Jobs ───────────────────────────────────────────────────────────
async def morning_summary(context: ContextTypes.DEFAULT_TYPE):
    approved_users = get_all_approved_users()
    today_str = date.today().isoformat()
    today_display = date.today().strftime('%d/%m/%Y')

    for uid in approved_users:
        try:
            today_tasks = get_tasks_for_date(uid, today_str)
            all_tasks = get_all_pending_tasks(uid)

            greeting = f"🌅 *בוקר טוב! סיכום משימות ליום {today_display}*\n\n"

            gcal_events = get_gcal_events_for_user(uid, today_str)
            if gcal_events:
                greeting += f"📆 *אירועים מגוגל קלנדר ({len(gcal_events)}):*\n"
                for ev in gcal_events:
                    greeting += f"🗓 {ev['time']} - {ev['summary']}\n"
                greeting += "\n"

            if today_tasks:
                greeting += f"📅 *משימות להיום ({len(today_tasks)}):*\n"
                for task in today_tasks:
                    task_id, text, due_date, due_time, _ = task
                    time_str = f" ⏰ {due_time}" if due_time else ""
                    greeting += f"⬜ `[{task_id}]` {text}{time_str}\n"
            else:
                greeting += "📅 אין משימות מתוזמנות להיום.\n"

            upcoming = [t for t in all_tasks if t[2] and t[2] > today_str]
            if upcoming:
                greeting += f"\n📌 *משימות קרובות:*\n"
                for task in upcoming[:5]:
                    task_id, text, due_date, due_time, _ = task
                    greeting += f"⬜ `[{task_id}]` {text} | 📅 {format_date(due_date)}\n"

            no_date_tasks = [t for t in all_tasks if not t[2]]
            if no_date_tasks:
                greeting += f"\n📝 *ללא תאריך ({len(no_date_tasks)}):*\n"
                for task in no_date_tasks[:3]:
                    task_id, text, _, _, _ = task
                    greeting += f"⬜ `[{task_id}]` {text}\n"

            greeting += "\n_/tasks לרשימה המלאה_"
            await context.bot.send_message(chat_id=uid, text=greeting, parse_mode="Markdown")
        except Exception as e:
            logger.error(f"Morning summary error for user {uid}: {e}")


async def midday_checkin(context: ContextTypes.DEFAULT_TYPE):
    approved_users = get_all_approved_users()
    today_str = date.today().isoformat()

    for uid in approved_users:
        try:
            today_tasks = get_tasks_for_date(uid, today_str)
            if not today_tasks:
                await context.bot.send_message(
                    chat_id=uid,
                    text="☀️ *בדיקת צהריים*\n\nאין לך משימות פתוחות להיום. כל הכבוד! 🎉",
                    parse_mode="Markdown",
                )
                continue

            await context.bot.send_message(
                chat_id=uid,
                text=f"☀️ *בדיקת צהריים - {date.today().strftime('%d/%m/%Y')}*\n\nיש לך {len(today_tasks)} משימות להיום. מה כבר בוצע?",
                parse_mode="Markdown",
            )
            for task in today_tasks:
                task_id, text, due_date, due_time, _ = task
                time_str = f" ⏰ {due_time}" if due_time else ""
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"⬜ *{text}*{time_str}",
                    parse_mode="Markdown",
                    reply_markup=make_task_buttons(task_id),
                )
        except Exception as e:
            logger.error(f"Midday checkin error for user {uid}: {e}")


async def check_task_reminders(context: ContextTypes.DEFAULT_TYPE):
    approved_users = get_all_approved_users()
    for uid in approved_users:
        due_tasks = get_tasks_due_now(uid)
        for task in due_tasks:
            task_id, text, due_date, due_time = task
            try:
                msg = f"⏰ *תזכורת!*\n\n📌 {text}\n📅 {format_date(due_date)} ⏰ {due_time}"
                await context.bot.send_message(
                    chat_id=uid, text=msg, parse_mode="Markdown",
                    reply_markup=make_task_buttons(task_id),
                )
                mark_reminder_sent(task_id)
            except Exception as e:
                logger.error(f"Task reminder error for task #{task_id}: {e}")


async def startup_catchup(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(TIMEZONE)
    logger.info(f"Startup catch-up at {now.strftime('%H:%M')} Israel time")
    approved_users = get_all_approved_users()
    today = now.strftime("%Y-%m-%d")
    current_time_str = now.strftime("%H:%M")

    for uid in approved_users:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("""
            SELECT id, task_text, due_date, due_time FROM tasks
            WHERE user_id = ? AND completed = 0 AND reminder_sent = 0
              AND due_date = ? AND due_time <= ? AND due_time IS NOT NULL
        """, (uid, today, current_time_str))
        overdue = c.fetchall()
        conn.close()

        for task in overdue:
            task_id, text, due_date, due_time = task
            try:
                msg = f"⏰ *תזכורת שפוספסה!*\n\n📌 {text}\n📅 {format_date(due_date)} ⏰ {due_time}"
                await context.bot.send_message(
                    chat_id=uid, text=msg, parse_mode="Markdown",
                    reply_markup=make_task_buttons(task_id),
                )
                mark_reminder_sent(task_id)
            except Exception as e:
                logger.error(f"Catch-up reminder error: {e}")

    if now.hour >= MIDDAY_CHECKIN_HOUR:
        midday_state_file = os.path.join(os.path.dirname(DB_PATH), "midday_sent.txt")
        today_str = now.strftime("%Y-%m-%d")
        midday_already_sent = False
        if os.path.exists(midday_state_file):
            with open(midday_state_file) as f:
                midday_already_sent = f.read().strip() == today_str
        if not midday_already_sent:
            await midday_checkin(context)
            with open(midday_state_file, "w") as f:
                f.write(today_str)


# ─── Main ─────────────────────────────────────────────────────────────────────
async def run_bot():
    global _telegram_app
    init_db()

    app = Application.builder().token(BOT_TOKEN).build()
    _telegram_app = app

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("tasks", tasks_command))
    app.add_handler(CommandHandler("today", today_command))
    app.add_handler(CommandHandler("tomorrow", tomorrow_command))
    app.add_handler(CommandHandler("done", done_command))
    app.add_handler(CommandHandler("delete", delete_command))
    app.add_handler(CommandHandler("manage", manage_command))
    app.add_handler(CommandHandler("users", users_command))
    app.add_handler(CommandHandler("connectcal", connectcal_command))
    app.add_handler(CommandHandler("disconnectcal", disconnectcal_command))
    app.add_handler(CommandHandler("testcal", testcal_command))
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    job_queue = app.job_queue
    job_queue.run_daily(
        morning_summary,
        time=datetime.now(TIMEZONE).replace(hour=MORNING_SUMMARY_HOUR, minute=MORNING_SUMMARY_MINUTE, second=0, microsecond=0).timetz(),
        name="morning_summary",
    )
    job_queue.run_daily(
        midday_checkin,
        time=datetime.now(TIMEZONE).replace(hour=MIDDAY_CHECKIN_HOUR, minute=MIDDAY_CHECKIN_MINUTE, second=0, microsecond=0).timetz(),
        name="midday_checkin",
    )
    job_queue.run_repeating(check_task_reminders, interval=60, first=10, name="task_reminders")
    job_queue.run_once(startup_catchup, when=15, name="startup_catchup")

    # Start OAuth server alongside the bot
    await start_oauth_server()

    logger.info("Assistant bot v5 started (Per-user Google Calendar)!")

    # Use initialize/start/polling manually to stay in the same event loop
    async with app:
        await app.start()
        await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
        # Keep running until interrupted
        import signal
        stop_event = asyncio.Event()

        def _stop(*_):
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                asyncio.get_event_loop().add_signal_handler(sig, _stop)
            except Exception:
                pass

        await stop_event.wait()
        await app.updater.stop()
        await app.stop()


def main():
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()
