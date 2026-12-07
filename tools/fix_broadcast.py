"""Исправить или удалить уже отправленную рассылку.

Бот не хранит номера отправленных сообщений, поэтому скрипт ищет рассылку в каждом чате:
  1. отправляет беззвучное служебное сообщение «·» и сразу его удаляет — так узнаём
     текущий номер сообщения в чате;
  2. смотрит несколько предыдущих сообщений (пересылает их админу, чтобы прочитать,
     и сразу удаляет пересланное);
  3. если сообщение отправлено ботом и содержит фразу --match — правит или удаляет его.
Чужие сообщения (написанные пользователем) скрипт не трогает: у бота нет на это прав,
а сообщения без фразы --match пропускаются.

Запуск (из /opt/bulaavina_bots):
  # сначала проверка на 5 пользователях — ничего не меняет, только ищет
  course-bot-2/.venv/bin/python tools/fix_broadcast.py course-bot-2 --match "фраза из рассылки" --limit 5

  # заменить текст на новый (файл в HTML: <b>, <i>, <a href="">)
  course-bot-2/.venv/bin/python tools/fix_broadcast.py course-bot-2 --match "фраза" --edit new.txt --go

  # удалить рассылку у всех (Telegram разрешает только в течение 48 часов)
  course-bot-2/.venv/bin/python tools/fix_broadcast.py course-bot-2 --match "фраза" --delete --go
"""
import argparse
import asyncio
import sqlite3
from pathlib import Path

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from dotenv import dotenv_values


async def call(fn, *a, **k):
    for _ in range(6):
        try:
            return await fn(*a, **k)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
    raise RuntimeError("Telegram просит подождать слишком долго")


async def quiet_delete(bot: Bot, chat_id: int, message_id: int):
    try:
        await call(bot.delete_message, chat_id, message_id)
    except TelegramBadRequest:
        pass


def norm(t: str) -> str:
    return " ".join(t.lower().replace("ё", "е").split())


async def find_broadcast(bot: Bot, me_id: int, admin: int, uid: int, match: str, lookback: int,
                         debug: bool = False):
    """→ (message_id, is_caption) или None; 'blocked' если пользователь заблокировал бота."""
    try:
        probe = await call(bot.send_message, uid, "·", disable_notification=True)
    except TelegramForbiddenError:
        return "blocked"
    except TelegramBadRequest:
        return None
    await quiet_delete(bot, uid, probe.message_id)
    for k in range(1, lookback + 1):
        mid = probe.message_id - k
        if mid <= 0:
            break
        try:
            fwd = await call(bot.forward_message, admin, uid, mid, disable_notification=True)
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            if debug:
                print(f"    #{mid}: не прочитать ({getattr(e, 'message', e)})")
            continue  # удалённое/служебное сообщение
        await quiet_delete(bot, admin, fwd.message_id)
        origin = fwd.forward_origin
        sender = getattr(origin, "sender_user", None)
        content = fwd.text or fwd.caption or ""
        if debug:
            who = "бот" if sender and sender.id == me_id else "пользователь"
            kind = "текст" if fwd.text is not None else "подпись" if fwd.caption is not None else "без текста"
            print(f"    #{mid}: {who}, {kind}: {content[:70]!r}")
        if not sender or sender.id != me_id:
            continue  # не наше сообщение
        if norm(match) in norm(content):
            return mid, fwd.text is None
    return None


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("bot_dir", help="папка бота, например course-bot-2")
    ap.add_argument("--match", required=True, help="фраза, которая точно есть в рассылке")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--edit", metavar="FILE", help="файл с новым текстом (HTML)")
    g.add_argument("--delete", action="store_true", help="удалить рассылку")
    ap.add_argument("--go", action="store_true", help="на самом деле менять (без него — только поиск)")
    ap.add_argument("--limit", type=int, default=0, help="обработать только первых N пользователей")
    ap.add_argument("--lookback", type=int, default=4, help="сколько последних сообщений смотреть в чате")
    ap.add_argument("--debug", action="store_true", help="показать, какие сообщения видны в каждом чате")
    a = ap.parse_args()

    root = Path(a.bot_dir).resolve()
    env = dotenv_values(root / ".env")
    admins = [int(x) for x in (env.get("ADMIN_IDS") or "").replace(" ", "").split(",") if x]
    if not admins:
        raise SystemExit("В .env нет ADMIN_IDS — некуда пересылать сообщения для проверки")
    db_path = env.get("DB_PATH") or str(root / "bot.db")
    ids = [r[0] for r in sqlite3.connect(db_path).execute("SELECT id FROM users WHERE blocked=0 ORDER BY id")]
    if a.limit:
        ids = ids[:a.limit]
    new_text = Path(a.edit).read_text(encoding="utf-8").strip() if a.edit else None
    action = "удаляю" if a.delete else "правлю" if a.edit else "только ищу"
    if (a.delete or a.edit) and not a.go:
        action += " (пробный прогон: добавьте --go, чтобы применить)"
    print(f"Пользователей: {len(ids)}. Режим: {action}")

    bot = Bot(env["BOT_TOKEN"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    me = await bot.me()
    found = done = blocked = missing = errors = 0
    try:
        for i, uid in enumerate(ids, 1):
            if a.debug:
                print(f"  пользователь {uid}:")
            res = await find_broadcast(bot, me.id, admins[0], uid, a.match, a.lookback, a.debug)
            if res == "blocked":
                blocked += 1
            elif res is None:
                missing += 1
            else:
                found += 1
                mid, is_caption = res
                if a.go and (a.delete or a.edit):
                    try:
                        if a.delete:
                            await call(bot.delete_message, uid, mid)
                        elif is_caption:
                            await call(bot.edit_message_caption, chat_id=uid, message_id=mid, caption=new_text)
                        else:
                            await call(bot.edit_message_text, text=new_text, chat_id=uid, message_id=mid,
                                       disable_web_page_preview=True)
                        done += 1
                    except TelegramBadRequest as e:
                        errors += 1
                        print(f"  {uid}: не получилось — {e.message}")
            if i % 50 == 0:
                print(f"…{i}/{len(ids)}: найдено {found}, изменено {done}")
            await asyncio.sleep(0.1)
    finally:
        await bot.session.close()
    print(f"\nГотово. Найдено рассылку: {found}, изменено/удалено: {done}, ошибки: {errors}, "
          f"не нашли в чате: {missing}, заблокировали бота: {blocked}")


if __name__ == "__main__":
    asyncio.run(main())
