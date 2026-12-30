import asyncio
import json
import logging
import os
import random
import re
import time
import requests
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ──────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN") or "9265119387:AAGGwYsBg6EgP8Ncp8Vs2hXSEDYIgWcf6mA"
ADMIN_ID = 1922522807

API_BASE_URL = "https://api.famepilot.com"
WEB_BASE_URL = "https://rewards.naturalicecreams.in"
LOYALTY_DOMAIN = "rewards.naturalicecreams.in"
DEVICE_ID = "ccb726c1-e27a-485f-a764-a83912b8d822"

# Next.js Server Action IDs
NEXT_ACTION_INIT = "00fedc5343ae67308eccb67274cdb3581025906338"     # Start game -> returns session
NEXT_ACTION_SUBMIT = "40c446939f8f8f7f1b839e861e9d4af703a1af6bb9"  # Submit score with session

ROUTER_STATE_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%22(app)%22%2C%7B%22children%22%3A"
    "%5B%22play%22%2C%7B%22children%22%3A%5B%22game%22%2C%7B%22children%22%3A"
    "%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%2C162%5D%7D%2Cnull%2Cnull%2C98%5D"
    "%7D%2Cnull%2Cnull%2C98%5D%7D%2Cnull%2Cnull%2C66%5D%7D%2Cnull%2Cnull%2C18%5D"
)

USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/27.0 "
    "Mobile/15E148 Safari/604.1 Brave"
)

COMMON_API_HEADERS = {
    "Accept": "*/*",
    "Content-Type": "application/json",
    "Origin": WEB_BASE_URL,
    "X-Loyalty-Domain": LOYALTY_DOMAIN,
    "User-Agent": USER_AGENT,
    "Accept-Language": "en-IN,en;q=0.9",
}

PHONE, OTP = range(2)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────
# Admin Only Decorator
# ──────────────────────────────────────────────
def admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id if update.effective_user else None
        if user_id != ADMIN_ID:
            if update.message:
                await update.message.reply_text(
                    "⛔ *Access Denied*\nThis bot is private and restricted to the administrator.",
                    parse_mode=ParseMode.MARKDOWN,
                )
            elif update.callback_query:
                await update.callback_query.answer("Access Denied.", show_alert=True)
            return (
                ConversationHandler.END
                if func.__name__ in ("start", "receive_phone", "receive_otp")
                else None
            )
        return await func(update, context)

    wrapper.__name__ = func.__name__
    return wrapper


# ──────────────────────────────────────────────
# Balanced & Legit Score Generator (100 < score < 110)
# ──────────────────────────────────────────────
def generate_stats() -> dict:
    """
    Points: scoop=1, gold=2, coal=-1.5, serve=10.
    Keeps serves low (3-4) and lets scoops/golds carry the score to 100-110
    so the stat distribution looks like a real skilled playthrough.
    """
    while True:
        serves = random.randint(3, 4)
        coal_hits = random.randint(1, 4)
        golds = random.randint(8, 16)

        target_score = random.uniform(100.5, 109.5)
        base = serves * 10 + golds * 2 - coal_hits * 1.5

        scoops_needed = target_score - base
        scoops = int(round(scoops_needed))

        if not (20 <= scoops <= 55):
            continue

        actual_score = round(scoops + golds * 2 - coal_hits * 1.5 + serves * 10, 1)
        if 100 < actual_score < 110:
            return {
                "score": actual_score,
                "scoops": scoops,
                "golds": golds,
                "coal_hits": coal_hits,
                "serves": serves,
                "top_streak": random.randint(3, min(max(scoops // 4, 3), 8)),
                "misses": random.randint(25, 45),
            }


# ──────────────────────────────────────────────
# FamePilot API Helpers
# ──────────────────────────────────────────────
def send_otp(phone: str) -> dict:
    resp = requests.post(
        f"{API_BASE_URL}/loyalty/public/otp/",
        json={"phone": phone},
        headers=COMMON_API_HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def verify_otp(phone: str, otp: str) -> dict:
    resp = requests.post(
        f"{API_BASE_URL}/loyalty/public/verify/",
        json={"phone": phone, "otp": otp, "consent": True},
        headers=COMMON_API_HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def get_home(token: str) -> dict:
    headers = {
        **COMMON_API_HEADERS,
        "X-Device-Id": DEVICE_ID,
        "Authorization": f"Bearer {token}",
    }
    resp = requests.get(
        f"{API_BASE_URL}/loyalty/public/home/",
        headers=headers,
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def extract_home_fields(home: dict) -> tuple:
    phone = None
    value_rupees = None

    def search(obj):
        nonlocal phone, value_rupees
        if isinstance(obj, dict):
            if phone is None and "phone" in obj:
                phone = obj["phone"]
            if value_rupees is None and "value_rupees" in obj:
                value_rupees = obj["value_rupees"]
            for v in obj.values():
                search(v)
        elif isinstance(obj, list):
            for item in obj:
                search(item)

    search(home)
    return phone, value_rupees


# ──────────────────────────────────────────────
# Next.js Game Helpers
# ──────────────────────────────────────────────
def _find_key_recursive(obj, key: str):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            found = _find_key_recursive(v, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_key_recursive(item, key)
            if found is not None:
                return found
    return None


def _parse_next_response(text: str) -> dict:
    combined = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        _, _, json_part = line.partition(":")
        try:
            obj = json.loads(json_part.strip())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            combined.update(obj)

    if combined.get("ok") is False:
        code = combined.get("code", "unknown")
        msg = combined.get("message", "Unknown error")
        raise RuntimeError(f"Server rejected request ({code}): {msg}")

    return combined


def _play_game_request(token: str, action_id: str, payload: list) -> str:
    headers = {
        "Host": LOYALTY_DOMAIN,
        "Cookie": f"loyalty_device={DEVICE_ID}; loyalty_token={token}",
        "Accept": "text/x-component",
        "Content-Type": "text/plain;charset=UTF-8",
        "Sec-Fetch-Site": "same-origin",
        "Origin": WEB_BASE_URL,
        "Next-Router-State-Tree": ROUTER_STATE_TREE,
        "Sec-Fetch-Mode": "cors",
        "User-Agent": USER_AGENT,
        "Next-Action": action_id,
        "Sec-Fetch-Dest": "empty",
        "Accept-Language": "en-IN,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
    }
    body = json.dumps(payload, separators=(",", ":"))
    resp = requests.post(
        f"{WEB_BASE_URL}/play/game",
        data=body,
        headers=headers,
        timeout=15,
    )
    resp.raise_for_status()
    return resp.text


def start_game_session(token: str) -> str:
    """Step 1: Get a new game session."""
    text = _play_game_request(token, NEXT_ACTION_INIT, [])
    combined = _parse_next_response(text)
    session = _find_key_recursive(combined, "session")
    if not session:
        match = re.search(r'"session"\s*:\s*"([^"]+)"', text)
        if match:
            session = match.group(1)
    if not session:
        raise RuntimeError("Could not extract session from init response.")
    return session


def submit_score(token: str, session: str, stats: dict) -> dict:
    """Step 2: Submit score after waiting the required play duration."""
    payload = [
        {
            "score": stats["score"],
            "scoops": stats["scoops"],
            "golds": stats["golds"],
            "coal_hits": stats["coal_hits"],
            "serves": stats["serves"],
            "top_streak": stats["top_streak"],
            "misses": stats["misses"],
            "session": session,
        }
    ]
    text = _play_game_request(token, NEXT_ACTION_SUBMIT, payload)
    return _parse_next_response(text)


def run_single_round(token: str) -> dict:
    """
    Starts a session, waits 30.5–32.0 seconds (matching the 30s game timer),
    generates natural stats, and submits the score.
    """
    session = start_game_session(token)
    time.sleep(random.uniform(30.5, 32.0))
    stats = generate_stats()
    submit_score(token, session, stats)
    return stats


# ──────────────────────────────────────────────
# UI Helpers
# ──────────────────────────────────────────────
def main_menu_keyboard():
    keyboard = [
        [
            InlineKeyboardButton("🎮 Play Round", callback_data="btn_play"),
            InlineKeyboardButton("💰 Check Value", callback_data="btn_value"),
        ],
        [
            InlineKeyboardButton("🚀 Start Auto", callback_data="btn_auto"),
            InlineKeyboardButton("🛑 Stop Auto", callback_data="btn_stop"),
        ],
        [
            InlineKeyboardButton("📊 Status", callback_data="btn_status"),
        ],
    ]
    return InlineKeyboardMarkup(keyboard)


def format_stats_card(stats: dict) -> str:
    return (
        "🎯 *Round Result*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🏆 *Score:* `{stats['score']}`\n"
        f"🍨 *Scoops:* `{stats['scoops']}`\n"
        f"🥇 *Golds:* `{stats['golds']}`\n"
        f"🪨 *Coal Hits:* `{stats['coal_hits']}`\n"
        f"🍦 *Serves:* `{stats['serves']}`\n"
        f"🔥 *Top Streak:* `{stats['top_streak']}`\n"
        f"❌ *Misses:* `{stats['misses']}`"
    )


# ──────────────────────────────────────────────
# Fast Auto-Farm Loop (>20 rounds/hour)
# ──────────────────────────────────────────────
async def auto_farm_loop(app: Application, chat_id: int):
    """
    Continuously runs rounds while auto_farm is True.
    Each round waits ~31s + short cooldown (~35s total), yielding ~55-60 rounds/hour.
    """
    data = app.bot_data
    while data.get("auto_farm", False):
        token = data.get("token")
        if not token:
            await app.bot.send_message(
                chat_id=chat_id,
                text="⚠️ *Auto Farm stopped:* No active token. Please /start again.",
                parse_mode=ParseMode.MARKDOWN,
            )
            data["auto_farm"] = False
            break

        try:
            stats = await asyncio.to_thread(run_single_round, token)
            data["rounds_done"] = data.get("rounds_done", 0) + 1
            await app.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"🤖 *Auto Round #{data['rounds_done']} Completed*\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"🏆 *Score:* `{stats['score']}`\n"
                    f"🍨 *Scoops:* `{stats['scoops']}` | 🥇 *Golds:* `{stats['golds']}`\n"
                    f"🍦 *Serves:* `{stats['serves']}` | 🪨 *Coal:* `{stats['coal_hits']}`\n\n"
                    "⚡ Next round starting shortly..."
                ),
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception as e:
            logger.exception("Auto farm round failed")
            await app.bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ *Auto Round Failed:* `{e}`",
                parse_mode=ParseMode.MARKDOWN,
            )
            if "implausible" in str(e).lower() or "tomorrow" in str(e).lower():
                data["auto_farm"] = False
                await app.bot.send_message(
                    chat_id=chat_id,
                    text="🛑 *Auto Farm stopped due to server limit.* Try again tomorrow.",
                    parse_mode=ParseMode.MARKDOWN,
                )
                break

        cooldown = random.randint(2, 4)
        for _ in range(cooldown):
            if not data.get("auto_farm", False):
                break
            await asyncio.sleep(1)

    await app.bot.send_message(
        chat_id=chat_id,
        text="🛑 *Auto Farm Stopped.*",
        parse_mode=ParseMode.MARKDOWN,
    )


# ──────────────────────────────────────────────
# Telegram Handlers
# ──────────────────────────────────────────────
@admin_only
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 *Welcome to Naturals Auto Bot*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Please send your *phone number* (e.g. `9876543210`) to begin:",
        parse_mode=ParseMode.MARKDOWN,
    )
    return PHONE


@admin_only
async def receive_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    phone = update.message.text.strip()
    if not phone.lstrip("+").isdigit() or len(phone.lstrip("+")) < 10:
        await update.message.reply_text("❌ Invalid phone number. Try again:")
        return PHONE

    context.user_data["phone"] = phone
    try:
        await asyncio.to_thread(send_otp, phone)
        await update.message.reply_text(
            f"📲 *OTP Sent* to `{phone}`\n\nPlease send the OTP you received:",
            parse_mode=ParseMode.MARKDOWN,
        )
        return OTP
    except Exception as e:
        logger.exception("OTP send failed")
        await update.message.reply_text(f"❌ Failed to send OTP: `{e}`", parse_mode=ParseMode.MARKDOWN)
        return ConversationHandler.END


@admin_only
async def receive_otp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    otp = update.message.text.strip()
    phone = context.user_data.get("phone")
    if not phone:
        await update.message.reply_text("Session expired. Please /start again.")
        return ConversationHandler.END

    try:
        result = await asyncio.to_thread(verify_otp, phone, otp)
    except Exception as e:
        await update.message.reply_text(f"❌ Verification failed: `{e}`", parse_mode=ParseMode.MARKDOWN)
        return ConversationHandler.END

    token = None
    if isinstance(result, dict):
        token = result.get("token") or result.get("access")
        if not token and isinstance(result.get("data"), dict):
            token = result["data"].get("token")

    if not token:
        await update.message.reply_text("❌ No token found in verification response.")
        return ConversationHandler.END

    context.user_data["token"] = token
    context.application.bot_data["token"] = token
    context.application.bot_data["admin_chat_id"] = update.effective_chat.id

    try:
        home = await asyncio.to_thread(get_home, token)
        user_phone, value_rupees = extract_home_fields(home)
        await update.message.reply_text(
            "✅ *Account Connected*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📱 *Phone:* `{user_phone}`\n"
            f"💰 *Balance:* ₹`{value_rupees}`\n\n"
            "Use the menu below to control the bot:",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_keyboard(),
        )
    except Exception as e:
        await update.message.reply_text(
            f"✅ Verified, but could not fetch balance: `{e}`",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_keyboard(),
        )

    return ConversationHandler.END


@admin_only
async def value_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    token = context.user_data.get("token") or context.application.bot_data.get("token")
    if not token:
        await update.message.reply_text("⚠️ Please /start and verify first.")
        return

    msg = await update.message.reply_text("🔍 Fetching current value...")
    try:
        home = await asyncio.to_thread(get_home, token)
        user_phone, value_rupees = extract_home_fields(home)
        await msg.edit_text(
            "💰 *Current Account Value*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📱 *Phone:* `{user_phone}`\n"
            f"💵 *Value:* ₹`{value_rupees}`",
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception as e:
        await msg.edit_text(f"❌ Failed to fetch value: `{e}`", parse_mode=ParseMode.MARKDOWN)


@admin_only
async def play_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    token = context.user_data.get("token") or context.application.bot_data.get("token")
    if not token:
        await update.message.reply_text("⚠️ Please /start and verify first.")
        return

    msg = await update.message.reply_text(
        "🎮 *Playing round...*\n⏳ Waiting ~31 seconds for valid play time...",
        parse_mode=ParseMode.MARKDOWN,
    )
    try:
        stats = await asyncio.to_thread(run_single_round, token)
        await msg.edit_text(format_stats_card(stats), parse_mode=ParseMode.MARKDOWN)
    except Exception as e:
        await msg.edit_text(f"❌ Round failed: `{e}`", parse_mode=ParseMode.MARKDOWN)


@admin_only
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    token = context.user_data.get("token") or context.application.bot_data.get("token")
    if not token:
        await query.message.reply_text("⚠️ Please /start and verify first.")
        return

    chat_id = query.message.chat_id

    if query.data == "btn_value":
        try:
            home = await asyncio.to_thread(get_home, token)
            user_phone, value_rupees = extract_home_fields(home)
            await query.message.reply_text(
                "💰 *Current Account Value*\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"📱 *Phone:* `{user_phone}`\n"
                f"💵 *Value:* ₹`{value_rupees}`",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception as e:
            await query.message.reply_text(f"❌ Failed to fetch value: `{e}`", parse_mode=ParseMode.MARKDOWN)

    elif query.data == "btn_play":
        await query.message.reply_text(
            "🎮 *Playing round...*\n⏳ Waiting ~31 seconds...",
            parse_mode=ParseMode.MARKDOWN,
        )
        try:
            stats = await asyncio.to_thread(run_single_round, token)
            await query.message.reply_text(format_stats_card(stats), parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            await query.message.reply_text(f"❌ Round failed: `{e}`", parse_mode=ParseMode.MARKDOWN)

    elif query.data == "btn_auto":
        if context.application.bot_data.get("auto_farm", False):
            await query.message.reply_text("🔄 *Auto Farm is already running.*", parse_mode=ParseMode.MARKDOWN)
            return
        context.application.bot_data["auto_farm"] = True
        context.application.bot_data["rounds_done"] = 0
        await query.message.reply_text(
            "🚀 *Auto Farm Started!*\n"
            "Each round waits ~31s (server-valid play time) and fires continuously.",
            parse_mode=ParseMode.MARKDOWN,
        )
        asyncio.create_task(auto_farm_loop(context.application, chat_id))

    elif query.data == "btn_stop":
        if not context.application.bot_data.get("auto_farm", False):
            await query.message.reply_text("🛑 Auto Farm is not running.")
            return
        context.application.bot_data["auto_farm"] = False
        await query.message.reply_text("🛑 *Stopping Auto Farm...*", parse_mode=ParseMode.MARKDOWN)

    elif query.data == "btn_status":
        running = context.application.bot_data.get("auto_farm", False)
        rounds = context.application.bot_data.get("rounds_done", 0)
        await query.message.reply_text(
            "📊 *Bot Status*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🔄 *Auto Farm:* {'🟢 Running' if running else '🔴 Stopped'}\n"
            f"🎯 *Rounds Completed:* `{rounds}`",
            parse_mode=ParseMode.MARKDOWN,
        )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("❌ Cancelled. Use /start to begin again.")
    return ConversationHandler.END


# ──────────────────────────────────────────────
# Entry Point
# ──────────────────────────────────────────────
def main():
    app = Application.builder().token(BOT_TOKEN).build()

    app.bot_data["auto_farm"] = False
    app.bot_data["rounds_done"] = 0

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_phone)],
            OTP: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_otp)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("value", value_command))
    app.add_handler(CommandHandler("play", play_command))
    app.add_handler(CallbackQueryHandler(button_handler))

    logger.info("Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
