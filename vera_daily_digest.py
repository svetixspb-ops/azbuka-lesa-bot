"""Ежедневный дайджест по звонкам Веры — отчёт в Telegram.

Берёт звонки ЗА ДЕНЬ из vera_dialogs.jsonl (журнал пишет brain._log_turn),
считает детерминированную статистику (звонки, промахи поиска, поправки клиента),
просит DeepSeek/YandexGPT собрать короткий разбор и шлёт его через
@azbukalesa_bot (TELEGRAM_BOT_TOKEN) + прикладывает полные расшифровки файлом.

Сделано по образцу tyos_daily_digest.py (Бука), просьба Артёма 09.10.2026:
«хорошо бы иметь доступ к прослушиванию диалогов, чтобы выискивать косяки».

Получатели: VERA_DIGEST_CHAT_IDS, если задан, иначе ADMIN_IDS.

Из systemd-таймера (ежедневно 08:00 МСК) — vera-daily-digest.{service,timer}.
Запуск вручную:  python3 vera_daily_digest.py [YYYY-MM-DD]   (по умолчанию — вчера по МСК)
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import sys
from collections import OrderedDict
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

import llm  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DIALOGS = os.path.join(HERE, "vera_dialogs.jsonl")
MSK = ZoneInfo("Europe/Moscow")

# Клиент поправляет Веру — самый дешёвый признак, что она услышала/подобрала не то.
_CORRECTION_MARKERS = ("не прямой", "не тот", "не то", "я же", "я просил", "я говорю",
                       "нет, не", "не нужен", "не нужна", "не это", "послушайте",
                       "ещё раз", "еще раз", "повторяю", "посмотрите внимательно")

DIGEST_PROMPT = """Ты — аналитик качества голосового робота «Вера» (приём заявок по телефону,
магазин пиломатериалов «Азбука Леса»). Ниже — реальные телефонные разговоры Веры за {date}.

Расшифровки машинные: в них бывают ошибки распознавания («панкен» вместо «планкен»).
Строки «[поиск]» показывают, что Вера поняла из реплики и что нашла в каталоге — по ним
видно, промахнулась она в распознавании, в понимании или в поиске по каталогу.

Строка «КЛИЕНТ ГОВОРИЛ, НЕ РАСПОЗНАНО» — это ход, где человек говорил, а расшифровка
пришла пустая. Это сбой РАСПОЗНАВАНИЯ или связи, не понимания: не пиши про такие ходы,
что Вера «не уточнила» или «не дожала» — ей было нечего услышать. Если звонок состоит
только из таких ходов, так и скажи: клиента не было слышно.

Собери короткий отчёт СТРОГО в этом формате (без лишних заголовков):

🔴 КОСЯКИ
(1-3 пункта. Для каждого: что просил клиент → что сделала Вера → на каком шаге сломалось
— расслышала, поняла, нашла в каталоге или сформулировала ответ. Если косяков нет — «Не найдено».)

🟢 ЧТО СРАБОТАЛО
(1-2 пункта. Если данных мало — «Недостаточно данных».)

🎯 ТОП-1 ПРАВКА
(Одна самая важная конкретная правка на завтра. Одно предложение.)

Пиши по-русски, конкретно, без воды и без выдуманных проблем.

РАЗГОВОРЫ:
{dialogs}
"""


def _is_real_call(sid: str) -> bool:
    """Настоящий звонок — только сессия телефонии (`sip-…`), как и в vera_lead.py.

    Прогоны тест-бота (`test-…`) и дымовые проверки (`smoke-…`, `smk-…`) 10.10.2026
    попали в дайджест как живые звонки: в отчёте значилось «Звонков: 7» при двух
    настоящих, а один из трёх «косяков» разбирал синтетического Ивана из ночного
    прогона. Разбор мусора стоит дороже, чем его отсутствие: правки уходят в сторону.
    """
    return str(sid).startswith("sip-")


def read_sessions_for_date(target_date: datetime.date):
    """Сессии за дату: (настоящие звонки, тестовые прогоны).

    В каждом списке — [(session_id, [(role, content, extra), ...]), ...] в порядке появления.
    Разбираем только настоящие; тестовые нужны лишь для цифры в шапке.
    """
    sessions: "OrderedDict[str, list]" = OrderedDict()
    try:
        with open(DIALOGS, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    dt = datetime.datetime.fromisoformat(d.get("ts", "")).astimezone(MSK)
                except ValueError:
                    continue
                if dt.date() != target_date:
                    continue
                sid = str(d.get("session_id", "?"))
                if sid.startswith("healthcheck"):   # технические пинги мониторинга — не звонки
                    continue
                sessions.setdefault(sid, []).append((d.get("role"), d.get("content", ""), d))
    except FileNotFoundError:
        return [], []
    real = [(sid, turns) for sid, turns in sessions.items() if _is_real_call(sid)]
    tests = [(sid, turns) for sid, turns in sessions.items() if not _is_real_call(sid)]
    return real, tests


def render(sessions) -> str:
    out = []
    for sid, turns in sessions:
        out.append(f"--- Звонок {sid} ---")
        for role, content, d in turns:
            if role == "search":
                for it in d.get("items") or []:
                    found = ", ".join(it.get("найдено") or []) or "ничего"
                    line = f"[поиск] «{it.get('запрос')}» → понято {it.get('понято')} → найдено: {found}"
                    if it.get("неточно"):
                        line += f"  (ТОЧНОГО совпадения нет, отброшено: {', '.join(it['неточно'])})"
                    if it.get("сорт_не_найден"):
                        line += f"  (СОРТ НЕ СОВПАЛ: {it['сорт_не_найден']})"
                    out.append(line)
                continue
            who = {"user": "Клиент", "assistant": "Вера", "error": "ОШИБКА",
                   "unheard": "КЛИЕНТ ГОВОРИЛ, НЕ РАСПОЗНАНО"}.get(role, str(role))
            out.append(f"{who}: {content}")
        out.append("")
    return "\n".join(out)


def hard_stats(sessions) -> list[str]:
    """Детерминированные сигналы — считаются по журналу, не моделью."""
    misses: list[str] = []      # поиск вернул пусто или только неточное совпадение
    corrections: list[str] = []  # клиент поправлял Веру
    errors = 0
    unheard = 0                  # ходов, где клиент говорил, а расшифровка пустая
    unheard_secs: list[float] = []
    for sid, turns in sessions:
        for role, content, d in turns:
            if role == "search":
                for it in d.get("items") or []:
                    if not it.get("найдено"):
                        misses.append(f"«{it.get('запрос')}» — не найдено ничего")
                    elif it.get("неточно"):
                        misses.append(f"«{it.get('запрос')}» — точного нет, "
                                      f"отброшено: {', '.join(it['неточно'])}")
                    # Сорт клиента не совпал с каталогом. Раньше такого сигнала не было
                    # вовсе: 10.10.2026 Вера молча записала сорт ВС вместо просимого БЦ,
                    # и в детерминированной статистике день выглядел чистым.
                    if it.get("сорт_не_найден"):
                        misses.append(f"«{it.get('запрос')}» — сорт не совпал "
                                      f"({it['сорт_не_найден']})")
            elif role == "user":
                low = (content or "").lower()
                if any(m in low for m in _CORRECTION_MARKERS):
                    corrections.append(f"«{content[:90]}»")
            elif role == "error":
                errors += 1
            elif role == "unheard":
                # Ход, где клиент говорил, а расшифровка пустая. До 11.12.2026 таких
                # строк в журнале не было вовсе: звонок, целиком прошедший на пустых
                # ходах, в дайджест не попадал ни одной строкой (9–11.12 — один звонок
                # в отчёте против пяти живых).
                unheard += 1
                secs = d.get("seconds")
                unheard_secs.append(secs if isinstance(secs, (int, float)) else 0)
    lines = []
    if misses:
        lines.append(f"Промахи поиска: {len(misses)}")
        lines += [f"  • {m}" for m in misses[:5]]
    if corrections:
        lines.append(f"Клиент поправлял Веру: {len(corrections)}")
        lines += [f"  • {c}" for c in corrections[:5]]
    if errors:
        lines.append(f"Сбоев (нейросеть не ответила): {errors}")
    if unheard:
        total = sum(unheard_secs)
        tail = f" (речи {total:.0f} с)" if total else ""
        lines.append(f"Клиент говорил, но не распознано: {unheard} ход(ов){tail}")
    return lines


# Текст звонка весит единицы килобайт (разговор на 5 ходов — около 4.5 КБ), но журнал
# растёт бессрочно, а на сервере тесно. Аудио НЕ храним принципиально (решение Светы
# 09.10.2026): час телефонного разговора в сыром виде — под 60 МБ, это забьёт диск за
# недели. Записи голоса, если понадобятся, живут на стороне телефонии Mango.
KEEP_DAYS = 180


def rotate_journal(keep_days: int = KEEP_DAYS) -> int:
    """Выбросить из журнала записи старше keep_days. Возвращает, сколько удалено."""
    cutoff = (datetime.datetime.now(MSK) - datetime.timedelta(days=keep_days)).date()
    try:
        with open(DIALOGS, encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return 0
    keep = []
    dropped = 0
    for line in lines:
        try:
            dt = datetime.datetime.fromisoformat(json.loads(line).get("ts", "")).astimezone(MSK)
        except (json.JSONDecodeError, ValueError):
            keep.append(line)          # непонятную строку не трогаем
            continue
        if dt.date() < cutoff:
            dropped += 1
        else:
            keep.append(line)
    if dropped:
        tmp = DIALOGS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(keep)
        os.replace(tmp, DIALOGS)       # атомарно: бот пишет в этот же файл
    return dropped


def _recipients() -> list[str]:
    raw = (os.environ.get("VERA_DIGEST_CHAT_IDS") or os.environ.get("ADMIN_IDS") or "")
    return [cid.strip() for cid in raw.split(",") if cid.strip()]


async def send_telegram(text: str) -> bool:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_ids = _recipients()
    if not (token and chat_ids):
        print("TELEGRAM_BOT_TOKEN/получатели не заданы — дайджест не отправлен.")
        return False
    ok_all = True
    try:
        import aiohttp
        async with aiohttp.ClientSession() as s:
            for chat_id in chat_ids:
                async with s.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": text},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as r:
                    data = await r.json()
                if not data.get("ok"):
                    print(f"TG send failed for {chat_id}:", data)
                    ok_all = False
        return ok_all
    except Exception as e:
        print("TG send failed:", e)
        return False


async def send_telegram_document(filename: str, content: str, caption: str = "") -> bool:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_ids = _recipients()
    if not (token and chat_ids):
        return False
    ok_all = True
    try:
        import aiohttp
        async with aiohttp.ClientSession() as s:
            for chat_id in chat_ids:
                form = aiohttp.FormData()
                form.add_field("chat_id", chat_id)
                if caption:
                    form.add_field("caption", caption)
                form.add_field("document", content.encode("utf-8"), filename=filename,
                               content_type="text/plain")
                async with s.post(
                    f"https://api.telegram.org/bot{token}/sendDocument",
                    data=form,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as r:
                    data = await r.json()
                if not data.get("ok"):
                    print(f"TG document send failed for {chat_id}:", data)
                    ok_all = False
        return ok_all
    except Exception as e:
        print("TG document send failed:", e)
        return False


async def main() -> None:
    if len(sys.argv) > 1:
        target_date = datetime.date.fromisoformat(sys.argv[1])
    else:
        target_date = (datetime.datetime.now(MSK) - datetime.timedelta(days=1)).date()

    sessions, tests = read_sessions_for_date(target_date)
    date_label = target_date.strftime("%d.%m.%Y")
    header = f"📞 Дайджест Веры за {date_label}\nЗвонков: {len(sessions)}\n"
    if tests:
        header += f"Тестовых прогонов (в разбор не идут): {len(tests)}\n"

    if not sessions:
        text = header + "\nЗа этот день настоящих звонков не было."
        print(text)
        await send_telegram(text)
        return

    stats = hard_stats(sessions)
    stats_block = ("\n" + "\n".join(stats) + "\n") if stats else ""

    dialogs_full = render(sessions)
    prompt = DIGEST_PROMPT.format(date=date_label, dialogs=dialogs_full[-20000:])
    body = (await llm.chat([{"role": "user", "content": prompt}],
                           temperature=0.3, max_tokens=900)).strip()

    text = header + stats_block + "\n" + body
    print(text)
    ok = await send_telegram(text)
    print("Отправлено в Telegram:" if ok else "НЕ отправлено в Telegram (см. выше)", ok)

    ok_doc = await send_telegram_document(
        f"zvonki_vera_{target_date.isoformat()}.txt", dialogs_full,
        caption=f"Расшифровки звонков Веры за {date_label}")
    print("Файл с расшифровками отправлен:" if ok_doc else "Файл НЕ отправлен", ok_doc)

    dropped = rotate_journal()
    if dropped:
        print(f"Журнал подрезан: удалено {dropped} записей старше {KEEP_DAYS} дней.")


if __name__ == "__main__":
    asyncio.run(main())
