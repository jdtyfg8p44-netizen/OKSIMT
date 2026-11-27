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

import telebot
from telebot import types
import requests
from bs4 import BeautifulSoup

# ── CONFIG ──────────────────────────────────────────────────────────────
BOT_TOKEN = "9257344160:AAHqiGOtCJAkXV6Q1qeQLD0e2D-QhOlhzmI"
OWNER_IDS = [8126319504, 5422840524] 

RAVAAN_URL = "https://raavan-leak-osint-pro.vercel.app/650844135/raavan/pro"
TELE_API_URL = "https://tele-to-num-by-dimpiii.vercel.app/api/tele"
TELE_API_KEY = "dimpiii-modz"
DB_PATH = "osint_bot.db"
RATE_LIMIT_SEC = 10

HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "accept-language": "en-IN,en;q=0.9",
    "user-agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Mobile Safari/537.36",
}

TELE_HEADERS = {
    **HEADERS,
    "accept": "application/json, text/plain, */*",
    "referer": "https://tele-to-num-by-dimpiii.vercel.app/",
}

NO_RESULT_MARKERS = ["no results found", "at your request, no results", "no records", "nothing found"]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DOMAIN_RE = re.compile(r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}$")
URL_RE = re.compile(r"^https?://", re.I)
TG_USER_RE = re.compile(r"^@[A-Za-z0-9_]{5,32}$")

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

bot = telebot.TeleBot(BOT_TOKEN)

# ── DATABASE ────────────────────────────────────────────────────────────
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
    if user_id in OWNER_IDS: return True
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

def log_search(user_id, username, query, qtype, status, found_count):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("INSERT INTO searches (user_id, username, query, qtype, status, found_count, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?)",
              (user_id, username, query, qtype, status, found_count, datetime.now()))
    conn.commit()
    conn.close()

# ── LOGIC ───────────────────────────────────────────────────────────────
def classify_query(q: str) -> str:
    q = q.strip()
    if not q: return "unknown"
    if TG_USER_RE.match(q): return "tg_username"
    if URL_RE.match(q): return "url"
    try:
        ipaddress.ip_address(q); return "ip"
    except ValueError: pass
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
    if qtype == "tg_username": return q.lstrip("@")
    return q

def clean_text(text): return re.sub(r'[^\w\s\-\.,:\/@\(\)\[\]]', '', text).strip()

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

def parse_multi_records(html):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer"]): tag.decompose()
    records = []
    blocks = soup.find_all("div", class_="block") or [soup]
    for block in blocks:
        title_el = block.find(class_="block-title")
        source_name = clean_text(title_el.get_text(strip=True)) if title_el else "Data Block"
        record = {"_source": source_name}
        lines = [p.get_text(" ", strip=True) for p in block.find_all("p")] or block.get_text("\n", strip=True).splitlines()
        for line in lines:
            line = clean_text(line)
            if not line: continue
            m = re.match(r'^([A-Za-z][A-Za-z0-9 _\-\.]{1,40}?)\s*[:：]\s*(.*)$', line, re.I)
            if m:
                k, v = m.group(1).strip().lower().replace(" ", "_"), m.group(2).strip()
                record[k] = v
        if len(record) > 1: records.append(record)
    return records

def do_raavan_search(query: str):
    qtype = classify_query(query)
    normalized = normalize_query(query, qtype)
    if not normalized or qtype == "unknown": return None 
    session = requests.Session()
    url = f"{RAVAAN_URL}?query={quote(normalized, safe='')}"
    html, _, err = fetch(session, url)
    if html is None or any(m in html.lower() for m in NO_RESULT_MARKERS): return None
    records = parse_multi_records(html)
    return [{"source": r.get("_source"), "data": {k:v for k,v in r.items() if k!="_source"}} for r in records]

def do_telegram_search(query: str):
    q = query.strip().lstrip("@")
    if not q: return None
    param = "userid" if q.isdigit() and len(q) >= 5 else "username"
    url = f"{TELE_API_URL}?{param}={quote(q)}&key={quote(TELE_API_KEY)}"
    try:
        r = requests.get(url, headers=TELE_HEADERS, timeout=20)
        data = r.json()
        if data.get("status") is True:
            return [{"source": "Telegram", "data": {"tg_id": data.get("tg_id"), "name": data.get("first_name"), "phone": data.get("phone", [])}}]
    except: pass
    return None

# ── BOT HANDLERS ────────────────────────────────────────────────────────
@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    text = (
        "👋 <b>Welcome to Advanced OSINT Bot!</b>\n\n"
        "I search Phone numbers, Emails, IPs, URLs, and Telegram IDs against leaked databases.\n\n"
        "<b>Available Commands:</b>\n"
        "🛡 /num &lt;number&gt; - Check Phone\n"
        "📧 /email &lt;email&gt; - Check Email\n"
        "🌐 /ip &lt;ip&gt; - Check IP\n"
        "🔗 /url &lt;url&gt; - Check URL\n"
        "🌍 /domain &lt;domain&gt; - Check Domain\n"
        "👤 /tg &lt;@username&gt; - Check Telegram\n\n"
        "<i>Just type any query directly and I'll auto-detect it.</i>"
    )
    bot.reply_to(message, text, parse_mode='HTML')

@bot.message_handler(func=lambda message: True)
def handle_text(message):
    user = message.from_user
    if not is_user_allowed(user.id):
        primary_admin = OWNER_IDS[0]
        markup = types.InlineKeyboardMarkup()
        markup.row(types.InlineKeyboardButton("✅ Approve", callback_data=f"appr_{user.id}"), types.InlineKeyboardButton("❌ Reject", callback_data=f"rej_{user.id}"))
        bot.send_message(primary_admin, f"🚨 <b>UNAUTHORIZED ACCESS</b>\n👤 {user.first_name}\n🆔 <code>{user.id}</code>", reply_markup=markup, parse_mode='HTML')
        return bot.reply_to(message, "⛔ <b>Access Denied.</b> Your ID has been sent to Admin.", parse_mode='HTML')

    q = message.text.strip()
    if not q: return
    
    msg = bot.reply_to(message, f"🔍 Searching for {q}...")
    qtype = classify_query(q)
    
    results = {"query": q, "type": qtype, "sources": []}
    
    if qtype in ["num", "email", "url", "domain", "ip"]:
        r = do_raavan_search(q)
        if r: results["sources"].extend(r)
        
    if qtype in ["tg_username", "num"]:
        t = do_telegram_search(q)
        if t: results["sources"].extend(t)

    if not results["sources"]:
        return bot.edit_message_text(f"🚫 <b>No results found</b> for <code>{escape(q)}</code>", message.chat.id, msg.message_id, parse_mode='HTML')

    json_str = json.dumps(results, indent=2, ensure_ascii=False)
    if len(json_str) > 3500: json_str = json_str[:3400] + "\n...\n(Truncated)"
    
    bot.edit_message_text(f"✅ <b>OSINT Result for</b> <code>{escape(q)}</code>\n<pre><code class=\"language-json\">{escape(json_str)}</code></pre>", message.chat.id, msg.message_id, parse_mode='HTML')

@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    if call.from_user.id not in OWNER_IDS:
        return bot.answer_callback_query(call.id, "⛔ Only Admin!")
    
    action, user_id = call.data.split("_")
    user_id = int(user_id)
    
    if action == "appr":
        try:
            chat = bot.get_chat(user_id)
            add_user(user_id, chat.username, chat.first_name)
            bot.edit_message_text(f"✅ Approved <code>{user_id}</code>", call.message.chat.id, call.message.message_id, parse_mode='HTML')
            bot.send_message(user_id, "✅ <b>Access Granted!</b> You can now use the bot.", parse_mode='HTML')
        except Exception as e:
            bot.answer_callback_query(call.id, f"Error: {e}")
            
    elif action == "rej":
        bot.edit_message_text(f"❌ Rejected <code>{user_id}</code>", call.message.chat.id, call.message.message_id, parse_mode='HTML')

if __name__ == '__main__':
    init_db()
    print("[*] Bot is running...")
    bot.infinity_polling()
