"""
Simple Telegram referral bot (no join verification).
Requirements:
  pip install aiogram==2.25.1 aiosqlite

How referral works:
  - User sends /start or clicks a referral link: t.me/YourBot?start=<referrer_id>
  - If the user is new and provides a valid referrer_id (not themself), the referrer
    gets credited with REFERRAL_REWARD_USD (configurable).
  - Withdrawals are requests stored in DB; admins must approve/reject them.
"""

import os
import logging
import sqlite3
import aiosqlite
from aiogram import Bot, Dispatcher, executor, types
from decimal import Decimal, ROUND_DOWN

# ----------------- Configuration -----------------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "PASTE_YOUR_BOT_TOKEN_HERE")
# If you provided the token earlier and want the bot to use it directly,
# paste it above (replace "PASTE_YOUR_BOT_TOKEN_HERE") or set environment variable BOT_TOKEN.

# Example: 8414939355:AAEAinZo1Dw-R0HULGn4SV7IiWjeGES88aE
# (For security it's better to use an environment variable.)

# Pay attention: do not expose token in public repos.

REFERRAL_REWARD_USD = Decimal("0.08")  # amount credited to referrer per successful referral
MIN_WITHDRAW_USD = Decimal("2.00")     # minimum withdrawal amount
DECIMAL_PLACES = "0.00"                # format for amounts

# Admins who can approve/reject withdrawals (replace with your numeric Telegram user id(s))
ADMIN_IDS = [123456789]  # <-- replace with your Telegram user id(s)

DB_FILE = "referral_bot.db"

# ----------------- Logging -----------------
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ----------------- Bot & Dispatcher -----------------
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(bot)


# ----------------- Database helpers -----------------
async def init_db():
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            balance TEXT DEFAULT '0.00',
            referred_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS referrals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_id INTEGER,
            referred_id INTEGER,
            amount TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS withdrawals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            amount TEXT,
            wallet TEXT,
            status TEXT DEFAULT 'pending', -- pending, approved, rejected
            admin_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP
        );
        """)
        await db.commit()


async def get_user(user_id):
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT user_id, username, first_name, balance, referred_by FROM users WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        return row


async def create_user_if_not_exists(telegram_user: types.User, referred_by=None):
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT user_id FROM users WHERE user_id = ?", (telegram_user.id,))
        row = await cur.fetchone()
        if row:
            return False  # existed
        # insert
        await db.execute(
            "INSERT INTO users (user_id, username, first_name, balance, referred_by) VALUES (?, ?, ?, ?, ?)",
            (telegram_user.id, telegram_user.username or "", telegram_user.first_name or "", "0.00", referred_by)
        )
        await db.commit()
        return True  # created


async def add_balance(user_id: int, amount: Decimal):
    # store as string to avoid floating rounding issues
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        if not row:
            return False
        current = Decimal(row[0])
        new = (current + amount).quantize(Decimal("0.00"), rounding=ROUND_DOWN)
        await db.execute("UPDATE users SET balance = ? WHERE user_id = ?", (str(new), user_id))
        await db.commit()
        return True


async def record_referral(referrer_id: int, referred_id: int, amount: Decimal):
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute(
            "INSERT INTO referrals (referrer_id, referred_id, amount) VALUES (?, ?, ?)",
            (referrer_id, referred_id, str(amount))
        )
        await db.commit()


async def get_balance(user_id: int) -> Decimal:
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        if not row:
            return Decimal("0.00")
        return Decimal(row[0])


async def create_withdrawal_request(user_id: int, amount: Decimal, wallet: str):
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute(
            "INSERT INTO withdrawals (user_id, amount, wallet, status) VALUES (?, ?, ?, ?)",
            (user_id, str(amount.quantize(Decimal("0.00"))), wallet, "pending")
        )
        await db.execute(
            "UPDATE users SET balance = ? WHERE user_id = ?",
            (str((await get_balance(user_id) - amount).quantize(Decimal("0.00"))), user_id)
        )
        await db.commit()


async def list_pending_withdrawals():
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT id, user_id, amount, wallet, created_at FROM withdrawals WHERE status = 'pending'")
        rows = await cur.fetchall()
        return rows


async def set_withdrawal_status(withdrawal_id: int, status: str, admin_id: int):
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("UPDATE withdrawals SET status = ?, admin_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (status, admin_id, withdrawal_id))
        await db.commit()


# ----------------- Utility -----------------
def format_amount(d: Decimal) -> str:
    return f"{d.quantize(Decimal('0.00'))} USD"


# ----------------- Handlers -----------------

@dp.message_handler(commands=["start"])
async def cmd_start(message: types.Message):
    """
    /start [referrer_id]
    If new user + valid referrer -> credit referrer
    """
    args = message.get_args()
    referred_by = None
    if args:
        # try parse referrer id
        try:
            possible_ref = int(args.strip())
            referred_by = possible_ref
        except Exception:
            referred_by = None

    # Create user (if not exists)
    created = await create_user_if_not_exists(message.from_user, referred_by=None)
    if created:
        # If user created and they provided a valid referrer, apply referral
        if referred_by and referred_by != message.from_user.id:
            # check referred_by exists (if not, referral invalid)
            ref_row = await get_user(referred_by)
            if ref_row:
                # Update new user's referred_by
                async with aiosqlite.connect(DB_FILE) as db:
                    await db.execute("UPDATE users SET referred_by = ? WHERE user_id = ?", (referred_by, message.from_user.id))
                    await db.commit()
                # Credit referrer
                await add_balance(referred_by, REFERRAL_REWARD_USD)
                await record_referral(referred_by, message.from_user.id, REFERRAL_REWARD_USD)
                await message.reply(
                    "Welcome! ✅\n"
                    f"You were referred by user <code>{referred_by}</code> — they received {format_amount(REFERRAL_REWARD_USD)} as reward."
                    "\nUse /invite to share your link and earn more."
                    , parse_mode="HTML"
                )
                # notify referrer
                try:
                    await bot.send_message(referred_by,
                                           f"🎉 You got a new referral! {message.from_user.full_name} (@{message.from_user.username or 'no_username'})\n"
                                           f"You were credited {format_amount(REFERRAL_REWARD_USD)}.\nUse /balance to check.")
                except Exception:
                    # ignore if cannot message referrer
                    pass
                return
        # welcome for new user (no valid referrer)
        await message.reply(
            "Welcome! 👋\n"
            "Your account has been created.\n"
            "Use /invite to get your referral link.\n"
            "Use /balance to check your balance."
        )
    else:
        # existing user
        await message.reply("You're already registered. Use /invite to invite friends and /balance to check your balance.")


@dp.message_handler(commands=["invite"])
async def cmd_invite(message: types.Message):
    # Return the user's referral link
    user_id = message.from_user.id
    bot_username = (await bot.get_me()).username
    referral_link = f"https://t.me/{bot_username}?start={user_id}"
    balance = await get_balance(user_id)
    await message.reply(
        f"Share this link to invite friends and earn {format_amount(REFERRAL_REWARD_USD)} per referral:\n{referral_link}\n\n"
        f"Your balance: {format_amount(balance)}"
    )


@dp.message_handler(commands=["balance"])
async def cmd_balance(message: types.Message):
    bal = await get_balance(message.from_user.id)
    await message.reply(f"Your balance: {format_amount(bal)}")


@dp.message_handler(commands=["withdraw"])
async def cmd_withdraw(message: types.Message):
    """
    Usage:
      /withdraw <amount> <wallet_address>
    Example:
      /withdraw 2.5 TON:EQ...
    """
    parts = message.get_args().split()
    if len(parts) < 2:
        await message.reply("Usage: /withdraw <amount> <wallet_address>\nExample: /withdraw 2.0 YOUR_WALLET_ADDRESS")
        return
    try:
        amount = Decimal(parts[0])
        wallet = " ".join(parts[1:])
    except Exception:
        await message.reply("Invalid amount. Use numeric like 2.0")
        return

    if amount < MIN_WITHDRAW_USD:
        await message.reply(f"Minimum withdrawal is {format_amount(MIN_WITHDRAW_USD)}")
        return

    bal = await get_balance(message.from_user.id)
    if amount > bal:
        await message.reply(f"Insufficient balance. Your balance is {format_amount(bal)}")
        return

    # create withdrawal request and deduct balance immediately
    await create_withdrawal_request(message.from_user.id, amount, wallet)
    await message.reply(
        f"✅ Withdrawal request created for {format_amount(amount)} to wallet:\n{wallet}\n"
        "An admin will review and approve it soon."
    )

    # notify admins
    for admin in ADMIN_IDS:
        try:
            await bot.send_message(admin,
                                   f"New withdrawal request:\nUser: {message.from_user.full_name} (<code>{message.from_user.id}</code>)\n"
                                   f"Amount: {format_amount(amount)}\nWallet: {wallet}\n"
                                   f"Approve: /approve_{message.from_user.id}_{amount}\n"
                                   f"Reject: /reject_{message.from_user.id}_{amount}",
                                   parse_mode="HTML")
        except Exception:
            pass


# Admin: list pending withdrawals
@dp.message_handler(commands=["pending_withdrawals"])
async def cmd_pending_withdrawals(message: types.Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.reply("You are not authorized to use this command.")
        return
    rows = await list_pending_withdrawals()
    if not rows:
        await message.reply("No pending withdrawals.")
        return
    text_lines = ["Pending withdrawals:"]
    for r in rows:
        wid, uid, amount, wallet, created_at = r
        text_lines.append(f"ID:{wid} User:{uid} Amount:{amount} Wallet:{wallet} Created:{created_at}")
    await message.reply("\n".join(text_lines))


# Admin approve/reject via commands like /approve_123456_2.00  or /reject_123456_2.00
@dp.message_handler(lambda m: m.text and (m.text.startswith("/approve_") or m.text.startswith("/reject_")))
async def admin_approve_reject(message: types.Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.reply("You are not authorized.")
        return
    text = message.text.strip()
    try:
        if text.startswith("/approve_"):
            rest = text[len("/approve_"):]
            # format: userId_amount  - but we will find pending by user and amount
            parts = rest.split("_")
            # handle either user_amount or id_user_amount -> we'll search by user+amount
            if len(parts) >= 2:
                user_id = int(parts[0])
                amount = Decimal(parts[1])
                # find the pending withdrawal
                async with aiosqlite.connect(DB_FILE) as db:
                    cur = await db.execute("SELECT id FROM withdrawals WHERE user_id = ? AND amount = ? AND status = 'pending' ORDER BY created_at LIMIT 1", (user_id, str(amount)))
                    row = await cur.fetchone()
                    if not row:
                        await message.reply("No matching pending withdrawal found.")
                        return
                    wid = row[0]
                    await set_withdrawal_status(wid, "approved", message.from_user.id)
                    await message.reply(f"Withdrawal {wid} approved.")
                    try:
                        await bot.send_message(user_id, f"✅ Your withdrawal of {format_amount(amount)} has been approved by admin.")
                    except Exception:
                        pass
            else:
                await message.reply("Invalid approve command format.")
        elif text.startswith("/reject_"):
            rest = text[len("/reject_"):]
            parts = rest.split("_")
            if len(parts) >= 2:
                user_id = int(parts[0])
                amount = Decimal(parts[1])
                async with aiosqlite.connect(DB_FILE) as db:
                    cur = await db.execute("SELECT id FROM withdrawals WHERE user_id = ? AND amount = ? AND status = 'pending' ORDER BY created_at LIMIT 1", (user_id, str(amount)))
                    row = await cur.fetchone()
                    if not row:
                        await message.reply("No matching pending withdrawal found.")
                        return
                    wid = row[0]
                    # when rejecting, refund the user
                    await set_withdrawal_status(wid, "rejected", message.from_user.id)
                    # refund
                    await add_balance(user_id, amount)
                    await message.reply(f"Withdrawal {wid} rejected and amount refunded to user {user_id}.")
                    try:
                        await bot.send_message(user_id, f"❌ Your withdrawal of {format_amount(amount)} was rejected by admin and funds were returned to your balance.")
                    except Exception:
                        pass
            else:
                await message.reply("Invalid reject command format.")
    except Exception as e:
        logger.exception("Error in admin command")
        await message.reply("Failed to process admin command. Check format.")


# fallback to handle unknown messages
@dp.message_handler()
async def unknown_message(message: types.Message):
    await message.reply("I can help you with referrals and withdrawals.\nCommands:\n/start\n/invite\n/balance\n/withdraw <amount> <wallet_address>\n")


# ----------------- Startup -----------------
async def on_startup(dispatcher):
    logger.info("Initializing database...")
    await init_db()
    logger.info("Bot started.")


if __name__ == "__main__":
    executor.start_polling(dp, on_startup=on_startup)
