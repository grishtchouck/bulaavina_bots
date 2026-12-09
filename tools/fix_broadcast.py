"""Исправить или удалить уже отправленную рассылку.

Бот не хранит номера отправленных сообщений, поэтому скрипт их находит. Номера сообщений
у бота сквозные для всех чатов, а рассылка уходила по возрастанию ID пользователей,
поэтому её сообщения идут почти подряд:
  1. узнаём текущий последний номер (служебное «·» админу, сразу удаляется);
  2. находим рассылку в чате админа, перебирая номера назад;
  3. от неё идём по пользователям вперёд и назад, проверяя ближайшие номера.
Чтобы прочитать сообщение, скрипт пересылает его админу и сразу удаляет пересланное.
Правит/удаляет только сообщения бота, в которых есть фраза --match.

Запуск (на сервере, из /opt/bulaavina_bots):
  # сначала пробный прогон — только ищет и говорит, сколько нашёл
  course-bot-2/.venv/bin/python tools/fix_broadcast.py course-bot-2 --match "фраза из рассылки"

  # заменить текст (файл в HTML: <b>, <i>, <a href="">)
  course-bot-2/.venv/bin/python tools/fix_broadcast.py course-bot-2 --match "фраза" --edit new.txt --go

  # удалить у всех (Telegram разрешает в течение 48 часов)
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


async def try_forward(bot: Bot, admin: int, uid: int, mid: int):
    try:
        fwd = await call(bot.forward_message, admin, uid, mid, disable_notification=True)
    except (TelegramBadRequest, TelegramForbiddenError):
        return None
    await quiet_delete(bot, admin, fwd.message_id)
    return fwd


def matches(fwd, me_id: int, match: str):
    """→ True/False (это рассылка; подпись или текст) или None, если не она."""
    sender = getattr(fwd.forward_origin, "sender_user", None)
    if not sender or sender.id != me_id:
        return None
    if norm(match) in norm(fwd.text or fwd.caption or ""):
        return fwd.text is None
    return None


async def scan(bot: Bot, me_id: int, admin: int, uid: int, match: str, mids, debug=False):
    """Ищет рассылку в чате uid среди номеров mids. → (mid, is_caption) или None.
    Номера сообщений у бота сквозные для всех чатов, поэтому пересылка удаётся
    только для номеров, которые относятся к чату uid."""
    for mid in mids:
        if mid <= 0:
            break
        fwd = await try_forward(bot, admin, uid, mid)
        if fwd is not None:
            r = matches(fwd, me_id, match)
            if debug:
                print(f"    #{mid} в чате {uid}: {'РАССЫЛКА' if r is not None else 'другое'}: "
                      f"{(fwd.text or fwd.caption or '')[:60]!r}")
            if r is not None:
                return mid, r
        await asyncio.sleep(0.03)
    return None


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("bot_dir", help="папка бота, например course-bot-2")
    ap.add_argument("--match", required=True, help="фраза, которая точно есть в рассылке")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--edit", metavar="FILE", help="файл с новым текстом (HTML)")
    g.add_argument("--delete", action="store_true", help="удалить рассылку")
    ap.add_argument("--go", action="store_true", help="на самом деле менять (без него — только поиск)")
    ap.add_argument("--window", type=int, default=40, help="насколько далеко искать следующее сообщение рассылки")
    ap.add_argument("--maxback", type=int, default=5000, help="на сколько сообщений назад искать первое")
    ap.add_argument("--debug", action="store_true", help="показать, какие сообщения видны в каждом чате")
    ap.add_argument("--user", type=int, help="разобраться с одним человеком: найти ВСЕ сообщения с фразой в его чате")
    a = ap.parse_args()

    root = Path(a.bot_dir).resolve()
    env = dotenv_values(root / ".env")
    admins = [int(x) for x in (env.get("ADMIN_IDS") or "").replace(" ", "").split(",") if x]
    if not admins:
        raise SystemExit("В .env нет ADMIN_IDS — некуда пересылать сообщения для проверки")
    db_path = env.get("DB_PATH") or str(root / "bot.db")
    ids = [r[0] for r in sqlite3.connect(db_path).execute("SELECT id FROM users WHERE blocked=0 ORDER BY id")]
    new_text = Path(a.edit).read_text(encoding="utf-8").strip() if a.edit else None
    action = "удаляю" if a.delete else "правлю" if a.edit else "только ищу"
    if (a.delete or a.edit) and not a.go:
        action += " (пробный прогон: добавьте --go, чтобы применить)"
    print(f"Пользователей: {len(ids)}. Режим: {action}")

    bot = Bot(env["BOT_TOKEN"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    me = await bot.me()
    admin = admins[0]
    results: dict[int, tuple[int, bool]] = {}
    try:
        # 1. текущий последний номер сообщения бота
        probe = await call(bot.send_message, admin, "·", disable_notification=True)
        top = probe.message_id
        await quiet_delete(bot, admin, top)
        print(f"Последний номер сообщения: {top}. Ищу рассылку, может занять пару минут…")

        if a.user:
            # точечный режим: перебираем все номера назад и собираем все совпадения в чате a.user
            found = []
            for n, mid in enumerate(range(top - 1, max(0, top - 1 - a.maxback), -1), 1):
                fwd = await try_forward(bot, admin, a.user, mid)
                if fwd is not None:
                    r = matches(fwd, me.id, a.match)
                    if a.debug or r is not None:
                        print(f"  #{mid}: {'РАССЫЛКА' if r is not None else 'другое'}: "
                              f"{(fwd.text or fwd.caption or '')[:70]!r}")
                    if r is not None:
                        found.append((mid, r))
                if n % 500 == 0:
                    print(f"…проверено {n} номеров, найдено {len(found)}")
                await asyncio.sleep(0.03)
            print(f"В чате {a.user} сообщений с фразой: {len(found)}")
            for mid, is_caption in found:
                if not (a.go and (a.delete or a.edit)):
                    continue
                try:
                    if a.delete:
                        await call(bot.delete_message, a.user, mid)
                    elif is_caption:
                        await call(bot.edit_message_caption, chat_id=a.user, message_id=mid, caption=new_text)
                    else:
                        await call(bot.edit_message_text, text=new_text, chat_id=a.user, message_id=mid,
                                   disable_web_page_preview=True)
                    print(f"  #{mid}: готово")
                except (TelegramBadRequest, TelegramForbiddenError) as e:
                    print(f"  #{mid}: Telegram не дал — {getattr(e, 'message', e)}")
            return

        # 2. опорная точка: рассылка в чате админа (или первых пользователей)
        anchor = None
        for cand in [admin] + [u for u in ids if u != admin][:3]:
            res = await scan(bot, me.id, admin, cand, a.match, range(top - 1, top - 1 - a.maxback, -1), a.debug)
            if res:
                anchor = (cand, res)
                break
        if not anchor:
            raise SystemExit("Рассылку не нашёл ни у админа, ни у первых пользователей. "
                             "Проверьте фразу --match или увеличьте --maxback.")
        a_uid, a_res = anchor
        results[a_uid] = a_res
        print(f"Нашёл рассылку у {a_uid}: сообщение #{a_res[0]}")

        # 3. рассылка шла по возрастанию ID пользователей → идём от опорной точки в обе стороны
        all_ids = sorted(set(ids) | {a_uid})
        pos = all_ids.index(a_uid)
        ptr = a_res[0]
        for n, uid in enumerate(all_ids[pos + 1:], 1):
            res = await scan(bot, me.id, admin, uid, a.match, range(ptr + 1, ptr + 1 + a.window), a.debug)
            if res:
                results[uid] = res
                ptr = res[0]
            if n % 50 == 0:
                print(f"…вперёд {n}, найдено {len(results)}")
        ptr = a_res[0]
        for n, uid in enumerate(reversed(all_ids[:pos]), 1):
            res = await scan(bot, me.id, admin, uid, a.match, range(ptr - 1, ptr - 1 - a.window, -1), a.debug)
            if res:
                results[uid] = res
                ptr = res[0]
            if n % 50 == 0:
                print(f"…назад {n}, найдено {len(results)}")
        print(f"Нашёл рассылку в {len(results)} чатах.")

        # 4. правим / удаляем
        done = errors = 0
        if a.go and (a.delete or a.edit):
            for uid, (mid, is_caption) in results.items():
                try:
                    if a.delete:
                        await call(bot.delete_message, uid, mid)
                    elif is_caption:
                        await call(bot.edit_message_caption, chat_id=uid, message_id=mid, caption=new_text)
                    else:
                        await call(bot.edit_message_text, text=new_text, chat_id=uid, message_id=mid,
                                   disable_web_page_preview=True)
                    done += 1
                    if a.debug:
                        print(f"  {uid}: #{mid} готово")
                except (TelegramBadRequest, TelegramForbiddenError) as e:
                    errors += 1
                    print(f"  {uid} (#{mid}): не получилось — {getattr(e, 'message', e)}")
                await asyncio.sleep(0.05)
    finally:
        await bot.session.close()
    if a.go and (a.delete or a.edit):
        print(f"\nГотово. Изменено/удалено: {done}, ошибки: {errors}")
    else:
        print("\nЭто был пробный прогон. Добавьте --edit ФАЙЛ --go или --delete --go, чтобы применить.")


if __name__ == "__main__":
    asyncio.run(main())
