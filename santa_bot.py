#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🎄 ТАЙНЫЙ САНТА — Telegram-бот (v2, с модерацией)
=================================================
Роли:
  • ИГРОК — пишет /start, попадает В ЗАЯВКИ, ждёт подтверждения организатора.
             После одобрения получает номер и пишет пожелание.
  • АДМИН — организатор. В игре НЕ участвует. Видит заявки, кто что написал,
             кто когда заходил, кто с кем в паре; принимает/отклоняет людей.

Запуск:
    pip install -r requirements.txt
    BOT_TOKEN=123456:AAH... ADMIN_IDS=12345678 python santa_bot.py
"""

from __future__ import annotations

import asyncio
import csv
import html
import io
import logging
import os
import random
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ═══════════════════════ НАСТРОЙКИ ═══════════════════════
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DB_PATH = os.getenv("DB_PATH", "santa.db")
ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()
}
# 1 — новые люди попадают в игру только после одобрения админом (рекомендуется)
REQUIRE_APPROVAL = os.getenv("REQUIRE_APPROVAL", "1") not in ("0", "false", "False", "no")
SHOW_RECIPIENT_NAME = os.getenv("SHOW_RECIPIENT_NAME", "1") not in ("0", "false", "False", "no")

DIV = "❄️ ❄️ ❄️ ❄️ ❄️ ❄️ ❄️ ❄️ ❄️"
MAX_WISH_LEN = 1000
PER_PAGE = 4

PENDING, APPROVED, REJECTED = "pending", "approved", "rejected"
STATUS_RU = {PENDING: "⏳ ждёт одобрения", APPROVED: "✅ в игре", REJECTED: "🚫 отклонён"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("santa")

esc = lambda t: html.escape(str(t or ""), quote=False)  # noqa: E731


# ═══════════════════════ БАЗА ДАННЫХ ═══════════════════════
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA journal_mode=WAL")

SCHEMA = """
CREATE TABLE IF NOT EXISTS participants (
    user_id   INTEGER PRIMARY KEY,
    number    INTEGER UNIQUE,           -- NULL, пока заявка не одобрена
    full_name TEXT    NOT NULL,
    username  TEXT,
    wish      TEXT,
    target_id INTEGER,
    status    TEXT    NOT NULL DEFAULT 'pending',
    joined_at TEXT    NOT NULL,
    last_seen TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def init_db() -> None:
    with conn:
        conn.executescript(SCHEMA)
    # ── мягкая миграция с v1 (там number был NOT NULL и не было status) ──
    try:
        cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(participants)")}
        rebuild = "status" not in cols or (cols["number"]["notnull"] == 1)
        if rebuild:
            conn.executescript(
                """
                BEGIN;
                ALTER TABLE participants RENAME TO participants_old;
                """
                + SCHEMA
                + """
                INSERT INTO participants(user_id, number, full_name, username, wish,
                                         target_id, status, joined_at, last_seen)
                SELECT user_id, number, full_name, username, wish, target_id,
                       'approved', joined_at, joined_at
                FROM participants_old;
                DROP TABLE participants_old;
                COMMIT;
                """
            )
            log.info("База обновлена до v2: все старые участники помечены как одобренные")
        elif "last_seen" not in cols:
            conn.execute("ALTER TABLE participants ADD COLUMN last_seen TEXT")
    except Exception as e:  # миграция не должна мешать запуску
        log.warning("Миграция пропущена: %s", e)


# ── доступ к данным ──
def get_setting(key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(key: str, value: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def admin_ids() -> set[int]:
    ids = set(ADMIN_IDS)
    raw = get_setting("admin_id")
    if raw and raw.lstrip("-").isdigit():
        ids.add(int(raw))
    return ids


def is_admin(user_id: int) -> bool:
    return user_id in admin_ids()


def get_participant(user_id: int):
    return conn.execute("SELECT * FROM participants WHERE user_id = ?", (user_id,)).fetchone()


def get_by_number(number: int):
    return conn.execute("SELECT * FROM participants WHERE number = ?", (number,)).fetchone()


def all_participants():
    return conn.execute(
        "SELECT * FROM participants WHERE status != ? ORDER BY number IS NULL, number", (REJECTED,)
    ).fetchall()


def by_status(status: str):
    return conn.execute(
        "SELECT * FROM participants WHERE status = ? ORDER BY joined_at", (status,)
    ).fetchall()


def players():
    return by_status(APPROVED)


def register(user_id: int, full_name: str, username: Optional[str]) -> tuple:
    """Создаёт заявку. Возвращает (строка из БД, был_ли_новым)."""
    row = get_participant(user_id)
    if row:
        with conn:
            conn.execute(
                "UPDATE participants SET full_name = ?, username = ? WHERE user_id = ?",
                (full_name, username, user_id),
            )
        return get_participant(user_id), False

    status = APPROVED if (not REQUIRE_APPROVAL or is_admin(user_id)) else PENDING
    number = None
    if status == APPROVED:
        number = conn.execute("SELECT COALESCE(MAX(number), 0) + 1 AS n FROM participants").fetchone()["n"]

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with conn:
        conn.execute(
            "INSERT INTO participants(user_id, number, full_name, username, wish, target_id, "
            "status, joined_at, last_seen) VALUES(?, ?, ?, ?, NULL, NULL, ?, ?, ?)",
            (user_id, number, full_name, username, status, now, now),
        )
    return get_participant(user_id), True


def set_wish(user_id: int, wish: str) -> None:
    with conn:
        conn.execute("UPDATE participants SET wish = ? WHERE user_id = ?", (wish, user_id))


def approve(user_id: int):
    row = get_participant(user_id)
    if not row:
        return None
    number = row["number"]
    if number is None:
        number = conn.execute("SELECT COALESCE(MAX(number), 0) + 1 AS n FROM participants").fetchone()["n"]
    with conn:
        conn.execute(
            "UPDATE participants SET status = ?, number = ? WHERE user_id = ?", (APPROVED, number, user_id)
        )
        conn.execute("UPDATE participants SET target_id = NULL")  # состав изменился → жеребьёвка недействительна
    return get_participant(user_id)


def reject(user_id: int) -> None:
    with conn:
        conn.execute(
            "UPDATE participants SET status = ?, target_id = NULL WHERE user_id = ?", (REJECTED, user_id)
        )
        conn.execute("UPDATE participants SET target_id = NULL")


def kick(user_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM participants WHERE user_id = ?", (user_id,))
        conn.execute("UPDATE participants SET target_id = NULL")


def run_draw():
    """Каждый дарит следующему по кругу перемешанного списка → никто не попадёт на себя."""
    rows = players()
    if len(rows) < 2:
        return False, "Нужно хотя бы два одобренных участника 🎅", []

    order = list(rows)
    random.SystemRandom().shuffle(order)
    n = len(order)
    with conn:
        for i, person in enumerate(order):
            conn.execute(
                "UPDATE participants SET target_id = ? WHERE user_id = ?",
                (order[(i + 1) % n]["user_id"], person["user_id"]),
            )
    without_wish = [r["number"] for r in rows if not (r["wish"] or "").strip()]
    return True, "", without_wish


def reset_draw() -> None:
    with conn:
        conn.execute("UPDATE participants SET target_id = NULL")


def draw_exists() -> bool:
    return bool(conn.execute("SELECT 1 FROM participants WHERE target_id IS NOT NULL LIMIT 1").fetchone())


# ═══════════════════════ ВСПОМОГАТЕЛЬНОЕ ═══════════════════════
def fmt_dt(iso: Optional[str]) -> str:
    if not iso:
        return "—"
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d.%m.%Y %H:%M")
    except Exception:
        return "—"


def uname_of(p) -> str:
    return f"@{esc(p['username'])}" if p["username"] else "<i>без username</i>"


def card(p) -> str:
    """Полная карточка участника для админа."""
    wish = (p["wish"] or "").strip()
    return (
        f"🎟 <b>№{p['number'] if p['number'] else '—'}</b> · <b>{esc(p['full_name'])}</b>\n"
        f"🔗 {uname_of(p)} · <code>{p['user_id']}</code>\n"
        f"📌 {STATUS_RU.get(p['status'], p['status'])} · зашёл: {fmt_dt(p['joined_at'])}\n"
        f"👀 активность: {fmt_dt(p['last_seen'])}\n"
        f"🎁 <i>{esc(wish) if wish else 'пожелание не заполнено'}</i>"
    )


# ═══════════════════════ ТЕКСТЫ ДЛЯ ИГРОКОВ ═══════════════════════
def greeting_pending(p) -> str:
    return (
        f"🎄✨ <b>Тайный Санта</b> ✨🎄\n{DIV}\n\n"
        f"Привет, <b>{esc(p['full_name'])}</b>! Заявка принята ⏳\n\n"
        f"Организатор игры сейчас подтвердит участие — тогда я пришлю твой номер.\n"
        f"Пока можешь рассказать, что хотел бы получить: /wish"
    )


def greeting_confirmed(p) -> str:
    return (
        f"🎄✨ <b>Ты в игре!</b> ✨🎄\n{DIV}\n\n"
        f"Привет, <b>{esc(p['full_name'])}</b>!\n\n"
        f"🎟 Твой номер: <b>{p['number']}</b>\n"
        f"👥 Участников: <b>{len(players())}</b>\n\n"
        f"❄️ Расскажи, что тебе будет приятно получить в подарок — "
        f"это увидит <i>только</i> твой Санта.\n\n"
        f"<i>Например: «Люблю настолки, книги про космос и всё с котами. "
        f"Носки — 42. Сладкое не ем ❤️»</i>"
    )


def profile_text(p) -> str:
    wish = (p["wish"] or "").strip()
    if p["target_id"]:
        state = "✅ прошла"
    else:
        state = "⏳ ещё не было"
    return (
        f"🎄✨ <b>Тайный Санта</b> ✨🎄\n{DIV}\n\n"
        f"🎟 Твой номер: <b>{p['number'] or '—'}</b>\n"
        f"📌 Статус: {STATUS_RU.get(p['status'], p['status'])}\n"
        f"🎁 Твоё пожелание:\n<i>{esc(wish) if wish else '— пока не написано —'}</i>\n\n"
        f"🎲 Жеребьёвка: {state}"
    )


def wish_saved_text(p) -> str:
    tail = (
        f"Когда организатор запустит жеребьёвку — я пришлю сюда, кому ты даришь 🎅"
        if p["status"] == APPROVED
        else "Ждём подтверждения организатора — потом жеребьёвка 🎅"
    )
    return (
        f"✅ <b>Записал!</b>\n{DIV}\n\n"
        f"🎟 Твой номер: <b>{p['number'] or '—'}</b>\n"
        f"🎁 Пожелание:\n<i>{esc(p['wish'])}</i>\n\n"
        f"{tail}\n<i>Поменять: /wish</i>"
    )


def pair_text(target) -> str:
    name = ""
    if SHOW_RECIPIENT_NAME:
        uname = f" (@{esc(target['username'])})" if target["username"] else ""
        name = f"👤 <b>{esc(target['full_name'])}</b>{uname}\n"
    wish = (target["wish"] or "").strip() or "Пожелание не указано — придётся включить фантазию 🤷"
    return (
        f"🎅❄️ <b>Твоя жертва… то есть получатель!</b> ❄️🎅\n{DIV}\n\n"
        f"🎟 Номер: <b>{target['number']}</b>\n"
        f"{name}\n"
        f"🎁 <b>Что хочет получить:</b>\n<i>{esc(wish)}</i>\n\n"
        f"🤫 Никому не говори, что ты его Санта. Магия работает только в тишине ✨\n"
        f"<i>Посмотреть снова: /mypair</i>"
    )


NO_PAIR = "⏳ <b>Жеребьёвка ещё не прошла.</b>\nКак только организатор её запустит — сразу пришлю твоего получателя 🎁"

PLAYER_KB = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Написать / изменить пожелание", callback_data="wish")],
        [
            InlineKeyboardButton(text="🎁 Мой получатель", callback_data="pair"),
            InlineKeyboardButton(text="📋 Участники", callback_data="list"),
        ],
    ]
)
PAIR_KB = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="🎁 Мой получатель", callback_data="pair")]]
)
CANCEL_KB = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="Отмена", callback_data="cancel")]]
)


# ═══════════════════════ АДМИН-ПАНЕЛЬ ═══════════════════════
def admin_menu_kb() -> InlineKeyboardMarkup:
    pending = len(by_status(PENDING))
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=f"⏳ Заявки ({pending})", callback_data="adm:pending"),
                InlineKeyboardButton(text="👥 Участники", callback_data="adm:users:0"),
            ],
            [
                InlineKeyboardButton(text="🎁 Кто кому дарит", callback_data="adm:pairs"),
                InlineKeyboardButton(text="📊 Статус", callback_data="adm:status"),
            ],
            [
                InlineKeyboardButton(text="🎲 Жеребьёвка", callback_data="adm:draw"),
                InlineKeyboardButton(text="♻️ Сброс", callback_data="adm:reset"),
            ],
            [
                InlineKeyboardButton(text="🚫 Отклонённые", callback_data="adm:rejected"),
                InlineKeyboardButton(text="📥 CSV", callback_data="adm:export"),
            ],
        ]
    )


def admin_home_text() -> str:
    rows, pend, appr, rej = all_participants(), by_status(PENDING), players(), by_status(REJECTED)
    drawn = "проведена ✅" if draw_exists() else "не проведена ⏳"
    return (
        f"🎅 <b>Панель организатора</b>\n{DIV}\n\n"
        f"⏳ Ждут решения: <b>{len(pend)}</b>\n"
        f"✅ В игре: <b>{len(appr)}</b>\n"
        f"🚫 Отклонено: <b>{len(rej)}</b>\n"
        f"🎲 Жеребьёвка: {drawn}\n\n"
        f"<i>Ты — управляющий и в игре не участвуешь. Все команды — в /help.</i>"
    )


def pending_view():
    rows = by_status(PENDING)
    if not rows:
        return "⏳ <b>Новых заявок нет.</b>", InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 В меню", callback_data="adm:menu")]]
        )
    lines = [f"⏳ <b>Заявки на участие</b> — {len(rows)}", DIV, ""]
    kb = []
    for p in rows[:10]:
        lines.append(card(p) + "\n")
        kb.append(
            [
                InlineKeyboardButton(text=f"✅ {p['full_name'][:18]}", callback_data=f"appr:{p['user_id']}"),
                InlineKeyboardButton(text="❌", callback_data=f"rej:{p['user_id']}"),
            ]
        )
    kb.append([InlineKeyboardButton(text="🏠 В меню", callback_data="adm:menu")])
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(inline_keyboard=kb)


def users_view(page: int):
    rows = players()
    if not rows:
        return "👥 <b>В игре пока никого.</b>", InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 В меню", callback_data="adm:menu")]]
        )
    pages = max(1, (len(rows) + PER_PAGE - 1) // PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * PER_PAGE:(page + 1) * PER_PAGE]
    lines = [f"👥 <b>Участники</b> — {len(rows)} · страница {page + 1}/{pages}", DIV, ""]
    for p in chunk:
        lines.append(card(p) + "\n")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"adm:users:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"adm:users:{page + 1}"))
    kb = [nav, [InlineKeyboardButton(text="🏠 В меню", callback_data="adm:menu")]]
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(inline_keyboard=kb)


def rejected_view():
    rows = by_status(REJECTED)
    kb = [
        [InlineKeyboardButton(text=f"♻️ Вернуть {p['full_name'][:16]}", callback_data=f"appr:{p['user_id']}")]
        for p in rows[:10]
    ]
    kb.append([InlineKeyboardButton(text="🏠 В меню", callback_data="adm:menu")])
    if not rows:
        return "🚫 <b>Отклонённых нет.</b>", InlineKeyboardMarkup(inline_keyboard=kb)
    lines = [f"🚫 <b>Отклонённые</b> — {len(rows)}", DIV, ""]
    for p in rows[:10]:
        lines.append(card(p) + "\n")
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(inline_keyboard=kb)


def pairs_view():
    rows = players()
    drawn = [r for r in rows if r["target_id"]]
    if not drawn:
        return "🎁 <b>Пары ещё не розданы.</b>\nЖми «🎲 Жеребьёвка».", InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 В меню", callback_data="adm:menu")]]
        )
    lines = [f"🎁 <b>Кто кому дарит</b> — {len(drawn)} пар", DIV, ""]
    for r in sorted(drawn, key=lambda x: x["number"] or 0):
        t = get_participant(r["target_id"])
        if not t:
            continue
        lines.append(
            f"🎟 <b>№{r['number']}</b> {esc(r['full_name'])} ➜ "
            f"<b>№{t['number']}</b> {esc(t['full_name'])}"
        )
    lines.append("")
    lines.append("<i>Полные карточки с пожеланиями — в «👥 Участники».</i>")
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🏠 В меню", callback_data="adm:menu")]]
    )


def admin_status_text() -> str:
    rows, appr = all_participants(), players()
    with_wish = sum(1 for r in appr if (r["wish"] or "").strip())
    return (
        f"📊 <b>Статус игры</b>\n{DIV}\n\n"
        f"⏳ Заявок на модерации: <b>{len(by_status(PENDING))}</b>\n"
        f"✅ Участников в игре: <b>{len(appr)}</b>\n"
        f"✍️ С пожеланиями: <b>{with_wish}</b>\n"
        f"🚫 Отклонено: <b>{len(by_status(REJECTED))}</b>\n"
        f"🎲 Жеребьёвка: {'проведена ✅' if draw_exists() else 'не проведена ⏳'}"
    )


# ═══════════════════════ ХЕНДЛЕРЫ ═══════════════════════
class Wish(StatesGroup):
    waiting = State()


router = Router()


class Touch(BaseMiddleware):
    """Запоминает время последней активности — админ видит, кто живой."""

    async def __call__(self, handler, event, data):
        u = getattr(event, "from_user", None)
        if u is not None:
            try:
                conn.execute(
                    "UPDATE participants SET last_seen = ? WHERE user_id = ?",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"), u.id),
                )
                conn.commit()
            except Exception:
                pass
        return await handler(event, data)


router.message.middleware(Touch())
router.callback_query.middleware(Touch())


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    u = message.from_user
    if u is None:
        return

    if message.chat.type != ChatType.PRIVATE:
        await message.reply(
            "🎄 Привет! Давай знакомиться в личных сообщениях — открой меня и отправь /start там. "
            "Так твоё пожелание не увидит никто лишний 🤫"
        )
        return

    # ── админ: только панель, в игре он не участвует ──
    if is_admin(u.id):
        await message.answer(admin_home_text(), reply_markup=admin_menu_kb())
        return

    # ── первый запуск без ADMIN_IDS → этот человек становится организатором ──
    if not admin_ids() and conn.execute("SELECT COUNT(*) AS c FROM participants").fetchone()["c"] == 0:
        set_setting("admin_id", str(u.id))
        await message.answer(
            f"👑 <b>Ты стал организатором игры</b> (первый запуск).\n{DIV}\n\n"
            f"Ты управляющий — в жеребьёвке не участвуешь, но видишь и решаешь всё.\n\n"
            f"Дальше: скинь ссылку на бота друзьям → их заявки придут сюда → "
            f"жми «⏳ Заявки» и подтверждай только тех, кого знаешь лично.",
            reply_markup=admin_menu_kb(),
        )
        return

    row = get_participant(u.id)
    if row and row["status"] == REJECTED:
        await message.answer(
            "🚫 <b>Твоя заявка отклонена организатором.</b>\n\n"
            "Если это ошибка — напиши организатору игры напрямую."
        )
        return

    row, created = register(u.id, u.full_name, u.username)

    if row["status"] == PENDING:
        if created:
            await message.answer(greeting_pending(row))
            await notify_admins_new(row, message.bot)
        else:
            await message.answer(profile_text(row), reply_markup=PLAYER_KB)
        return

    if not (row["wish"] or "").strip():
        await state.set_state(Wish.waiting)
        await message.answer(greeting_confirmed(row))
    else:
        await message.answer(profile_text(row), reply_markup=PLAYER_KB)


@router.message(Command("wish"))
async def cmd_wish(message: Message, state: FSMContext):
    if is_admin(message.from_user.id):
        await message.answer("Ты управляющий и в игре не участвуешь 🙂")
        return
    row = get_participant(message.from_user.id)
    if not row:
        await message.answer("Сначала нажми /start 🎄")
        return
    if row["status"] == REJECTED:
        await message.answer("🚫 Заявка отклонена — пожелание сохранить не смогу.")
        return
    await state.set_state(Wish.waiting)
    await message.answer(
        "✍️ Напиши, что ты хотел бы получить в подарок, одним сообщением.\n"
        "Например: «Люблю книги, кофе и всё с котами 🐈»",
        reply_markup=CANCEL_KB,
    )


@router.message(Wish.waiting, F.text)
async def save_wish(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if len(text) < 3:
        await state.set_state(Wish.waiting)
        await message.answer("Слишком коротко 🙂 Напиши чуть подробнее — что будет приятно получить?")
        return
    if len(text) > MAX_WISH_LEN:
        text = text[:MAX_WISH_LEN] + "…"
    set_wish(message.from_user.id, text)
    await state.clear()
    row = get_participant(message.from_user.id)
    await message.answer(wish_saved_text(row), reply_markup=PLAYER_KB)


@router.message(Wish.waiting)
async def wish_not_a_text(message: Message):
    await message.answer("Пришли пожелание текстом, пожалуйста ✍️")


@router.message(Command("me"))
async def cmd_me(message: Message):
    if is_admin(message.from_user.id):
        await message.answer(admin_home_text(), reply_markup=admin_menu_kb())
        return
    row = get_participant(message.from_user.id)
    if not row:
        await message.answer("Сначала нажми /start 🎄")
        return
    await message.answer(profile_text(row), reply_markup=PLAYER_KB)


@router.message(Command("mypair", "santa"))
async def cmd_mypair(message: Message):
    await send_pair(message.bot, message.chat.id, message.from_user.id)


@router.message(Command("list"))
async def cmd_list(message: Message):
    rows = players()
    if not rows:
        await message.answer("Пока никого нет. Кидай всем ссылку на бота и /start 🎄")
        return
    lines = [f"📋 <b>Участники</b> — {len(rows)} 🎅", DIV, ""]
    for r in rows:
        mark = "✅" if (r["wish"] or "").strip() else "⏳"
        uname = f" @{esc(r['username'])}" if r["username"] else ""
        lines.append(f"🎟 <b>№{r['number']}</b> · {esc(r['full_name'])}{uname} {mark}")
    lines += ["", "<i>✅ — пожелание заполнено · ⏳ — ещё нет</i>"]
    await message.answer("\n".join(lines)[:4000])


@router.message(Command("help"))
async def cmd_help(message: Message):
    player_part = (
        f"🎄 <b>Что я умею</b>\n{DIV}\n\n"
        "/start — участвовать\n"
        "/wish — написать или поменять пожелание\n"
        "/me — мой номер и моё пожелание\n"
        "/mypair — кому я дарю (+ что он хочет)\n"
        "/list — все участники с номерами\n"
    )
    admin_part = (
        f"\n👑 <b>Организатору</b>\n"
        "/admin — панель управления\n"
        "/pending — заявки на модерацию\n"
        "/users — участники и их пожелания\n"
        "/pairs — кто кому дарит\n"
        "/approve 123456789 — принять (по ID или по номеру)\n"
        "/reject 7 — отклонить\n"
        "/kick 7 — удалить участника\n"
        "/draw — провести жеребьёвку\n"
        "/reset — сбросить пары\n"
        "/announce Текст — сообщение всем участникам\n"
        "/export — выгрузка в CSV\n"
    )
    text = player_part + (admin_part if is_admin(message.from_user.id) else "")
    await message.answer(text)


# ── админ-команды ──
@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("👀 Панель доступна только организатору игры.")
        return
    await message.answer(admin_home_text(), reply_markup=admin_menu_kb())


@router.message(Command("pending"))
async def cmd_pending(message: Message):
    if not is_admin(message.from_user.id):
        return await cmd_denied(message)
    text, kb = pending_view()
    await message.answer(text, reply_markup=kb)


@router.message(Command("users"))
async def cmd_users(message: Message):
    if not is_admin(message.from_user.id):
        return await cmd_denied(message)
    text, kb = users_view(0)
    await message.answer(text, reply_markup=kb)


@router.message(Command("pairs"))
async def cmd_pairs(message: Message):
    if not is_admin(message.from_user.id):
        return await cmd_denied(message)
    text, kb = pairs_view()
    await message.answer(text, reply_markup=kb)


async def cmd_denied(message: Message):
    await message.answer("👀 Это команда организатора игры.")


def resolve_target(arg: str):
    """Ищет участника по Telegram ID или по игровому номеру."""
    if not arg or not arg.lstrip("-").isdigit():
        return None
    n = int(arg)
    return get_participant(n) or get_by_number(n)


@router.message(Command("approve"))
async def cmd_approve(message: Message):
    if not is_admin(message.from_user.id):
        return await cmd_denied(message)
    parts = (message.text or "").split(maxsplit=1)
    row = resolve_target(parts[1] if len(parts) > 1 else "")
    if not row:
        await message.answer("Формат: <code>/approve 123456789</code> (ID) или <code>/approve 7</code> (номер)")
        return
    await approve_and_report(message.bot, message.chat.id, row["user_id"])


@router.message(Command("reject"))
async def cmd_reject(message: Message):
    if not is_admin(message.from_user.id):
        return await cmd_denied(message)
    parts = (message.text or "").split(maxsplit=1)
    row = resolve_target(parts[1] if len(parts) > 1 else "")
    if not row:
        await message.answer("Формат: <code>/reject 123456789</code> или <code>/reject 7</code>")
        return
    await reject_and_report(message.bot, message.chat.id, row["user_id"])


@router.message(Command("kick"))
async def cmd_kick(message: Message):
    if not is_admin(message.from_user.id):
        return await cmd_denied(message)
    parts = (message.text or "").split(maxsplit=1)
    row = resolve_target(parts[1] if len(parts) > 1 else "")
    if not row:
        await message.answer("Формат: <code>/kick 7</code> — номер участника")
        return
    kick(row["user_id"])
    await message.answer(
        f"🚪 <b>№{row['number'] or '—'}</b> ({esc(row['full_name'])}) удалён.\n"
        f"♻️ Пары сброшены — проведи заново: /draw",
        reply_markup=admin_menu_kb(),
    )


@router.message(Command("draw"))
async def cmd_draw(message: Message):
    await do_draw(message.bot, message.from_user.id, message.chat.id)


@router.message(Command("reset"))
async def cmd_reset(message: Message):
    if not is_admin(message.from_user.id):
        return await cmd_denied(message)
    reset_draw()
    await message.answer("♻️ Жеребьёвка сброшена. Провести заново — /draw", reply_markup=admin_menu_kb())


@router.message(Command("export"))
async def cmd_export(message: Message):
    if not is_admin(message.from_user.id):
        return await cmd_denied(message)
    await send_export(message.bot, message.chat.id)


@router.message(Command("announce"))
async def cmd_announce(message: Message):
    if not is_admin(message.from_user.id):
        return await cmd_denied(message)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Формат: <code>/announce Все на жеребьёвку в 20:00!</code>")
        return
    text = parts[1]
    sent = failed = 0
    for p in players():
        try:
            await message.bot.send_message(p["user_id"], f"📢 <b>Сообщение от организатора</b>\n\n{esc(text)}")
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await message.answer(f"📢 Отправлено: {sent} · не дошло: {failed}")


# ── колбэки игроков ──
@router.callback_query(F.data == "wish")
async def cb_wish(call: CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await call.answer("Ты управляющий и в игре не участвуешь", show_alert=True)
        return
    await state.set_state(Wish.waiting)
    await call.message.answer("✍️ Напиши новое пожелание одним сообщением — я перезапишу старое.",
                              reply_markup=CANCEL_KB)
    await call.answer()


@router.callback_query(F.data == "cancel")
async def cb_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    row = get_participant(call.from_user.id)
    await call.message.answer(
        profile_text(row) if row else "Ок! /start, когда будешь готов 🎄", reply_markup=PLAYER_KB
    )
    await call.answer("Отменено")


@router.callback_query(F.data == "pair")
async def cb_pair(call: CallbackQuery):
    await send_pair(call.bot, call.message.chat.id, call.from_user.id)
    await call.answer()


@router.callback_query(F.data == "list")
async def cb_list(call: CallbackQuery):
    rows = players()
    lines = [f"📋 <b>Участники</b> — {len(rows)} 🎅", DIV, ""]
    for r in rows:
        mark = "✅" if (r["wish"] or "").strip() else "⏳"
        uname = f" @{esc(r['username'])}" if r["username"] else ""
        lines.append(f"🎟 <b>№{r['number']}</b> · {esc(r['full_name'])}{uname} {mark}")
    await call.message.answer("\n".join(lines)[:4000] or "Пока никого нет 🎄")
    await call.answer()


# ── колбэки админа ──
@router.callback_query(F.data.startswith("adm:"))
async def cb_admin(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Только для организатора", show_alert=True)
        return

    action = call.data.split(":")
    what = action[1] if len(action) > 1 else "menu"

    if what == "menu":
        await call.message.edit_text(admin_home_text(), reply_markup=admin_menu_kb())
    elif what == "noop":
        pass
    elif what == "pending":
        text, kb = pending_view()
        await call.message.edit_text(text, reply_markup=kb)
    elif what == "users":
        page = int(action[2]) if len(action) > 2 and action[2].isdigit() else 0
        text, kb = users_view(page)
        await call.message.edit_text(text, reply_markup=kb)
    elif what == "rejected":
        text, kb = rejected_view()
        await call.message.edit_text(text, reply_markup=kb)
    elif what == "pairs":
        text, kb = pairs_view()
        await call.message.edit_text(text, reply_markup=kb)
    elif what == "status":
        await call.message.edit_text(admin_status_text(), reply_markup=admin_menu_kb())
    elif what == "draw":
        await do_draw(call.bot, call.from_user.id, call.message.chat.id)
    elif what == "reset":
        reset_draw()
        await call.message.edit_text("♻️ Жеребьёвка сброшена.\n\n" + admin_home_text(),
                                     reply_markup=admin_menu_kb())
    elif what == "export":
        await send_export(call.bot, call.message.chat.id)
    await call.answer()


@router.callback_query(F.data.startswith("appr:") | F.data.startswith("rej:"))
async def cb_moderation(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Только для организатора", show_alert=True)
        return
    action, uid = call.data.split(":")
    uid = int(uid)
    if action == "appr":
        await approve_and_report(call.bot, call.message.chat.id, uid, edit_message=call.message)
    else:
        await reject_and_report(call.bot, call.message.chat.id, uid, edit_message=call.message)
    await call.answer("Готово")


@router.message(Command("play"))
async def cmd_play(message: Message):
    await message.answer("Организатор в игре не участвует — у него другая роль 🙂")


@router.message()
async def fallback(message: Message):
    if message.chat.type != ChatType.PRIVATE:
        return
    if is_admin(message.from_user.id):
        await message.answer("Панель — /admin 🎅", reply_markup=admin_menu_kb())
        return
    row = get_participant(message.from_user.id)
    if not row:
        await message.answer("Привет 🎄 Чтобы участвовать — нажми /start")
    elif row["status"] == PENDING:
        await message.answer("⏳ Заявка на рассмотрении. Пожелание можно написать: /wish")
    else:
        await message.answer("Не понял 🤔 Вот что я умею: /help", reply_markup=PLAYER_KB)


# ═══════════════════════ ЛОГИКА ═══════════════════════
async def send_pair(bot: Bot, chat_id: int, user_id: int) -> None:
    if is_admin(user_id):
        await bot.send_message(chat_id, "Ты организатор — у тебя нет пары, но есть панель: /admin")
        return
    me = get_participant(user_id)
    if me is None:
        await bot.send_message(chat_id, "Сначала нажми /start 🎄")
        return
    if me["status"] != APPROVED:
        await bot.send_message(
            chat_id,
            "⏳ Твоя заявка ещё не одобрена организатором — пары появятся после этого.",
        )
        return
    if not me["target_id"]:
        await bot.send_message(chat_id, NO_PAIR, reply_markup=PAIR_KB)
        return
    target = get_participant(me["target_id"])
    if target is None:
        await bot.send_message(chat_id, NO_PAIR, reply_markup=PAIR_KB)
        return
    await bot.send_message(chat_id, pair_text(target), reply_markup=PAIR_KB)


async def notify_admins_new(p, bot: Bot) -> None:
    """Новая заявка → уведомление всем админам с кнопками решения."""
    text = (
        f"🔔 <b>Новая заявка на участие</b>\n{DIV}\n\n" + card(p) + "\n\n"
        f"<i>Пускать в игру только тех, кого знаешь лично — иначе подарок могут не принести.</i>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Принять", callback_data=f"appr:{p['user_id']}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rej:{p['user_id']}"),
            ]
        ]
    )
    for aid in admin_ids():
        try:
            await bot.send_message(aid, text, reply_markup=kb)
        except Exception as e:
            log.warning("Не смог уведомить админа %s: %s", aid, e)


async def approve_and_report(bot: Bot, chat_id: int, user_id: int, edit_message: Message | None = None) -> None:
    row = approve(user_id)
    if not row:
        await bot.send_message(chat_id, "Участник не найден 🤷")
        return

    await bot.send_message(
        chat_id,
        f"✅ <b>№{row['number']}</b> {esc(row['full_name'])} принят в игру.\n"
        f"{(('Его пожелание: ' + esc(row['wish'])) if (row['wish'] or '').strip() else 'Пожелание пока не заполнено.')}\n\n"
        f"{'♻️ Пары сброшены — проведи жеребьёвку заново.' if not draw_exists() else ''}",
        reply_markup=admin_menu_kb(),
    )
    try:
        await bot.send_message(
            user_id,
            f"🎉 <b>Твоя заявка одобрена!</b>\n{DIV}\n\n"
            f"🎟 Твой номер: <b>{row['number']}</b>\n\n"
            f"Если ещё не написал пожелание — напиши /wish, его увидит только твой Санта 🎁",
        )
    except Exception as e:
        log.warning("Не смог написать участнику %s: %s", user_id, e)

    if edit_message is not None:
        try:  # показываем следующую заявку, чтобы модерировать не отрываясь
            text, kb = pending_view()
            await edit_message.edit_text(text, reply_markup=kb)
        except Exception:
            pass


async def reject_and_report(bot: Bot, chat_id: int, user_id: int, edit_message: Message | None = None) -> None:
    row = get_participant(user_id)
    if not row:
        await bot.send_message(chat_id, "Участник не найден 🤷")
        return
    reject(user_id)
    await bot.send_message(
        chat_id,
        f"🚫 {esc(row['full_name'])} отклонён. Вернуть можно в «🚫 Отклонённые» или /approve {user_id}",
        reply_markup=admin_menu_kb(),
    )
    try:
        await bot.send_message(user_id, "🚫 К сожалению, организатор отклонил твою заявку на участие.")
    except Exception:
        pass
    if edit_message is not None:
        try:
            text, kb = pending_view()
            await edit_message.edit_text(text, reply_markup=kb)
        except Exception:
            pass


async def do_draw(bot: Bot, user_id: int, chat_id: int) -> None:
    if not is_admin(user_id):
        await bot.send_message(chat_id, "👀 Жеребьёвку запускает только организатор.")
        return
    ok, err, without_wish = run_draw()
    if not ok:
        await bot.send_message(chat_id, f"🙅 {err}")
        return

    text = (
        f"🎉 <b>Жеребьёвка проведена!</b>\n{DIV}\n\n"
        f"Каждый участник получил своего человека 🎅\nЖми кнопку ниже, чтобы узнать, кому даришь ты."
    )
    if without_wish:
        text += "\n\n⚠️ Без пожеланий: " + ", ".join(f"№{n}" for n in without_wish)

    await bot.send_message(chat_id, text, reply_markup=PAIR_KB)
    for p in players():
        if p["user_id"] == user_id:
            continue
        try:
            await bot.send_message(p["user_id"], text, reply_markup=PAIR_KB)
            await asyncio.sleep(0.05)
        except Exception as e:
            log.warning("Не смог написать %s: %s", p["user_id"], e)


async def send_export(bot: Bot, chat_id: int) -> None:
    rows = all_participants()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(
        ["Номер", "Имя", "Username", "User ID", "Статус", "Пожелание",
         "Дарит номеру", "Дарит (имя)", "Заявка", "Последняя активность"]
    )
    for r in rows:
        t = get_participant(r["target_id"]) if r["target_id"] else None
        w.writerow(
            [
                r["number"] or "",
                r["full_name"],
                f"@{r['username']}" if r["username"] else "",
                r["user_id"],
                STATUS_RU.get(r["status"], r["status"]),
                (r["wish"] or "").replace("\n", " "),
                t["number"] if t else "",
                t["full_name"] if t else "",
                fmt_dt(r["joined_at"]),
                fmt_dt(r["last_seen"]),
            ]
        )
    data = buf.getvalue().encode("utf-8-sig")
    await bot.send_document(
        chat_id,
        BufferedInputFile(data, filename="secret_santa.csv"),
        caption=f"📥 Выгрузка: {len(rows)} строк (открывается в Excel/Google Sheets)",
    )


# ═══════════════════════ ЗАПУСК ═══════════════════════
async def main() -> None:
    if not BOT_TOKEN or "ВСТАВЬ" in BOT_TOKEN:
        raise SystemExit("⚠️  Не задан BOT_TOKEN (см. README)")

    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    me = await bot.get_me()
    log.info("Бот @%s запущен. Организаторы: %s", me.username,
             admin_ids() or "первый, кто напишет /start")

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit) as e:
        if str(e):
            print(e)
