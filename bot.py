#!/usr/bin/env python3
import logging
import os
import re
import json
import csv
import io
import time
import sqlite3
import ipaddress
from datetime import datetime
from urllib.parse import quote
from html import escape

from telegram import Update, InlineQueryResultArticle, InputTextMessageContent, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, InlineQueryHandler,
    ContextTypes, filters, CallbackQueryHandler
)
from telegram.constants import ParseMode

import requests
from bs4 import BeautifulSoup

# ── CONFIG ──────────────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "9257344160:AAHqiGOtCJAkXV6Q1qeQLD0e2D-QhOlhzmI")

# 🔥 YAHAN TERE DONO OWNER IDS DAAL DIYE HAIN
OWNER_IDS = [8126319504, 5422840524] 

RAVAAN_URL = "https://raavan-leak-osint-pro.vercel.app/650844135/raavan/pro"
TELE_API_URL = "https://tele-to-num-by-dimpiii.vercel.app/api/tele"
TELE_API_KEY = "dimpiii-modz"
DB_PATH = "osint_bot.db"
RATE_LIMIT_SEC = 10

HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "accept-language": "en-IN,en;q=0.9",
    "dnt": "1",
    "priority": "u=0, i",
    "sec-ch-ua": '"Chromium";v="154", "Quetta";v="154", "Not A(Brand";v="99"',
    "sec-ch-ua-mobile": "?1",
    "sec-ch-ua-platform": '"Android"',
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "sec-fetch-user": "?1",
    "sec-gpc": "1",
    "upgrade-insecure-requests": "1",
    "user-agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Mobile Safari/537.36",
}

TELE_HEADERS = {
    **HEADERS,
    "accept": "application/json, text/plain, */*",
    "referer": "https://tele-to-num-by-dimpiii.vercel.app/",
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}

NO_RESULT_MARKERS = ["no results found", "at your request, no results", "no records", "nothing found"]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DOMAIN_RE = re.compile(r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}$")
URL_RE = re.compile(r"^https?://", re.I)
TG_USER_RE = re.compile(r"^@[A-Za-z0-9_]{5,32}$")

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ── DATABASE (USERS & LOGS) ─────────────────────────────────────────────
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    date_added DATETIME)''')
    c.execute('''CREATE TABLE IF NOT EXISTS searches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
                    query TEXT, qtype TEXT, status TEXT, found_count INTEGER, timestamp DATETIME)''')
    conn.commit()
    conn.close()

def is_user_allowed(user_id):
    if user_id in OWNER_IDS: return True  # Owner bypass
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,))
    res = c.fetchone()
    conn.close()
    return bool(res)

def add_user(user_id, username, first_name):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users (user_id, username, first_name, date_added) VALUES (?, ?, ?, ?)",
              (user_id, username, first_name, datetime.now()))
    conn.commit()
    conn.close()

def remove_user(user_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()

def get_all_users():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT user_id, username, first_name FROM users")
    rows = c.fetchall()
    conn.close()
    return rows

def log_search(user_id, username, query, qtype, status, found_count):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("INSERT INTO searches (user_id, username, query, qtype, status, found_count, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?)",
              (user_id, username, query, qtype, status, found_count, datetime.now()))
    conn.commit()
    conn.close()

# ── CORE PARSER (RAAVAN & TELEGRAM) ─────────────────────────────────────
def classify_query(q: str) -> str:
    q = q.strip()
    if not q: return "unknown"
    if TG_USER_RE.match(q): return "tg_username"
    if URL_RE.match(q): return "url"
    try:
        ipaddress.ip_address(q); return "ip"
    except ValueError:
        pass
    if EMAIL_RE.match(q): return "email"
    digits = re.sub(r"[^\d]", "", q)
    if digits and 6 <= len(digits) <= 15 and re.fullmatch(r"[\d\s\-\+\(\)]+", q): return "num"
    if DOMAIN_RE.match(q): return "domain"
    return "unknown"

def normalize_query(q: str, qtype: str) -> str:
    q = q.strip()
    if qtype == "num":
        digits = re.sub(r"\D", "", q)
        if len(digits) == 10: digits = "91" + digits
        return digits
    if qtype == "tg_username":
        return q.lstrip("@")
    return q

def clean_text(text):
    return re.sub(r'[^\w\s\-\.,:\/@\(\)\[\]]', '', text).strip()

def fetch(session, url, timeout=25, retries=3):
    last = None
    for a in range(1, retries + 1):
        try:
            r = session.get(url, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            return r.text, r.url, None
        except requests.RequestException as e:
            last = str(e)
            if a < retries: time.sleep(1.5 * a)
    return None, url, last

def parse_multi_records(html, debug=False):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer"]):
        tag.decompose()

    records = []
    blocks = soup.find_all("div", class_="block")
    if not blocks:
        blocks = soup.find_all(["p", "div"], class_=lambda c: c and ('block' in c or 'text' in c))
    if not blocks:
        blocks = [soup]

    for block in blocks:
        title_el = block.find(class_="block-title")
        if not title_el:
            prev = block.find_previous_sibling()
            if prev and prev.name in ["h1", "h2", "h3", "h4", "div"]:
                title_el = prev
                
        source_name = "General"
        if title_el:
            raw_title = title_el.get_text(strip=True)
            source_name = clean_text(raw_title)
            if not source_name: source_name = "Data Block"

        record = {"_source": source_name}
        lines = []
        ps = block.find_all("p")
        if ps:
            for p in ps: lines.append(p.get_text(" ", strip=True))
        else:
            lines = block.get_text("\n", strip=True).splitlines()

        for line in lines:
            line = line.strip()
            if not line or "Table of Contents" in line or "Indian Mobile Numbers" in line: continue
            line = clean_text(line)
            if not line: continue

            m = re.match(r'^([A-Za-z][A-Za-z0-9 _\-\.]{1,40}?)\s*[:：]\s*(.*)$', line, re.I)
            if m:
                k = m.group(1).strip().lower().replace(" ", "_")
                v = m.group(2).strip()
                if k in record and k != "_source":
                    idx = 2
                    while f"{k}_{idx}" in record: idx += 1
                    k = f"{k}_{idx}"
                record[k] = v
            else:
                keys = [k for k in record.keys() if k != "_source"]
                if keys:
                    last_k = keys[-1]
                    if len(record[last_k]) < 200 and not line.startswith("Telephone"):
                         record[last_k] += " " + line

        if len(record) > 1: records.append(record)

    deduped = []
    seen = set()
    for r in records:
        sig = json.dumps(r, sort_keys=True)
        if sig not in seen:
            seen.add(sig)
            deduped.append(r)
    return deduped

def do_raavan_search(query: str):
    qtype = classify_query(query)
    normalized = normalize_query(query, qtype)
    if not normalized or qtype == "unknown": return None 

    session = requests.Session()
    url = f"{RAVAAN_URL}?query={quote(normalized, safe='')}"
    html, final_url, err = fetch(session, url)
    
    if html is None: return {"source_name": "Raavan Database", "status": "error", "error": err, "data": []}
    low = html.lower()
    if any(m in low for m in NO_RESULT_MARKERS): return {"source_name": "Raavan Database", "status": "no_results", "data": []}

    records = parse_multi_records(html)
    if not records: return {"source_name": "Raavan Database", "status": "unknown", "data": []}

    clean_records = [{"source": r.get("_source", "General"), "data": {k:v for k,v in r.items() if k!="_source"}} for r in records]
    return {"source_name": "Raavan Database", "status": "found", "data": clean_records}

def do_telegram_search(query: str):
    q = query.strip().lstrip("@")
    if not q: return None

    param = "userid" if q.isdigit() and len(q) >= 5 else "username"
    url = f"{TELE_API_URL}?{param}={quote(q)}&key={quote(TELE_API_KEY)}"

    session = requests.Session()
    try:
        r = session.get(url, headers=TELE_HEADERS, timeout=20)
        data = r.json()
    except Exception as e:
        return {"source_name": "Telegram API", "status": "error", "error": str(e), "data": []}

    if isinstance(data, dict) and data.get("status") is True:
        tg_data = {"tg_id": data.get("tg_id"), "first_name": data.get("first_name"), "username": data.get("username"), "phone": data.get("phone", [])}
        return {"source_name": "Telegram API (Dimpiii)", "status": "found", "data": [{"source": "Telegram", "data": tg_data}]}

    return {"source_name": "Telegram API (Dimpiii)", "status": "not_found", "error": data.get("error", "Not found"), "data": []}

# ── UI FORMATTERS ───────────────────────────────────────────────────────
def format_aesthetic_json(combined_result):
    query = combined_result["query"]
    qtype = combined_result["query_type"]
    sources_list = []

    if combined_result.get("raavan") and combined_result["raavan"]["status"] == "found":
        sources_list.extend(combined_result["raavan"]["data"])
    if combined_result.get("telegram") and combined_result["telegram"]["status"] == "found":
        sources_list.extend(combined_result["telegram"]["data"])

    if not sources_list:
        errors = []
        if combined_result.get("raavan") and combined_result["raavan"].get("error"): errors.append(combined_result["raavan"]["error"])
        if combined_result.get("telegram") and combined_result["telegram"].get("error"): errors.append(combined_result["telegram"]["error"])
        err_str = " | ".join(errors) if errors else "No data found"
        return f"🚫 <b>No results found</b> for <code>{escape(query)}</code>\n\n<i>{escape(err_str)}</i>"

    output_dict = {"query": query, "type": qtype, "status": "success", "sources": sources_list}
    json_str = json.dumps(output_dict, indent=2, ensure_ascii=False)
    
    if len(json_str) > 3500:
        json_str = json_str[:3400] + "\n ... \n}\n\n(Truncated. Use /export for full file.)"

    return f"✅ <b>OSINT Result for</b> <code>{escape(query)}</code>\n<pre><code class=\"language-json\">{escape(json_str)}</code></pre>"

def format_help_menu():
    return (
        "👋 <b>Welcome to Advanced OSINT Bot!</b>\n\n"
        "I search Phone numbers, Emails, IPs, URLs, and Telegram IDs against leaked databases.\n\n"
        "<b>Available Commands:</b>\n"
        "🛡 <code>/num</code> &lt;number&gt; - Check Phone\n"
        "📧 <code>/email</code> &lt;email&gt; - Check Email\n"
        "🌐 <code>/ip</code> &lt;ip&gt; - Check IP\n"
        "🔗 <code>/url</code> &lt;url&gt; - Check URL\n"
        "🌍 <code>/domain</code> &lt;domain&gt; - Check Domain\n"
        "👤 <code>/tg</code> &lt;@username / id&gt; - Check Telegram\n"
        "📥 <code>/export</code> - Export last result\n\n"
        "<i>Just type any query directly and I'll auto-detect it.</i>"
    )

# ── ROUTING & HANDLERS ──────────────────────────────────────────────────
def rate_limit_check(user_id):
    now = time.time()
    if not hasattr(rate_limit_check, "users"): rate_limit_check.users = {}
    if now - rate_limit_check.users.get(user_id, 0) < RATE_LIMIT_SEC: return False
    rate_limit_check.users[user_id] = now
    return True

async def handle_query(update: Update, context: ContextTypes.DEFAULT_TYPE, query_text: str, forced_type: str = None):
    user = update.effective_user
    
    if not is_user_allowed(user.id):
        # Send alert to the FIRST Owner in the list for approval
        primary_admin = OWNER_IDS[0]
        admin_msg = (
            f"🚨 <b>UNAUTHORIZED ACCESS ATTEMPT</b>\n\n"
            f"👤 Name: <b>{user.first_name}</b>\n"
            f"🆔 ID: <code>{user.id}</code>\n"
            f"🔗 Username: @{user.username or 'None'}\n\n"
            f"<i>Do you want to grant access?</i>"
        )
        await context.bot.send_message(
            chat_id=primary_admin, 
            text=admin_msg, 
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Approve", callback_data=f"appr_{user.id}"),
                InlineKeyboardButton("❌ Reject", callback_data=f"rej_{user.id}")
            ]])
        )
        return await update.message.reply_text("⛔ <b>Access Denied.</b>\nYour ID has been sent to the Admin for approval. Please wait.", parse_mode=ParseMode.HTML)

    if not rate_limit_check(user.id):
        return await update.message.reply_text(f"⏳ Slow down. Wait {RATE_LIMIT_SEC} seconds.")

    msg = await update.message.reply_text(f"🔍 Searching for {query_text}...")
    
    qtype = forced_type or classify_query(query_text)
    combined_result = {"query": query_text, "query_type": qtype, "raavan": None, "telegram": None}

    if qtype in ["num", "email", "url", "domain", "ip"]:
        combined_result["raavan"] = do_raavan_search(query_text)
    
    if qtype in ["tg_username", "num"] or forced_type == "tg_username":
        combined_result["telegram"] = do_telegram_search(query_text)

    log_search(user.id, user.username or user.first_name, query_text, qtype, "found", 1 if (combined_result["raavan"] or combined_result["telegram"]) else 0)
    
    if not hasattr(export_cmd, "cache"): export_cmd.cache = {}
    export_cmd.cache[user.id] = combined_result

    formatted = format_aesthetic_json(combined_result)
    
    keyboard = None
    if combined_result["raavan"] or combined_result["telegram"]:
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("📥 Download CSV Data", callback_data="export_csv")]])

    try:
        await msg.edit_text(formatted, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    except Exception as e:
        logger.error(f"Telegram error: {e}")
        await msg.edit_text("⚠️ An error occurred while formatting the message.")

# ── COMMANDS ────────────────────────────────────────────────────────────
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(format_help_menu(), parse_mode=ParseMode.HTML)

async def export_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not hasattr(export_cmd, "cache"): export_cmd.cache = {}
    if user_id not in export_cmd.cache:
        return await update.message.reply_text("⚠️ No recent results to export. Do a search first.")
    
    combined = export_cmd.cache[user_id]
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["source", "key", "value"])
    
    for k in ["raavan", "telegram"]:
        res = combined.get(k)
        if res and res["status"] == "found":
            for rec in res["data"]:
                src = rec["source"]
                for field_key, field_val in rec["data"].items():
                    writer.writerow([src, field_key, field_val])
    
    csv_bytes = output.getvalue().encode("utf-8")
    output.close()
    await update.message.reply_document(document=io.BytesIO(csv_bytes), filename=f"osint_{combined.get('query', 'result')}.csv")

async def export_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    
    if not hasattr(export_cmd, "cache") or user_id not in export_cmd.cache:
        return await query.message.reply_text("⚠️ Session expired. Search again.")
        
    combined = export_cmd.cache[user_id]
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["source", "key", "value"])
    
    for k in ["raavan", "telegram"]:
        res = combined.get(k)
        if res and res["status"] == "found":
            for rec in res["data"]:
                src = rec["source"]
                for field_key, field_val in rec["data"].items():
                    writer.writerow([src, field_key, field_val])
    
    csv_bytes = output.getvalue().encode("utf-8")
    output.close()
    await query.message.reply_document(document=io.BytesIO(csv_bytes), filename=f"osint_{combined.get('query', 'result')}.csv")

# ── ADMIN CALLBACKS ─────────────────────────────────────────────────────
async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    admin_id = query.from_user.id

    if admin_id not in OWNER_IDS:
        return await query.answer("⛔ Only Admin can do this!", show_alert=True)

    action, user_id = data.split("_")
    user_id = int(user_id)

    if action == "appr":
        try:
            chat = await context.bot.get_chat(user_id)
            add_user(user_id, chat.username, chat.first_name)
            await query.edit_message_text(f"✅ User <code>{user_id}</code> ({chat.first_name}) has been approved.")
            await context.bot.send_message(chat_id=user_id, text="✅ <b>Access Granted!</b>\n\nYou can now use the bot. Send /start to begin.", parse_mode=ParseMode.HTML)
        except Exception as e:
            await query.edit_message_text(f"⚠️ Failed to add user: {e}")
            
    elif action == "rej":
        await query.edit_message_text(f"❌ User <code>{user_id}</code> rejected.")
        try:
            await context.bot.send_message(chat_id=user_id, text="❌ <b>Access Denied.</b>\n\nYour request to use the bot was rejected by the Admin.", parse_mode=ParseMode.HTML)
        except: pass

# ── ADMIN COMMANDS ──────────────────────────────────────────────────────
async def adduser_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in OWNER_IDS: return
    if not context.args: return await update.message.reply_text("Usage: /add <user_id>")
    try:
        uid = int(context.args[0])
        chat = await context.bot.get_chat(uid)
        add_user(uid, chat.username, chat.first_name)
        await update.message.reply_text(f"✅ Added <code>{uid}</code> ({chat.first_name}).", parse_mode=ParseMode.HTML)
    except Exception as e:
        await update.message.reply_text(f"⚠️ Error: {e}")

async def deluser_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in OWNER_IDS: return
    if not context.args: return await update.message.reply_text("Usage: /del <user_id>")
    try:
        uid = int(context.args[0])
        remove_user(uid)
        await update.message.reply_text(f"✅ Removed <code>{uid}</code> from whitelist.", parse_mode=ParseMode.HTML)
    except Exception as e:
        await update.message.reply_text(f"⚠️ Error: {e}")

async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in OWNER_IDS: return
    users = get_all_users()
    if not users: return await update.message.reply_text("No users in whitelist.")
    
    text = "👥 <b>Whitelisted Users:</b>\n\n"
    for uid, uname, fname in users:
        text += f"• <code>{uid}</code> - {fname} (@{uname or 'None'})\n"
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)

# ── INPUT HANDLERS ──────────────────────────────────────────────────────
async def num_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args: return await update.message.reply_text("Usage: /num 919811456510")
    await handle_query(update, context, context.args[0], forced_type="num")

async def email_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args: return await update.message.reply_text("Usage: /email name@example.com")
    await handle_query(update, context, context.args[0], forced_type="email")

async def ip_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args: return await update.message.reply_text("Usage: /ip 8.8.8.8")
    await handle_query(update, context, context.args[0], forced_type="ip")

async def url_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args: return await update.message.reply_text("Usage: /url https://example.com")
    await handle_query(update, context, context.args[0], forced_type="url")

async def domain_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args: return await update.message.reply_text("Usage: /domain example.com")
    await handle_query(update, context, context.args[0], forced_type="domain")

async def tg_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args: return await update.message.reply_text("Usage: /tg @username or 8126319504")
    await handle_query(update, context, context.args[0], forced_type="tg_username")

async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    if not text or text.startswith("/"): return
    await handle_query(update, context, text)

async def inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.inline_query.query.strip()
    if not query or not is_user_allowed(update.effective_user.id): return
    
    results = [
        InlineQueryResultArticle(
            id="search",
            title=f"Search OSINT for: {query}",
            description="Click to run search in chat",
            input_message_content=InputTextMessageContent(message_text=f"🔍 Running OSINT on {query}...")
        )
    ]
    await update.inline_query.answer(results, cache_time=0)

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error(f"Exception: {context.error}")
    if "Message is not modified" in str(context.error): return
    if isinstance(update, Update) and update.effective_message:
        try: await update.effective_message.reply_text("⚠️ An error occurred. Please try again.")
        except: pass

async def set_commands(app: Application):
    commands = [
        BotCommand("start", "Start the bot"),
        BotCommand("num", "Check Phone Number"),
        BotCommand("email", "Check Email Address"),
        BotCommand("ip", "Check IP Address"),
        BotCommand("url", "Check URL"),
        BotCommand("domain", "Check Domain"),
        BotCommand("tg", "Check Telegram Info"),
        BotCommand("export", "Export last result to CSV"),
        BotCommand("help", "Show help"),
    ]
    await app.bot.set_my_commands(commands)

def main():
    init_db()
    print("[*] Starting Bot...")
    
    app = Application.builder().token(BOT_TOKEN).build()

    # User Commands
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", start_cmd))
    app.add_handler(CommandHandler("num", num_cmd))
    app.add_handler(CommandHandler("email", email_cmd))
    app.add_handler(CommandHandler("ip", ip_cmd))
    app.add_handler(CommandHandler("url", url_cmd))
    app.add_handler(CommandHandler("domain", domain_cmd))
    app.add_handler(CommandHandler("tg", tg_cmd))
    app.add_handler(CommandHandler("export", export_cmd))
    
    # Admin Commands
    app.add_handler(CommandHandler("add", adduser_cmd))
    app.add_handler(CommandHandler("del", deluser_cmd))
    app.add_handler(CommandHandler("users", users_cmd))
    
    # Callbacks
    app.add_handler(CallbackQueryHandler(export_callback, pattern="^export_csv$"))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern="^(appr|rej)_"))
    
    # Text & Inline
    app.add_handler(InlineQueryHandler(inline_query))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    
    app.add_error_handler(error_handler)
    app.post_init = set_commands

    print("[*] Bot is running...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
