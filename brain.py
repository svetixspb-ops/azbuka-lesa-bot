"""Общий «мозг» Веры — расшифровка-агностичная логика диалога.

Один и тот же код используют:
- bot.py    — Telegram-обёртка (тест голос-в-голос)
- api.py    — HTTP-эндпоинт для сценария Voximplant (телефония)

Контракт: дать текст реплики клиента + идентификатор сессии (звонка) → получить
текст ответа Веры. История диалога хранится по session_id в памяти процесса.

extract → поиск по каждой позиции → контекст для LLM → ответ LLM → детерминированная
подстановка суммы доставки (тег [[DELIVERY ...]] → точная сумма из delivery.py).
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

import catalog
import delivery
import llm
import prompts

log = logging.getLogger("vera-brain")

_MSK = timezone(timedelta(hours=3))

# Журнал звонков: каждая реплика клиента, ответ Веры и что она нашла в каталоге.
# Нужен, чтобы разбирать косяки постфактум — раньше это жило только в systemd-журнале,
# который чистится (просьба Артёма 09.10.2026 «иметь доступ к прослушиванию диалогов»).
_DIALOGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vera_dialogs.jsonl")


def _log_turn(session_id: str, role: str, content: str, **extra: Any) -> None:
    """Дописать строку в журнал звонков. Журнал НИКОГДА не роняет ответ клиенту."""
    try:
        rec = {
            "ts": datetime.now(_MSK).isoformat(timespec="seconds"),
            "session_id": str(session_id),
            "role": role,
            "content": content,
        }
        rec.update(extra)
        with open(_DIALOGS_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        log.warning("dialog log failed: %s", e)


def _log_found(session_id: str, per_item: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> None:
    """Что Вера поняла из реплики и что нашла по этому в каталоге — для разбора поиска."""
    rows = []
    for it, products in per_item:
        if not (it.get("text") or "").strip():
            continue
        rows.append({
            "запрос": it.get("raw") or it.get("text"),
            "понято": {k: it.get(k) for k in ("text", "thickness_mm", "width_mm", "length_mm",
                                              "species", "grade", "quantity_pieces", "packs")
                       if it.get(k) is not None},
            "найдено": [p.get("name") for p in products[:5]],
            "неточно": next((p["loose_dropped"] for p in products if p.get("loose_dropped")), None),
            "сорт_не_найден": (f"просили {it['grade_missing']}, в наличии "
                               f"{', '.join(it.get('grades_available') or [])}"
                               if it.get("grade_missing") else None),
            "длина_не_найдена": (f"просили {it['length_missing']:g} мм, в наличии "
                                 f"{', '.join(f'{x:g}' for x in it.get('lengths_available') or [])}"
                                 if it.get("length_missing") else None),
        })
    if rows:
        _log_turn(session_id, "search", "", items=rows)
_MONTHS_RU = ("января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря")
_WEEKDAYS_RU = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


def _resolve_relative_date(text: str) -> str | None:
    """«послезавтра»/«завтра»/«в пятницу» и т.п. -> «23 сентября». None, если не распознано —
    тогда в ответе клиенту остаётся только его собственная формулировка, без выдумки даты."""
    low = text.strip().lower()
    now = datetime.now(_MSK)
    offset = None
    if "послезавтра" in low:
        offset = 2
    elif "сегодня" in low:
        offset = 0
    elif "завтра" in low:
        offset = 1
    else:
        for i, wd in enumerate(_WEEKDAYS_RU):
            if wd[:5] in low:
                delta = (i - now.weekday()) % 7
                offset = delta if delta != 0 else 7  # «в понедельник» в сам понедельник = через неделю
                break
    if offset is None:
        return None
    target = now + timedelta(days=offset)
    return f"{target.day} {_MONTHS_RU[target.month - 1]}"

HISTORY_MAX = 8  # 4 user + 4 assistant turns
# session_id — строка (Telegram uid как str, либо call-id Voximplant)
HISTORY: dict[str, list[dict[str, Any]]] = defaultdict(list)
# Накопленный заказ по сессии: product_name -> {pieces, unit_vol, length_m, total, how}.
# Нужен для ДЕТЕРМИНИРОВАННОГО расчёта доставки (объём+длина) и для сводки.
ORDER: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
# State-machine доставки по сессии: {stage, place, zone, amount, address, date}.
# stage: await_place → await_address → await_date → done.
DELIVERY: dict[str, dict[str, Any]] = defaultdict(dict)
# Товар, который Вера СЕЙЧАС обсуждает по сессии (предложила как близкое / назвала «есть … сколько?»).
# Чтобы оффер и финальный расчёт шли по ОДНОЙ позиции (один размер = несколько SKU: сухая/сырая/сорт),
# и клиент не услышал одну цену в предложении, а другую — в итоге.
LOCKED: dict[str, dict[str, Any]] = {}
# Запрошенное количество/пачки к предложенной замене, ожидающее подтверждения «да».
# Чтобы на голое «да, давайте» (без повтора числа) озвучить ИТОГ, а не молча уйти к доставке.
PENDING: dict[str, dict[str, Any]] = {}
# Сорта, по которым клиенту уже сказали «такого нет, есть вот такой» (ключ — сессия).
# Спрашивать подтверждение надо ОДИН раз: STT повторяет названный сорт в каждой
# расшифровке, и без этой памяти Вера зацикливалась бы на одном и том же вопросе.
GRADE_ASKED: dict[str, set[str]] = defaultdict(set)
# Длины, по которым уже сказали «такой нет» — чтобы не переспрашивать на каждой реплике.
LENGTH_ASKED: dict[str, set[float]] = defaultdict(set)
# Висящий вопрос «какую длину записать»: ответ клиента надо вернуть в позицию, иначе
# extract_query склеит его с прежней длиной («наличник на 2,70, давайте 2,20»).
LENGTH_PENDING: dict[str, dict[str, Any]] = {}
# Аксессуары, по которым уже уточняли вариант (цвет/объём/модель): спрашиваем ОДИН раз,
# иначе на уточнении клиента можно зациклиться.
VARIANT_ASKED: dict[str, set[str]] = defaultdict(set)
# Позиции «со слов клиента» (товара такого в каталоге нет), по которым Вера уже сказала
# «записала», и сколько раз за звонок она спрашивала по ним длину. Звонок 28.11.2026
# (брус 140 на 146): три реплики подряд получили слово в слово «Записала — брус клееный,
# 140 на 146», длину клиент назвал внутри фразы о размере, Вера её не услышала, и заявка
# ушла без длины. Теперь повтор формулируется иначе, а длину спрашиваем до ДВУХ раз за
# звонок — но никогда два вопроса подряд (звонок 18.10.2026: повтор одного вопроса
# читается как «меня не слышат», клиент трижды попросил оператора и ушёл).
REQUEST_SAID: dict[str, set[str]] = defaultdict(set)
REQUEST_LEN_ASKS: dict[str, int] = defaultdict(int)
# Позиции, по которым уже назвали ближайший каталожный размер, — оговорка «точного такого
# нет» звучит один раз на позицию, а не в каждой реплике.
NEAR_SIZE_SAID: dict[str, set[str]] = defaultdict(set)

# Имя клиента и номер, с которого он звонит — для заявки менеджеру (просьба Артёма
# 09.10.2026: «должно приходить имя, телефон, с которого человек звонил, и кратко
# о чём разговор»). Номер кладёт телефония через GET /callmeta ещё до первого слова.
NAME: dict[str, str] = {}
CALLER: dict[str, str] = {}
# Сессии, где уже прозвучало пояснение про сметный отдел. С 09.10.2026 оно говорится
# не в приветствии, а в момент ПЕРВОЙ записанной позиции: клиент звонит с готовым
# запросом, держать его полминуты монологом до того, как он сказал хоть слово, —
# плохой размен (решение Светы и Артёма).
INTRO_SAID: set[str] = set()


def _intro_once(sid: str) -> str:
    """Пояснение про приём заявки — ровно один раз за звонок, иначе пустая строка."""
    if sid in INTRO_SAID:
        return ""
    INTRO_SAID.add(sid)
    return " Сейчас сотрудники не могут ответить, поэтому заявку принимаю я — расчёт подтвердит сметный отдел."


def set_caller(session_id: str, number: str) -> None:
    """Запомнить номер звонящего (Caller ID из Asterisk) для этой сессии."""
    num = (number or "").strip()
    if num and num.lower() not in ("unknown", "anonymous", "<unknown>"):
        CALLER[str(session_id)] = num


def session_transcript(session_id: str) -> list[tuple[str, str]]:
    """Весь разговор этой сессии из журнала звонков — [(роль, текст), ...].

    Берём из файла, а не из HISTORY: история обрезана до последних ходов, а для
    сводки менеджеру нужен разговор целиком.
    """
    sid = str(session_id)
    out: list[tuple[str, str]] = []
    try:
        with open(_DIALOGS_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if str(d.get("session_id")) != sid:
                    continue
                role = d.get("role")
                if role in ("user", "assistant"):
                    out.append((role, d.get("content") or ""))
    except FileNotFoundError:
        pass
    return out

# Маркер завершения разговора: мозг ставит его в прощальную реплику, телефония
# по нему кладёт трубку (иначе на «Спасибо» клиента бот заново спрашивает «что интересует?»).
END_TAG = "[[END]]"


# Фразы прощания — по ним завершаем звонок ДЕТЕРМИНИРОВАННО (надёжнее, чем ждать [[END]] от модели).
_FAREWELL = ("хорошего дня", "хорошего вечера", "доброго дня", "доброго вечера",
             "всего доброго", "всего хорошего", "до свидания", "всего наилучшего")

# Штатное закрытие звонка. СМС-сводку убрали 10.10.2026 (решение Светы): шлюз подключит
# Артём позже, до тех пор звонок заканчивается передачей заявки в сметный отдел.
CLOSING_LINE = ("Спасибо за обращение! Передаю вашу заявку в сметный отдел, "
                "менеджер перезвонит и подтвердит заказ. Хорошего дня!")


def split_end(text: str) -> tuple[str, bool]:
    """Отделить маркер завершения: вернуть (чистый текст для озвучки, нужно_ли_завершить).

    end=True если модель поставила END_TAG ИЛИ реплика содержит фразу прощания.
    """
    clean = text.replace(END_TAG, "").strip()
    low = clean.lower()
    end = (END_TAG in text) or any(f in low for f in _FAREWELL)
    return clean, end


def reset(session_id: str) -> None:
    """Сбросить контекст диалога одной сессии."""
    sid = str(session_id)
    HISTORY.pop(sid, None)
    ORDER.pop(sid, None)
    DELIVERY.pop(sid, None)
    LOCKED.pop(sid, None)
    PENDING.pop(sid, None)
    GRADE_ASKED.pop(sid, None)
    LENGTH_ASKED.pop(sid, None)
    LENGTH_PENDING.pop(sid, None)
    VARIANT_ASKED.pop(sid, None)
    REQUEST_SAID.pop(sid, None)
    REQUEST_LEN_ASKS.pop(sid, None)
    NEAR_SIZE_SAID.pop(sid, None)
    OPERATOR_ASKED.pop(sid, None)
    TRANSFER_TARGET.pop(sid, None)
    MANAGER_REQUEST.pop(sid, None)
    OPERATOR_ACKED.discard(sid)
    CALLBACK_ACKED.discard(sid)
    NAME.pop(sid, None)
    CALLER.pop(sid, None)
    INTRO_SAID.discard(sid)


def _record_order_item(sid: str, it: dict[str, Any], products: list[dict[str, Any]]) -> None:
    """Если позиция посчитана (есть товар + количество) — запомнить её в заказе сессии.

    Хранит число штук, объём 1 шт и длину — для расчёта доставки и сводки.
    """
    import math
    if not products:
        return
    p = _pick_product(products, it)   # тот же вариант, что показываем клиенту
    # Позиция привязалась к товару — черновая строка «со слов клиента» больше не нужна.
    ORDER[sid].pop(_request_key(it), None)
    # Позиция из прайса без остатка (под заказ): в заявку пишем сам факт запроса, но без
    # цены и объёма — остатка нет, срок и стоимость подтверждает сметный отдел. Иначе
    # нулевой остаток попал бы в «итого по заказу» как обычный товар.
    if p.get("backorder") or p.get("no_price"):
        # «два рулона» модель отдаёт как packs, «две штуки» — как quantity_pieces: для
        # позиции без упаковки в каталоге это одно и то же число штук.
        qty = catalog._to_num(it.get("quantity_pieces")) or catalog._to_num(it.get("packs"))
        prev = ORDER[sid].get(p["name"]) or {}
        ORDER[sid][p["name"]] = {
            "pieces": None, "unit_vol": None, "length_m": None,
            "total": 0, "how": None, "ref": _accessory_ref(p),
            # В следующей реплике клиент количество уже не повторяет — записанное не теряем.
            "n": int(qty) if qty else prev.get("n"), "unit": "шт",
            "backorder": bool(p.get("backorder")),
            "estimate": True,   # сумму по этой позиции считает сметный отдел, не мы
        }
        return
    tot = catalog.compute_total(p, it)
    if not tot:
        return
    unit_vol = catalog.piece_volume_m3(p.get("thickness_mm"), p.get("width_mm"),
                                       p.get("length_mm"), p.get("diameter_mm"))
    pack = p.get("pack_count")
    qty = catalog._to_num(it.get("quantity_pieces"))
    packs = catalog._to_num(it.get("packs"))
    target = catalog._to_num(it.get("target_m3"))
    if pack:
        n_packs = packs if packs else (math.ceil(qty / pack) if qty else
                  (math.ceil(math.ceil(target / unit_vol) / pack) if (target and unit_vol) else None))
        pieces = int(n_packs * pack) if n_packs else None
    else:
        pieces = int(qty) if qty else (math.ceil(target / unit_vol) if (target and unit_vol) else None)
    # Поправка клиента («не прямой, а скошенный») не должна ОСТАВЛЯТЬ в заявке
    # обе позиции: записанный ранее товар с конфликтующим профилем вытесняем
    # (звонок Артёма 09.10.2026).
    def _size_tag(nm: str) -> str:
        m = re.search(r"\d+\s*[хx]\s*\d+(?:\s*[хx]\s*\d+)?", nm.lower())
        return re.sub(r"\s+", "", m.group()) if m else ""

    new_size = _size_tag(p["name"])
    for old_name in [k for k in ORDER[sid]
                     if k != p["name"]
                     and _size_tag(k) == new_size          # тот же размер, иначе это другая позиция заказа
                     and _profile_conflict(p["name"].lower(), k.lower())]:
        ORDER[sid].pop(old_name, None)
    ORDER[sid][p["name"]] = {
        "pieces": pieces,
        "unit_vol": unit_vol,
        "length_m": (p.get("length_mm") or 0) / 1000 or None,
        "total": tot["total"],
        "how": tot["how"],
        "ref": _full_ref(p),   # полное наименование для сводки заказа
        "n": tot["n"],
        "unit": tot["unit"],   # "шт" | "уп"
    }


def _request_ref(it: dict[str, Any]) -> str:
    """Наименование позиции СО СЛОВ КЛИЕНТА — когда в каталоге такого размера нет и
    привязать позицию к товару нечем. Собираем из разобранных полей, а не из расшифровки:
    в расшифровке количество («двести штук») уже есть, и в заявке оно дублировалось бы."""
    parts = [(it.get("text") or "позиция").strip()]
    th, w, l, d = it.get("thickness_mm"), it.get("width_mm"), it.get("length_mm"), it.get("diameter_mm")
    if d:
        parts.append(f"диаметр {_fmt_dim(d)}")
    elif th and w:
        parts.append(f"{_fmt_dim(th)} на {_fmt_dim(w)}")
    elif th:
        parts.append(f"толщина {_fmt_dim(th)}")
    lp = _len_phrase(l)
    if lp:
        parts.append(lp)
    if it.get("grade"):
        parts.append(f"сорт {it['grade']}")
    if it.get("target_m3"):
        parts.append(f"{it['target_m3']} м³")
    return ", ".join(parts)


def _request_key(it: dict[str, Any]) -> str:
    return "запрос: " + (it.get("text") or it.get("raw") or "позиция").strip().lower()


def _said_label(it: dict) -> str:
    """Короткий повтор того, что клиент уже назвал, — чтобы уточняющий вопрос не звучал
    так, будто предыдущую реплику не услышали (звонок 18.10.2026 16:14)."""
    label = (it.get("raw") or it.get("text") or "").strip()
    label = re.sub(r"\s+", " ", label)
    if not label or len(label) > 60:
        return ""
    return label


def _record_request_item(sid: str, it: dict[str, Any]) -> None:
    """Запомнить в заявке то, что клиент попросил, даже если товара под это в каталоге нет.

    Звонок 11.10.2026 (вагонка штиль 14х120, в каталоге 13х126): Вера отвечала «Записала —
    вагонка штиль сорт АВ, 14 на 120, три метра», а в заявке менеджеру стояло «позиции не
    записаны» — записывать было нечего, товар каталога к позиции не привязан. Менеджеру
    важно видеть сам запрос: он подберёт замену сам.
    """
    pcs = catalog._to_num(it.get("quantity_pieces"))
    pk = catalog._to_num(it.get("packs"))
    qty = pcs or pk
    prev = ORDER[sid].get(_request_key(it)) or {}
    # Единица измерения: «шесть пачек» — это НЕ шесть штук. Товара в каталоге нет, сколько
    # штук в упаковке — неизвестно, поэтому менеджеру отдаём ровно то, что сказал клиент.
    # До 22.11.2026 здесь жёстко стояло «шт», и «6 упаковок евровагонки» уходило в заявку
    # как «6 шт» — расхождение в десять раз по объёму.
    unit = "уп" if (pk and not pcs) else (prev.get("unit") if not qty else "шт")
    ORDER[sid][_request_key(it)] = {
        "pieces": None, "unit_vol": None, "length_m": None,
        "total": 0, "how": None, "ref": _request_ref(it),
        "n": int(qty) if qty else prev.get("n"), "unit": unit or "шт",
        "estimate": True, "request_only": True,
    }


def _order_summary(sid: str) -> str | None:
    """Сводка всего заказа с ОБЩЕЙ суммой — для повтора перед закрытием (просьба Артёма 2026-06-01)."""
    rows = ORDER.get(sid) or {}
    if not rows:
        return None
    parts = []
    grand = 0
    for r in rows.values():
        grand += int(r.get("total") or 0)
        n, unit = r.get("n"), r.get("unit")
        if unit == "уп" and n:
            qp = f"{int(n)} {_plural(n, 'упаковка', 'упаковки', 'упаковок')}"
        elif n:
            qp = _shtuk(n)
        else:
            qp = ""
        ref = r.get("ref") or "позиция"
        line = f"{ref} — {qp}" if qp else ref
        # Позиция без остатка идёт под заказ: в общую сумму она не входит, поэтому и в
        # сводке помечаем словами — иначе клиент решит, что итог посчитан и по ней.
        if r.get("backorder"):
            line += " — под заказ"
        elif r.get("request_only"):
            line += " — подберёт менеджер"
        elif r.get("estimate"):
            # Аксессуар без авторасчёта: в «итого» он не вошёл — говорим это вслух, иначе
            # клиент решит, что сумма посчитана и по нему.
            line += " — посчитает менеджер"
        parts.append(line)
    body = "; ".join(parts)
    body = body[:1].upper() + body[1:]   # сводка идёт новым предложением после «Давайте повторим»
    # Все позиции под заказ — суммы нет, «Итого 0 ₽» говорить нельзя.
    if not grand:
        return (f"Давайте повторим ваш заказ. {body}. Стоимость и срок по этим позициям "
                f"подтвердит менеджер — передам заявку в сметный отдел.")
    return (f"Давайте повторим ваш заказ. {body}. Итого по заказу {_rubles(grand)} — "
            f"это предварительная стоимость, точную озвучит менеджер.")


def _order_volume_length(sid: str) -> tuple[float | None, float | None]:
    """Суммарный объём (м³) и максимальная длина (м) накопленного заказа."""
    vol = 0.0
    maxlen = 0.0
    have_vol = False
    for r in ORDER[sid].values():
        if r.get("pieces") and r.get("unit_vol"):
            vol += r["pieces"] * r["unit_vol"]
            have_vol = True
        if r.get("length_m"):
            maxlen = max(maxlen, r["length_m"])
    return (vol if have_vol else None), (maxlen or None)


# Круглые товары: extract часто кладёт диаметр в thickness_mm (клиент говорит «столб 100»
# без слова «диаметр»). Для них толщину без ширины трактуем как диаметр.
_CYL_WORDS = ("столб", "бревн", "брёвн", "опор", "свая", "сва́", "кругл",
              "колья", "кольев", "колыш", "жерд")


def _pick_product(products: list[dict[str, Any]], it: dict[str, Any]) -> dict[str, Any] | None:
    """Выбрать лучший вариант среди совпадений одного размера.

    Сначала уважаем явно названный клиентом сорт (_grade_filter) — иначе, при нескольких
    сортах одного размера, дефолт «первый по остатку» может подсунуть самый залежавшийся
    (обычно ВС) вместо запрошенного (баг Артёма 23.09 — рейка/доска игнорировали сорт АВ).
    Если клиент назвал количество и есть варианты с ДОСТАТОЧНЫМ остатком — берём из них
    самый дешёвый (не гоним в «нехватку» из-за другого варианта с малым остатком).
    Иначе — первый по умолчанию (сортировка поиска = по убыванию остатка).
    """
    if not products:
        return None
    products = _grade_filter(it, products)
    req = catalog._to_num(it.get("quantity_pieces"))
    if req:
        enough = [p for p in products if not p.get("pack_count") and (p.get("count") or 0) >= req]
        if enough:
            return min(enough, key=lambda p: p.get("price") or 0)
    return products[0]


def _eff_dims(it: dict[str, Any]) -> tuple[Any, Any, Any]:
    """Размеры позиции с поправкой на круглый товар: «столб 100», «колья 80» — это диаметр.

    Тот же разворот, что делает поиск; выделен отдельно, чтобы проверка «нашли ли мы
    размер клиента» смотрела на те же поля, что и поиск.
    """
    text = (it.get("text") or "").lower()
    thickness, width, diameter = it.get("thickness_mm"), it.get("width_mm"), it.get("diameter_mm")
    if any(w in text for w in _CYL_WORDS) and not diameter and thickness and not width:
        diameter, thickness = thickness, None
    return thickness, width, diameter


def _search_item(it: dict[str, Any]) -> list[dict[str, Any]]:
    """Поиск по одной товарной позиции с ослабленным fallback."""
    thickness, width, diameter = _eff_dims(it)

    # Сорт отдаём в SQL (catalog.search), а не фильтруем после: выборка обрезана до 8
    # позиций по убыванию остатка, и нужный сорт в неё мог не попасть. Звонок 02.12.2026,
    # 12:54: сорт С был на складе, но не попал в топ-8 по вагонке, и Вера сказала «нет».
    products = catalog.search(
        text=it.get("text") or None,
        thickness_mm=thickness,
        width_mm=width,
        length_mm=it.get("length_mm"),
        diameter_mm=diameter,
        species=it.get("species"),
        grade=_canon_grade(it.get("grade") or "") or None,
    )
    if not products and it.get("text"):
        products = catalog.search_loose(it["text"], limit=8)
    # Ни в наличии, ни среди похожего — ищем по всему прайсу: позиция может быть «под заказ»
    # (мембраны, плёнки, профили лежат с нулевым остатком, см. catalog.search_backorder).
    if not products and it.get("text"):
        products = catalog.search_backorder(it["text"])
    return products


def _build_context_block(per_item: list[tuple[dict[str, Any], list[dict[str, Any]]]],
                          asked_avail: bool = False, asked_price: bool = False) -> str:
    """Контекст для LLM, сгруппированный по позициям запроса клиента.

    asked_avail/asked_price — клиент спросил про наличие/цену НАПРЯМУЮ в этой реплике (разворот
    Артёма 22.09.2026). По умолчанию (оба False) Вера не сверяется с остатком вслух и не называет
    цену — просто фиксирует заявку; цену итога клиент услышит в конце разговора (см. _order_summary)."""
    if not per_item:
        return ("В этой реплике товара нет — это приветствие, уточнение, подтверждение (да/нет/спасибо) "
                "или завершение разговора. Продолжай по контексту истории диалога: если заказ уже собран "
                "и клиент подтверждает/завершает — двигайся к закрытию (доставка → имя → прощание), "
                "НЕ начинай разговор заново и НЕ спрашивай «что вас интересует». Если разговор только начался "
                "и клиент молчит/поздоровался — мягко уточни, что интересует.")
    blocks = ["Позиции из запроса клиента и найденные по ним товары "
              "(используй ТОЛЬКО эти товары, не выдумывай и не бери цены по памяти):"]
    for i, (it, products) in enumerate(per_item, 1):
        label = it.get("raw") or it.get("text") or "позиция"
        hints = []
        if it.get("grade"):
            hints.append(f"сорт {it['grade']}")
        if it.get("diameter_mm"):
            hints.append(f"диаметр {it['diameter_mm']} мм")
        if it.get("target_m3"):
            hints.append(f"нужно {it['target_m3']} м³")
        if it.get("quantity_pieces"):
            hints.append(f"нужно {it['quantity_pieces']} шт")
        if it.get("packs"):
            hints.append(f"нужно {it['packs']} уп")
        hint_s = f" — {', '.join(hints)}" if hints else ""
        blocks.append(f"\nПозиция {i}: «{label}»{hint_s}")
        # Товар найден только после выбрасывания слов из запроса — значит точного
        # совпадения в каталоге нет, это лишь похожая позиция. Говорим об этом прямо,
        # иначе Вера фиксирует её как заказанную (звонок Артёма 09.10.2026: клиент
        # просил планкен СКОШЕННЫЙ, записан был планкен ПРЯМОЙ).
        dropped = next((p["loose_dropped"] for p in products if p.get("loose_dropped")), None)
        if dropped:
            miss = ", ".join(f"«{w}»" for w in dropped)
            blocks.append(f"  — ВНИМАНИЕ: точного совпадения по {miss} в каталоге НЕ найдено. "
                          f"Товары ниже — ПОХОЖИЕ, а не то, что просил клиент. НЕ записывай их "
                          f"в заявку как заказанное и НЕ говори «записала». Скажи честно: точно "
                          f"такого в каталоге не вижу, предложи похожее как альтернативу "
                          f"(«есть вот такое — подойдёт?») либо передай позицию в сметный отдел. "
                          f"ВАЖНО: товары ниже РЕАЛЬНО ЕСТЬ в каталоге и в наличии — не найдено "
                          f"только уточнение {miss}. Говорить «такого товара у нас нет», «мы этим "
                          f"не занимаемся» или «как готовых изделий у нас нет» НЕЛЬЗЯ: отказ "
                          f"касается уточнения, а не всей категории — назови то, что ниже.")
        # Клиент назвал размер, а среди найденных НЕТ НИ ОДНОГО с таким размером: поиск
        # отдал соседний (разбор недели 03-09.11.2026: «колья 80 мм» → каталожные 60 мм,
        # «брус 60 на 80» → клееный 75х75). Слово клиента при этом не выбрасывалось, поэтому
        # пометки loose_dropped нет — и правило из промпта до этого хода не достаёт.
        # Говорим прямо в контексте, иначе уходит молчаливая подмена размера.
        eff_th, eff_w, eff_d = _eff_dims(it)
        dim_miss = []
        for want, key, word in ((eff_d, "diameter_mm", "диаметр"),
                                (eff_th, "thickness_mm", "толщина"),
                                (eff_w, "width_mm", "ширина")):
            want = catalog._to_num(want)
            if want is None:
                continue
            have = sorted({v for v in (catalog._to_num(p.get(key)) for p in products) if v is not None})
            if have and not any(abs(v - want) <= 1.0 for v in have):
                near = ", ".join(_fmt_dim(v) for v in have[:3])
                dim_miss.append(f"{word} {_fmt_dim(want)} — в каталоге только {near}")
        if dim_miss:
            blocks.append("  — ВНИМАНИЕ: размера, который назвал клиент, среди товаров ниже НЕТ: "
                          + "; ".join(dim_miss) + ". Скажи это ВСЛУХ и назови отличие прямо "
                          "(«точно восьмидесяти нет, есть шестьдесят — подойдёт?»). НЕ записывай "
                          "соседний размер как заказанный, пока клиент не согласился, и в повторе "
                          "заказа называй размер КЛИЕНТА, а не каталожный.")
        # Клиент назвал сорт, которого у найденных позиций нет. Молча подставить ближайший
        # нельзя: клиент будет уверен, что заказал своё (звонок 10.10.2026 — просил сорт БЦ,
        # в заявку ушёл ВС). См. _mark_grade_mismatch.
        if it.get("grade_missing"):
            have = ", ".join(it.get("grades_available") or [])
            blocks.append(f"  — ВНИМАНИЕ: клиент назвал сорт {it['grade_missing']}, а в наличии "
                          f"по этому размеру только сорт {have}. НЕ записывай позицию молча и НЕ "
                          f"говори «записала»: сначала скажи прямо, что сорта {it['grade_missing']} "
                          f"по этому размеру нет, назови, какой есть ({have}), и спроси, брать ли "
                          f"его. Записывай только после ответа клиента. Сорт в названии не "
                          f"переставляй и свой не придумывай.")
        # Длины, которую назвал клиент, нет ни у одной найденной позиции. Записать её
        # молча — значит отпустить человека с уверенностью, что товар такой длины есть
        # (звонок 14.10.2026 про наличник 2,70). См. _mark_length_mismatch.
        if it.get("length_missing"):
            want = _len_phrase(it["length_missing"])
            have = ", ".join(_len_phrase(x) for x in it.get("lengths_available") or [])
            blocks.append(f"  — ВНИМАНИЕ: клиент назвал длину {want}, а по этому товару "
                          f"в наличии только {have}. НЕ записывай {want} молча и НЕ говори "
                          f"«записала»: сначала скажи прямо, что такой длины нет, назови, "
                          f"какая есть ({have}), и спроси — записать её или оставить {want} "
                          f"на подбор менеджеру. Записывай только после ответа клиента.")
        # Слишком много совпадений И вообще без параметров → НЕ зачитываем список
        # (для голоса длинный перечень = плохо), просим уточнить ОДИН параметр.
        # Если вариантов и так МАЛО (≤3) — уточнять нечего, выбирать не из чего: показываем
        # их сразу, даже если клиент не назвал ни одного параметра (баг Артёма 21.09 — «ДВП»:
        # в наличии всего 1 позиция, а Вера зациклилась в «назовите длину», «назовите толщину»,
        # хотя выбирать было решительно не из чего). Если ни один из показанных не подойдёт
        # клиенту — обычный сценарий сметного отдела (см. ветку "иначе не подошло" в промпте).
        no_params = not any(it.get(k) for k in ("thickness_mm", "width_mm", "length_mm", "diameter_mm", "grade", "target_m3", "quantity_pieces", "packs"))
        # Есть ли вообще сорт у найденных позиций — чтобы Вера не спрашивала про сорт там, где его нет.
        # (было: смотрели только в поле sort — для рейки/доски оно пустое, сорт зашит в название,
        # бот считал что сорта нет вообще и не только не спрашивал, а активно игнорировал названный клиентом)
        has_grade = any(_product_grade(p) for p in products) if products else False
        has_qty = any(it.get(k) for k in ("quantity_pieces", "packs", "target_m3"))
        # Позиция есть в прайсе, но без остатка (catalog.search_backorder) — проверяем ПЕРВОЙ:
        # ветки ниже считают цену и остаток, а по нулевому остатку их называть нельзя.
        if products and all(p.get("backorder") for p in products):
            names = "; ".join(p["name"] for p in products[:3])
            blocks.append(f"  — это ЕСТЬ в прайсе склада, но без остатка: позиция ПОД ЗАКАЗ. Найдено: {names}. "
                          f"Назови позицию клиенту (модель с цифрами — обязательно, AM 150 и AM 130 разные), "
                          f"скажи, что она идёт под заказ, и запиши в заявку: срок и стоимость подтвердит "
                          f"сметный отдел. Цену и остаток по ней НЕ называй — остаток нулевой. НЕ говори "
                          f"«нет в каталоге»/«не продаём». Если количество не названо — спроси его.")
        elif products and len(products) > 3 and no_params:
            narrow_by = "размер и влажность" if not has_grade else "размер, влажность или сорт"
            blocks.append(f"  — в наличии {len(products)} вариантов. "
                          f"НЕ перечисляй их клиенту списком — задай ОДИН короткий уточняющий вопрос "
                          f"про {narrow_by}, чтобы сузить до 1-2 вариантов.")
            if not has_grade:
                blocks.append("  — ВНИМАНИЕ: сорт у этих позиций НЕ указан — про сорт НЕ спрашивай и сорта НЕ выдумывай.")
        elif products:
            req_qty = catalog._to_num(it.get("quantity_pieces"))
            primary = _pick_product(products, it)
            # Если подобран вариант с достаточным остатком — показываем ТОЛЬКО его
            # (не сыплем альтернативами с малым остатком и ложной «нехваткой»).
            enough_ok = bool(req_qty) and not primary.get("pack_count") and (primary.get("count") or 0) >= req_qty
            show = [primary] if enough_ok else products[:5]
            for p in show:
                line = "  — " + catalog.format_product_line(p)
                tot = catalog.compute_total(p, it)
                if tot:
                    price_note = "ИТОГ (точно, не пересчитывай)" if (asked_price or asked_avail) else \
                        "ИТОГ для справки — НЕ озвучивай сумму сейчас, только если клиент прямо спросит цену; иначе прозвучит в конце разговора"
                    line += f"  | {price_note}: {tot['how']}"
                blocks.append(line)
                # Запрошено больше, чем в наличии.
                cnt = p.get("count") or 0
                if req_qty and not p.get("pack_count") and req_qty > cnt:
                    if asked_avail:
                        blocks.append(f"    ВНИМАНИЕ: клиент просит {int(req_qty)} шт, а в наличии только {cnt}. "
                                      f"Скажи, что в наличии {cnt} шт: предложи оформить {cnt} сейчас, "
                                      f"а недостающее передать в сметный отдел под заказ. НЕ оформляй {int(req_qty)} молча.")
                    else:
                        blocks.append(f"    Наличие клиент не спрашивал — про нехватку ({cnt} из {int(req_qty)}) "
                                      f"вслух НЕ говори. Просто запиши {int(req_qty)} шт как есть, менеджер уточнит.")
            if not has_grade:
                blocks.append("  — сорт у этой позиции НЕ указан — про сорт НЕ спрашивай.")
            if len(products) <= 2 and not has_qty:
                blocks.append("  — количество клиент пока не назвал: спроси, сколько штук нужно "
                              "(для столбов/штучного товара — именно в ШТУКАХ, не в кубах). "
                              "Про наличие говори, только если клиент сам спросил.")
        else:
            blocks.append("  — этого нет в переданном каталоге. НЕ говори «недоступно»/«не продаём»/«нет в продаже»/"
                          "«пока недоступно к заказу». Запиши позицию в заявку и скажи, что передашь её в сметный отдел — "
                          "менеджер подберёт и перезвонит. Если уместно, спроси нужное количество.")
    return "\n".join(blocks)


# Сигналы, что клиент сразу перешёл к заказу (а не назвал имя) — тогда обычный ход с LLM.
_ORDER_SIGNALS = (
    "доск", "брус", "вагонк", "пиломат", "террас", "имитац", "блок", "хаус", "рейк",
    "штакет", "забор", "сорт", "лиственниц", "сосн", "хво", "куб", "метр", "мм",
    "размер", "цен", "стоимост", "наличи", "достав", "профиль", "планкен",
)
_NAME_LEADINS = ("меня зовут ", "зовут меня ", "моё имя ", "мое имя ", "меня ", "это ",
                 "зовут ", "можно ", "я ")
# Служебные слова представления: сами по себе именем не бывают. Звонок 17.10.2026 15:12
# «Здравствуйте зовут меня антон» → Вера ответила «Очень приятно, Меня Антон!» и человек
# бросил трубку: лидин «зовут » срезался, а «меня» уехало в имя.
_NAME_SERVICE_WORDS = {"зовут", "меня", "мне", "моё", "мое", "мой", "моя", "имя", "это",
                       "я", "можно", "будьте", "добры", "пожалуйста"}
# Не имена: приветствия/служебные слова — на них отвечаем без подстановки имени.
_NOT_NAMES = {
    "здравствуйте", "здравствуй", "привет", "приветствую", "добрый", "доброе", "добрая",
    "день", "утро", "вечер", "ночи", "алло", "ало", "да", "слушаю", "говорите", "хорошо",
    "ага", "угу", "нет", "извините", "простите", "девушка",
    # Растерянность и переспрос. Звонок 11.10.2026 10:28: человек не понял приветствия и
    # сказал «Что? Чего?» — Вера ответила «Очень приятно, Что? Чего!» и записала это
    # ИМЕНЕМ в заявку менеджеру. Человек бросил трубку через сорок секунд.
    "что", "чего", "чё", "че", "кто", "как", "какой", "куда", "где", "почему", "зачем",
    "повторите", "повтори", "слышно", "непонятно", "понятно", "мужчина", "женщина",
    "это", "ну", "так", "ой", "эм", "а",
    "меня", "мне", "моё", "мое", "имя", "зовут",
}
# Имена самой Веры: «Привет, Вера» — это обращение К НЕЙ, а не имя клиента
# (то же правило жёстко прописано в prompts.py). Но когда Вера САМА спросила
# «как вас записать в заявке?» — ответ это имя по определению, и запрет надо снять:
# звонок 14.10.2026 17:15 — клиентку звали Елена, она представилась дважды, а заявка
# на 6 150 ₽ ушла в сметный отдел с пустым именем, только с телефоном.
_BOT_OWN_NAMES = {"вера", "верочка", "елена"}
_NOT_NAMES |= _BOT_OWN_NAMES


# Первая реплика, по которой слышно: человек не понял, куда попал, и переспрашивает.
# Отвечать на это «Очень приятно!» — значит подтвердить его подозрение, что с ним говорит
# автомат, который не слушает (звонок 11.10.2026 10:28: «Что? Чего?» → «Очень приятно,
# Что? Чего!» → трубка через сорок секунд).
_CONFUSED_PHRASE_RE = re.compile(
    r"(повтор(и|ите)|не\s+слыш|плохо\s+слыш|не\s+пон(ял|яла|имаю)|куда\s+я\s+попал|"
    r"это\s+кто|кто\s+это|что\s+за)", re.IGNORECASE)
# Слова, из которых состоит растерянный переспрос и ничего больше. Проверяем, что ВСЯ
# короткая реплика собрана только из них: «Что? Чего?» — растерянность, «А мне нужен
# брус» — нет, хотя и начинается с «а».
_CONFUSED_WORDS = {
    "что", "чего", "чё", "че", "а", "как", "кто", "это", "там", "вы", "вас", "вам",
    "говорите", "сказали", "сказала", "слышно", "простите", "извините", "эм", "ой",
}


def _is_confused(text: str) -> bool:
    """Первая реплика звучит как растерянный переспрос, а не как имя или заказ."""
    t = text.strip()
    if _CONFUSED_PHRASE_RE.search(t):
        return True
    words = [w.strip(".,!?;:«»\"'()-").lower() for w in t.split()]
    words = [w for w in words if w]
    if not words or len(words) > 4:
        return False
    return all(w in _CONFUSED_WORDS for w in words)


def _maybe_name(text: str, *, asked: bool = False) -> str | None:
    """Первый ход после приветствия: вычленить имя.

    None  → это не имя (клиент сразу про заказ) → обычный LLM-ход.
    ""    → похоже на имя, но чисто не вычленили → поприветствуем без имени.
    "Имя" → вычлененное имя.

    asked=True — Вера сама спросила «как вас записать в заявке?». Тогда собственные
    имена Веры (_BOT_OWN_NAMES) считаются именем клиента: на прямой вопрос человек
    отвечает своим именем, а не окликает оператора.
    """
    t = text.strip().strip(".!,?")
    low = t.lower()
    if any(s in low for s in _ORDER_SIGNALS) or any(c.isdigit() for c in t):
        return None
    # Срезаем приветствие ПЕРЕД разбором: «Здравствуйте, меня зовут Сергей» — это имя
    # Сергей, а не служебное слово. Раньше «здравствуйте» ловилось в _NOT_NAMES, и имя
    # терялось целиком (найдено на тестовом прогоне нового сценария 09.10.2026).
    t = re.sub(r"^\s*(здравствуй(те)?|добрый\s+(день|вечер)|доброе\s+утро|приветствую|привет|алло|ало)\b[\s,.!-]*",
               "", t, flags=re.IGNORECASE).strip()
    # Лидины срезаем В ЦИКЛЕ: «зовут меня Антон» — это два лидина подряд, и за один
    # проход оставалось «меня Антон» (звонок 17.10.2026 15:12).
    for _ in range(3):
        low = t.lower()
        for p in _NAME_LEADINS:
            if low.startswith(p):
                t = t[len(p):].strip()
                break
        else:
            break
    # Знаки препинания снимаем С КАЖДОГО слова, а не только с краёв строки: на том же
    # звонке 11.10.2026 слово приходило как «Что?» и мимо _NOT_NAMES проскакивало,
    # потому что сравнивалось «что?» со «что».
    words = [w.strip(".,!?;:«»\"'()-") for w in t.split()]
    words = [w for w in words if w]
    if not words:
        return ""
    banned = (_NOT_NAMES - _BOT_OWN_NAMES) if asked else _NOT_NAMES
    clean = not any(w.lower() in banned for w in words)
    if clean and 1 <= len(words) <= 2 and all(w[:1].isalpha() for w in words):
        return " ".join(w.capitalize() for w in words)
    # Имя внутри фразы: «Здравствуйте, меня зовут Александр» — регуляркой по всему тексту.
    inner = _name_in_text(text, asked=asked)
    if inner:
        return inner
    # Короткая фраза, где кроме служебных слов остался ровно один кандидат:
    # «Андрей зовут меня» → Андрей. Длинные фразы сюда не попадают — там уже просьба,
    # а не представление, и её разбирает модель.
    if len(words) <= 4:
        rest = [w for w in words
                if w.lower() not in _NAME_SERVICE_WORDS and w.lower() not in banned]
        if len(rest) == 1 and rest[0][:1].isalpha() and len(rest[0]) >= 2:
            return rest[0].capitalize()
    return ""


# «…меня зовут Александр, можно Ирину» — имя стоит внутри длинной реплики. Простой разбор
# по началу строки его не видит, и до 19.10.2026 такие звонки шли с пустым именем в заявке.
_NAME_IN_TEXT_RE = re.compile(
    r"\b(?:меня\s+зовут|зовут\s+меня|мо[её]\s+имя|я\s+—|это)\s+([А-ЯЁа-яё]{2,20})\b",
    re.IGNORECASE)


def _name_in_text(text: str, *, asked: bool = False) -> str:
    """Имя, названное внутри длинной реплики. "" — не нашли."""
    banned = (_NOT_NAMES - _BOT_OWN_NAMES) if asked else _NOT_NAMES
    for m in _NAME_IN_TEXT_RE.finditer(text or ""):
        cand = m.group(1)
        low = cand.lower()
        if low in banned or low in _NAME_SERVICE_WORDS:
            continue
        return cand.capitalize()
    return ""


# Первая реплика несёт не представление, а просьбу: «Здравствуйте, а Ирину будьте добры,
# Александр». Шаблонное «Очень приятно! Расскажите, что вам нужно» на такое — это ответ
# мимо: человек уже сказал, что ему нужно, и повторяет во второй раз (звонки 17–18.10.2026).
def _carries_request(text: str) -> bool:
    t = re.sub(r"^\s*(здравствуй(те)?|добрый\s+(день|вечер)|доброе\s+утро|приветствую|привет|алло|ало)\b[\s,.!-]*",
               "", (text or "").strip(), flags=re.IGNORECASE)
    words = [w for w in (w.strip(".,!?;:«»\"'()-") for w in t.split()) if w]
    meaningful = [w for w in words if w.lower() not in _INTRO_ONLY_WORDS]
    return len(meaningful) >= 4


# Слова самого представления: «меня зовут Анна Петровна» — это ещё не просьба.
_INTRO_ONLY_WORDS = {"зовут", "меня", "мне", "моё", "мое", "имя", "я", "это"}


# ─────────────────────────────────────────────────────────────────────────────
# ДЕТЕРМИНИРОВАННАЯ товарная реплика: цену и итог считает и ОЗВУЧИВАЕТ код, не LLM.
# Нейросеть в длинном диалоге путает цены между позициями и выдумывает несуществующие
# размеры (баг на звонке 2026-05-31). Поэтому для одиночной определённой позиции фразу
# с ценой/итогом строит код по каталогу. Мультизаказ и уточнения — остаются за LLM,
# но LLM запрещено называть цифры цен (правило в prompts.py).
# ─────────────────────────────────────────────────────────────────────────────
_LEN_WORD = {1: "один", 2: "два", 3: "три", 4: "четыре", 5: "пять", 6: "шесть"}
_DESC_WORDS = ("профилирован", "антисептир", "биозащит", "огнезащит", "окрашен", "камерн", "сух",
               "завальцован", "строган")
_NATURAL_MOISTURE_MARK = ("естествен",)
_CHEAP_WORDS = ("дешевл", "подешевл", "недорог", "эконом", "бюджет", "попроще")
# Прямой вопрос про наличие/цену (разворот Артёма 22.09.2026): по умолчанию Вера в это НЕ лезет,
# отвечает предметно только когда клиент спросил явно.
_AVAIL_Q_WORDS = ("наличи", "есть ли", "сколько есть", "сколько у вас", "остал", "в продаже", "сейчас есть")
_PRICE_Q_WORDS = ("цен", "стоит", "стоимост", "почём", "почем", "сколько буд", "сколько выйдет")
# Обработка-пропитка (биозащита/огнезащита): если нет готового — делаем за 1-2 дня (просьба Артёма 2026-06-01).
_TREATMENT_WORDS = ("антисептир", "биозащит", "огнезащит", "антипир", "пропит")
# Покраска — отдельная услуга: без поиска цены/количества, заявка менеджеру (просьба Артёма 2026-06-01).
_PAINT_WORDS = ("покрас", "покраш", "окрас", "окраш", "крашен", "колер", "тонир")


def _wants_natural_moisture(raw: str) -> bool:
    """Клиент прямо просит НЕ сухую доску («естественной влажности» / «не сухая» / «не сухой»).

    Баг 2026-09: подстрока «сух» есть и в «не сухая» — без этой проверки код читал отрицание
    как запрос сухой доски и зацикливался, переспрашивая/подтверждая сухую снова и снова."""
    if any(w in raw for w in _NATURAL_MOISTURE_MARK):
        return True
    return re.search(r"\bне\s+\S*сух", raw) is not None


def _wants_unplaned(raw: str) -> bool:
    """Клиент прямо просит НЕстроганную доску («нестроганная» / «не строганная»).

    Симметрично _wants_natural_moisture: подстрока «строган» есть и в «нестроганная»,
    без этой проверки отрицание читалось бы как запрос строганной."""
    if "нестроган" in raw:
        return True
    return re.search(r"\bне\s+\S*строган", raw) is not None


def _desc_words_in(raw: str) -> list[str]:
    """Слова-исполнения из _DESC_WORDS, которые клиент ПОЛОЖИТЕЛЬНО запросил (без отрицания)."""
    natural = _wants_natural_moisture(raw)
    unplaned = _wants_unplaned(raw)
    words = []
    for w in _DESC_WORDS:
        if w not in raw:
            continue
        if w == "сух" and natural:
            continue
        if w == "строган" and unplaned:
            continue
        words.append(w)
    return words


def _asks_availability(text: str) -> bool:
    """Клиент ПРЯМО спросил про наличие/остатки — только тогда Вера в них лезет (Артём 22.09.2026)."""
    t = text.lower()
    return any(w in t for w in _AVAIL_Q_WORDS)


def _asks_price(text: str) -> bool:
    """Клиент ПРЯМО спросил про цену — только тогда Вера называет её сразу, а не в конце разговора."""
    t = text.lower()
    return any(w in t for w in _PRICE_Q_WORDS)


# «Пусть мне кто-нибудь перезвонит» / «пусть наберут» / «свяжитесь со мной».
# Берём только формы с явным адресатом-человеком, чтобы не ловить собственные обороты
# Веры в расшифровке и вопросы вида «а менеджер перезвонит?» (это вопрос, не просьба).
_CALLBACK_RE = re.compile(
    r"(перезвон|перезван|набер[иёеут]|свяж[иет]|связа(?:ть|т)ся|позвон)", re.I)
_CALLBACK_ASKER_RE = re.compile(r"(пусть|прош|хочу|нужно|надо|можно|мне\b|со мной|мен[яе]\b)", re.I)
# Текст подтверждения просьбы о звонке. Номер не спрашиваем — он приходит из телефонии.
_CALLBACK_ACK = "Да, конечно — передам, менеджер вам перезвонит."
# Сессии, где просьбу о звонке уже подтвердили: повторять в каждой реплике незачем.
CALLBACK_ACKED: set[str] = set()


# ── Просьба «соедините с человеком» ──────────────────────────────────────────
# Самый частый запрос в живых звонках: 5 из 7 за 17–18.10.2026. До 19.10 Вера отвечала
# импровизацией нейросети — «живых сотрудников на линии нет», что звучит как «людей тут
# и не будет». Клиент Виктор попросил трижды и ушёл. Теперь ответ детерминированный:
# честный, с графиком склада и без слова «нет».
# «соединение шип-паз» — НЕ просьба соединить, поэтому только личные формы глагола.
_OPERATOR_RE = re.compile(
    r"(соедин(и|ите|ить|яйте)\b|переключ(и|ите|ить)\b|перевед(и|ите|ите\s+на)\b|"
    r"оператор|с\s+менеджером|менеджера\s+(можно|дайте|позов)|"
    r"жив(ого|ой|ую|ым)\s+(человек|связ|сотрудник)|"
    r"к\s+телефону|позов[иь]те|трубку\s+перед|дайте\s+(кого|кому|человек))",
    re.IGNORECASE)
# Сколько раз за звонок клиент просил человека: на второй раз перестаём уговаривать.
OPERATOR_ASKED: dict[str, int] = defaultdict(int)
# Кого именно просил клиент — имя сотрудника или отдел, словами клиента («с Ириной»,
# «с отделом кадров», «с продавцом»). Раньше на всё это уходил ОДИН текст про менеджера,
# и адресат не оставался ни в ответе, ни в заявке: 02.12.2026 три звонка подряд
# («с продавцом», «с Ириной» дважды, «с отделом кадров») получили одну и ту же реплику,
# а Леонид, попросив Ирину, ещё и услышал в ответ просьбу рассказать, что нужно.
TRANSFER_TARGET: dict[str, str] = {}
# Сколько раз клиент вообще просил живого менеджера (соединить ИЛИ перезвонить) — считаем
# на каждой реплике, даже если ход ушёл в заказ или к нейросети. По этому счётчику заявка
# уходит менеджеру с пометкой «просил связи» (просьба Артёма 20.10.2026).
MANAGER_REQUEST: dict[str, int] = defaultdict(int)
# Подтверждение просьбы о менеджере говорим ОДИН раз за звонок (как CALLBACK_ACKED).
OPERATOR_ACKED: set[str] = set()

# Склад в Красном Селе: пн–пт 9–18, сб и вс — выходные (тот же график в prompts.py).
# Зимний режим с 05.11.2026 (просьба Артёма): суббота стала выходной, раньше была 9–15.
_WORK_HOURS = {0: (9, 18), 1: (9, 18), 2: (9, 18), 3: (9, 18), 4: (9, 18), 5: None, 6: None}


def _callback_promise(now: datetime | None = None) -> str:
    """Когда реально перезвонит менеджер — считает код по графику склада, не нейросеть."""
    now = now or datetime.now(_MSK)
    today = _WORK_HOURS.get(now.weekday())
    if today and today[0] <= now.hour < today[1]:
        return "менеджер перезвонит сегодня, как освободится"
    if today and now.hour < today[0]:
        return "менеджер перезвонит сегодня с девяти утра"
    # Рабочий день уже закрыт или выходной — ищем ближайший рабочий день.
    for i in range(1, 8):
        d = (now.weekday() + i) % 7
        if _WORK_HOURS.get(d):
            if i == 1:
                return "менеджер перезвонит завтра с девяти утра"
            return f"менеджер перезвонит в {_WEEKDAYS_RU[d]} с девяти утра"
    return "менеджер перезвонит в ближайший рабочий день"


def _today_block(now: datetime | None = None) -> str:
    """Какой сегодня день и открыт ли склад СЕЙЧАС — считает код, не нейросеть.

    Зачем: системный промпт статичен, даты в нём нет, и модель не знает, какой
    сегодня день. В выходной 21–22.11.2026 клиентка Гуля спросила «сегодня работает
    магазин, ой база» — Вера ответила «сегодня работает, с девяти до восемнадцати»,
    хотя в зимнем режиме и суббота, и воскресенье выходные (скрин Артёма от 22.11).
    График в промпте был верный, не хватало только «сегодня = выходной». Откат:
    убрать второй system-блок в сборке msgs.
    """
    now = now or datetime.now(_MSK)
    today = _WORK_HOURS.get(now.weekday())
    date_s = (f"{_WEEKDAYS_RU[now.weekday()]}, {now.day} {_MONTHS_RU[now.month - 1]} "
              f"{now.year} года, {now.strftime('%H:%M')} МСК")
    if today is None:
        state = f"Склад СЕГОДНЯ НЕ РАБОТАЕТ: {_WEEKDAYS_RU[now.weekday()]} — выходной."
    elif now.hour < today[0]:
        state = f"Склад сегодня работает, но пока закрыт — откроется в {today[0]}:00."
    elif now.hour >= today[1]:
        state = f"Склад сегодня уже закрылся — работал до {today[1]}:00."
    else:
        state = f"Склад СЕЙЧАС ОТКРЫТ, работает до {today[1]}:00."
    nxt = ""
    for i in range(1, 8):
        d = (now.weekday() + i) % 7
        if _WORK_HOURS.get(d):
            nxt = (" Ближайший рабочий день — завтра."
                   if i == 1 else f" Ближайший рабочий день — {_WEEKDAYS_RU[d]}.")
            break
    return (f"СЕГОДНЯ: {date_s}. {state}{nxt} "
            "На вопрос «работаете ли сегодня / сейчас открыто» отвечай по этой строке, "
            "а не по общему графику, и никогда не угадывай день недели сама.")


def _asks_operator(text: str) -> bool:
    return bool(_OPERATOR_RE.search(text or ""))


# Адресат перевода словами клиента: «соедините с Ириной», «переведите на бухгалтерию».
# Берём вместе с предлогом — тогда ответ строится без склонений: «передам, что вы
# просили связаться с Ириной» (повторяем ровно то, что человек сказал).
_TRANSFER_RE = re.compile(
    r"(?:соедин\w*|переключ\w*|перевед\w*|позов\w*|свяж\w*|дайте|нужен|нужна|хочу)"
    r"(?:\s+(?:меня|мне|нас))?\s+(с|со|на|к)\s+"
    r"([а-яёa-z][а-яёa-z]+(?:\s+(?:отдел\w*|кадров|продаж|службой|частью))?"
    r"(?:\s+[а-яёa-z]+)?)", re.IGNORECASE)
# Отделы, которым пиломатериалы не нужны: после такой просьбы спрашивать «что нужно
# по материалу» бессмысленно (звонок 02.12.2026, 15:22 — водитель погрузчика про работу).
_NONSALES_RE = re.compile(r"кадр|трудоустр|ваканс|бухгалт|юрист|директор|руководител",
                          re.IGNORECASE)
# Слова-пустышки: «соедините с кем-нибудь», «с человеком» — это не адресат.
_TRANSFER_JUNK_RE = re.compile(
    r"^(кем|кем-то|кем-нибудь|человек\w*|людьми|люд\w*|сотрудник\w*|кто|кого|вами|тобой|"
    r"менеджер\w*|оператор\w*|специалист\w*)$", re.IGNORECASE)


def _transfer_target(text: str) -> str:
    """Кого просил клиент, вместе с предлогом: «с Ириной», «на бухгалтерию». «» — не понял."""
    m = _TRANSFER_RE.search(text or "")
    if not m:
        return ""
    prep, who = m.group(1).lower(), re.sub(r"\s{2,}", " ", m.group(2)).strip(" .,!?")
    if not who or _TRANSFER_JUNK_RE.match(who):
        return ""        # «менеджер»/«человек» — обычная просьба, адресата нет
    return f"{prep} {who}"


def _operator_reply(sid: str, has_items: bool, target: str = "") -> str:
    """Ответ на просьбу соединить. Первый раз — объясняем и возвращаем к заявке,
    второй — больше не уговариваем, закрываем заявку тем, что уже есть.

    target — адресат словами клиента («с Ириной», «на бухгалтерию»): его повторяем
    вслух и кладём в заявку, чтобы перезвонил тот, кого звали.
    """
    OPERATOR_ASKED[sid] += 1
    OPERATOR_ACKED.add(sid)
    promise = _callback_promise()
    if target:
        TRANSFER_TARGET[sid] = target
    target = TRANSFER_TARGET.get(sid, "")
    if OPERATOR_ASKED[sid] == 1:
        if target:
            # Адресата назвали — повторяем его вслух. И если это не продажи, не
            # возвращаем человека к разговору о материале: ему нужен другой отдел.
            # Обещание тоже обезличиваем: человек просил Ирину, а не менеджера.
            neutral = promise.replace("менеджер перезвонит", "перезвонят")
            lead = (f"Напрямую соединить не могу, но передам, что вы просили связаться "
                    f"{target} — {neutral}.")
            if _NONSALES_RE.search(target):
                return f"{lead} Если нужно что-то передать для них — скажите, добавлю к сообщению."
            tail = ("Давайте я допишу заявку — что ещё уточнить по материалу?"
                    if has_items else "А пока расскажите, что нужно, — запишу и передам.")
            return f"{lead} {tail}"
        tail = ("Давайте я допишу заявку — что ещё уточнить по материалу?"
                if has_items else "Расскажите, что нужно, — запишу и передам.")
        return f"Хорошо, оставлю сотрудникам напоминание — {promise}. {tail}"
    if has_items:
        return (f"Понимаю. Напрямую соединить не могу, но заявку я уже записала и "
                f"передаю в сметный отдел — {promise}, ваш номер у меня есть. "
                f"Хорошего дня! {END_TAG}")
    return (f"Понимаю. Напрямую соединить не могу, но ваш номер у меня есть — передам "
            f"в сметный отдел, {promise}. Скажите в двух словах, по какому материалу "
            f"вопрос, чтобы менеджер перезвонил готовым.")


def _asks_callback(text: str) -> bool:
    """Клиент просит, чтобы ему перезвонили, — прямая просьба, её надо подтвердить вслух.

    Звонок 10.10.2026, 08:27: клиент дважды сказал «пусть мне перезвонит кто-нибудь» и
    «пусть мне кто-нибудь наберет». Обе реплики ушли в детерминированный ход (_present),
    который про просьбу ничего не знает, — Вера молча пошла дальше по сценарию. Правила в
    промпте тут недостаточно: на этих репликах нейросеть вообще не вызывается.
    """
    t = text.lower()
    return bool(_CALLBACK_RE.search(t) and _CALLBACK_ASKER_RE.search(t))


def _len_phrase(length_mm: float | None) -> str:
    if not length_mm:
        return ""
    m = length_mm / 1000
    if m == int(m):
        mi = int(m)
        unit = _plural(mi, "метр", "метра", "метров")
        return f"{_LEN_WORD.get(mi, mi)} {unit}"
    return f"{m:g} м"


def _type_word(p: dict[str, Any]) -> str:
    return (p.get("name") or "").split()[0] if p.get("name") else "позиция"


def _fmt_dim(x: Any) -> str:
    """Размер словами для озвучки: целое → «20», дробное → «12,5» (не теряем половинку)."""
    f = float(x)
    return str(int(f)) if f.is_integer() else f"{f:g}".replace(".", ",")


# Порог тот же, что в catalog._cm_dims: ниже него число — это сантиметры.
_CM_MAX_MM = 300.0


def _normalize_cm_item(it: dict[str, Any]) -> None:
    """Размеры окон, рам, стёкол и декоративных заборов привести к мм ОДИН раз, до поиска.

    Клиент называет их в сантиметрах или метрах («рама метр двадцать на метр пятьдесят»,
    «окно сто двадцать на сто двадцать»), а extract_query кладёт числа в поля *_mm как
    услышал. Поиск свою поправку делает сам (catalog._cm_dims), но сверки «нашли ли мы
    размер клиента» и запись в заявку смотрят в позицию — и сравнивали 120 с 1200.
    Звонок 02.12.2026, 14:00: рама 1,2×1,5 м была в наличии, Вера ушла в сметный отдел.
    """
    if not catalog.is_cm_family(f"{it.get('text') or ''} {it.get('raw') or ''}"):
        return
    for key in ("thickness_mm", "width_mm", "length_mm"):
        v = catalog._to_num(it.get(key))
        if v is not None and 0 < v <= _CM_MAX_MM:
            it[key] = v * 10


def _dim_pair(p: dict[str, Any], th: Any, w: Any) -> str:
    """«20 на 95» для пиломатериала, «120 на 150 сантиметров» — для окон, рам и стёкол.

    В мм эти товары не называет никто: «окно 1200 на 1200» на слух абсурд, человек
    говорит «сто двадцать на сто двадцать». В базе и в сверках размер остаётся в мм.
    """
    if catalog.is_cm_family(p.get("name") or ""):
        return f"{_fmt_dim(float(th) / 10)} на {_fmt_dim(float(w) / 10)} сантиметров"
    return f"{_fmt_dim(th)} на {_fmt_dim(w)}"


def _spoken_ref(p: dict[str, Any]) -> str:
    """Короткая разговорная ссылка на товар: «рейка 20 на 95, три метра»."""
    th, w, d, l = p.get("thickness_mm"), p.get("width_mm"), p.get("diameter_mm"), p.get("length_mm")
    parts = [_type_word(p).lower()]
    if d:
        parts.append(f"диаметр {_fmt_dim(d)}")
    elif th and w:
        parts.append(_dim_pair(p, th, w))
    lp = _len_phrase(l)
    ref = " ".join(parts)
    return f"{ref}, {lp}" if lp else ref


_PAREN_DIGIT_RE = re.compile(r"\([^)]*\d[^)]*\)")  # «(до 25 см)» — убрать целиком
# Числовой сорт («3-4 сорт», «сорт 1») — убираем вместе со словом «сорт» (буквенный «сорт АВ» оставляем).
_SORT_NUM_RE = re.compile(r"\b\d[\d\-–]*\s*сорт[а-яё]*|\bсорт[а-яё]*\s*\d[\d\-–]*", re.IGNORECASE)
# Метки размеров/единиц в названии — не часть исполнения, в озвучку не идут.
# «ширина»/«высота» — тоже метки, а не исполнение: склад пишет «Деревянное окно ширина
# 100х120 высота», и на слух выходило «деревянное окно ширина высота, 100 на 120».
_DIM_LABELS = {"д", "l", "d", "л", "мм", "м", "=", "мм.", "м.", "д.", "х", "см", "см.",
               "ширина", "высота"}


def _name_desc(p: dict[str, Any]) -> str:
    """Описательная часть наименования БЕЗ размерного кода: «Палубная доска сухая завальцованная».

    Нужно, чтобы клиент слышал ПОЛНОЕ наименование с исполнением (сухая строганная/завальцованная,
    антисептированная, профилированная), а не только тип. Выкидываем токены с цифрами (размер,
    D=…/L=…, «мм») и метки длины/диаметра (Д/L/=) — их озвучим отдельно словами. Породу/сорт/
    обработку оставляем. Скобки с цифрами («(до 25 см)») режем целиком, без цифр («(хвоя)») — оставляем.
    """
    name = (p.get("name") or "").replace("×", "х")
    name = _PAREN_DIGIT_RE.sub(" ", name)
    name = _SORT_NUM_RE.sub(" ", name)
    name = name.replace("(", " ").replace(")", " ")
    words = []
    for w in name.split():
        if any(ch.isdigit() for ch in w):
            continue  # размерный код (28х145х6000, D=100мм, L=3м)
        cw = w.strip(".,").lower()
        if not cw or cw in _DIM_LABELS:
            continue
        words.append(w.strip(".,"))
    return " ".join(words)


def _full_ref(p: dict[str, Any]) -> str:
    """Полное разговорное наименование: исполнение + размеры словами.

    «Палубная доска сухая завальцованная, 28 на 145, шесть метров». По просьбе Артёма
    (2026-06-01): когда Вера находит позицию — называет ПОЛНОЕ наименование, чтобы клиент
    точно понимал, что заказывает (сухой строганный / сухой завальцованный / антисептированный)."""
    th, w, d, l = p.get("thickness_mm"), p.get("width_mm"), p.get("diameter_mm"), p.get("length_mm")
    dims = []
    if d:
        dims.append(f"диаметр {_fmt_dim(d)}")
    elif th and w:
        dims.append(_dim_pair(p, th, w))
    lp = _len_phrase(l)
    if lp:
        dims.append(lp)
    base = _name_desc(p) or _type_word(p)
    return f"{base}, {', '.join(dims)}" if dims else base


_SQM_RE = re.compile(r"(\d+)\s*(?:м2|м²|м\.кв\.?|кв\.?\s*м\.?)", re.IGNORECASE)


def _accessory_ref(p: dict[str, Any]) -> str:
    """Наименование аксессуара (мембрана, плёнка, крепёж) для озвучки.

    _full_ref тут не годится: _name_desc выкидывает ВСЕ токены с цифрами, а у аксессуара
    цифра — это модель. «Ондутис PRO AM 150» превращалось в «Ондутис PRO AM», хотя AM 150
    и AM 130 — разные товары с разной ценой, и клиент называет именно модель.
    Имя берём как есть, чистим только под речь: скобки убираем, «75м2» → «75 квадратных метров».
    """
    name = (p.get("name") or "").replace("(", " ").replace(")", " ")
    name = _SQM_RE.sub(r"\1 квадратных метров", name)
    return re.sub(r"\s{2,}", " ", name).strip(" .,")


_GRADE_TOKENS = {"А", "Б", "АБ", "АВ", "АВС", "В", "ВС", "С", "Б/Ц", "БС", "БСК", "Э"}
_NAME_GRADE_RE = re.compile(r"СОРТ\s+([А-Я/]+)")


# Сорта пиломатериала — латинские AB / BC / ABC, но в каталоге они записаны кириллическими
# двойниками: «АВ», «ВС», «АВС». Клиент произносит их по-русски — «а-бэ», «бэ-цэ», — и
# распознавание честно пишет «АБ», «БЦ», «БС». Сравнение шло посимвольно, поэтому услышанное
# «АБ» никогда не совпадало с каталожным «АВ», и Вера выдавала абсурд: «сорта АВ нет, есть
# в наличии АВ и ВС» (слева — услышанный токен, справа — каталожный, вслух звучат одинаково).
# Баг Артёма 21.11.2026: 28х145х3000 сорт АВ и 20х95х3000 сорт ВС — оба в наличии, оба
# «отсутствовали». Приводим обе стороны сравнения к каталожному виду.
_GRADE_HOMOGLYPHS = str.maketrans({"A": "А", "B": "В", "C": "С", "E": "Е", "K": "К",
                                   "M": "М", "H": "Н", "O": "О", "P": "Р", "T": "Т", "X": "Х"})
# Только многобуквенные сочетания: одиночные «А», «Б», «В», «С», «Э» — самостоятельные сорта
# каталога (вагонка сорт Б), трогать их нельзя.
# Одиночная «Ц» — исключение из правила выше: такого сорта в каталоге НЕТ (сорта там
# Э, А, Б, В, С, АВ, ВС, АВС), а «цэ» — это как по-русски читают латинскую C. Пара
# «бэ-цэ» уже сводилась к ВС, одиночную забыли. Звонок 02.12.2026, 12:54: клиент просил
# вагонку «сорт цэ», Вера искала несуществующий сорт и ответила «нет, есть А и ШТИЛЬ» —
# при 53 упаковках «Евровагонка сорт С» на складе. Дайджест в тот день предложил ровно
# обратное — считать «Ц» отдельным сортом; это закрепило бы отказ навсегда.
_GRADE_SPOKEN = {"АБ": "АВ", "БЦ": "ВС", "БС": "ВС", "АБЦ": "АВС", "АБС": "АВС",
                 "Ц": "С", "ЦЭ": "С", "ЦЕ": "С"}


def _canon_grade(s: str) -> str:
    """Каталожный вид сорта: убрать разделители, латиницу-двойники и произносимые формы."""
    g = re.sub(r"[\s./\-]+", "", (s or "")).upper().translate(_GRADE_HOMOGLYPHS)
    return _GRADE_SPOKEN.get(g, g)


# Настоящие сорта каталога. Поле `sort` импорт заполняет всем, что стоит в кавычках
# (SORT_RE в data_loader), поэтому там рядом с сортами лежат ПРОФИЛИ и серии: «Штиль»,
# «Ратибор», «Викинг», «Массив», «шип-паз», «Частокол». Вера зачитывала их как сорта —
# звонок 02.12.2026, 12:54: «есть сорт А, сорт ШТИЛЬ». Штиль — профиль вагонки, сорт у
# него АВ или ВС и написан в НАЗВАНИИ. Поэтому: из поля sort берём только настоящие
# сорта, иначе идём искать сорт в названии.
_REAL_GRADES = {"А", "Б", "В", "С", "Э", "АВ", "ВС", "АВС"}
# Сорт в названии без слова «сорт»: «Вагонка "Штиль" АВ 13х126мм», «Евровагонка А 12.5х96».
# Только заглавные и только отдельным токеном — иначе цепляет буквы внутри слов.
_NAME_GRADE_TOKEN_RE = re.compile(r"(?<![А-ЯЁA-Z0-9])(АВС|АВ|ВС|[АБВСЭ])(?![А-ЯЁA-Zа-яёa-z0-9])")


def _product_grade(p: dict[str, Any]) -> str:
    """Сорт товара: поле `sort` (если там правда сорт, а не профиль), иначе — из названия.

    Названием закрыты два случая: «сорт X» словом (рейка/доска — поле sort у них NULL,
    баг Артёма 23.09: Вера считала, что сорта нет, и игнорировала названный клиентом) и
    буквы отдельным токеном у вагонки «Штиль», где поле sort занято профилем.
    """
    s = (p.get("sort") or "").strip().upper()
    if s:
        g = _canon_grade(s)
        if g in _REAL_GRADES:
            return g
        # В поле sort профиль/серия, а не сорт — сорт ищем в названии (ниже).
    name = (p.get("name") or "")
    m = _NAME_GRADE_RE.search(name.upper())
    if m and m.group(1) in _GRADE_TOKENS:
        return _canon_grade(m.group(1))
    m = _NAME_GRADE_TOKEN_RE.search(name)
    if m:
        return _canon_grade(m.group(1))
    return ""


def _grade_filter(it: dict[str, Any], products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Если клиент назвал сорт — оставляем товары с этим сортом (поле sort ИЛИ вшитый в
    название). Если таких нет — не блокируем продажу, возвращаем исходный список.

    Сам факт несовпадения при этом НЕ теряется: его отмечает _mark_grade_mismatch, и
    Вера обязана проговорить альтернативу вслух (см. ниже).
    """
    g = _canon_grade(it.get("grade") or "")
    if not g:
        return products
    matched = [p for p in products if _product_grade(p) == g]
    return matched or products


def _mark_grade_mismatch(it: dict[str, Any], products: list[dict[str, Any]]) -> None:
    """Клиент назвал сорт, которого у найденных позиций нет — пометить это на позиции.

    Звонок 10.10.2026, 08:27: клиент просил «20 на 95 трёхметровая сорт БЦ». Распознано
    всё верно, включая сорт. Но сорта БЦ в каталоге нет — есть АВ и ВС, и _grade_filter
    по своему правилу «не блокируем продажу» вернул весь список, а выбор взял первый
    вариант. В заявку молча ушёл сорт ВС, которого клиент не просил, и наверх не ушло
    НИКАКОГО сигнала о нестыковке: ни в контекст нейросети, ни в журнал поиска.

    Молчаливая подстановка опаснее отказа: клиент уверен, что заказал БЦ, а приедет ВС.
    Поэтому метка идёт и в промпт (Вера проговаривает альтернативу и спрашивает
    подтверждение), и в журнал (дайджест видит это как промах, а не как чистый звонок).
    """
    it.pop("grade_missing", None)
    it.pop("grades_available", None)
    # Сравниваем в каталожном виде (см. _canon_grade): услышанное «АБ» — это каталожное «АВ»,
    # и объявлять его отсутствующим, перечисляя рядом то же самое, нельзя.
    g = _canon_grade(it.get("grade") or "")
    if not (g and products):
        return
    found = {_product_grade(p) for p in products}
    found.discard("")
    if not found or g in found:
        return
    it["grade_missing"] = g
    it["grades_available"] = sorted(found)


# Длина товара лежит в разных колонках: «Уголок деревянный 60х60х3000 мм» разбирается
# как толщина/ширина/длина, а «Наличник 120х2200» — это два числа, и 2200 импорт кладёт
# в width_mm (Ш×В на слух, см. комментарий в catalog.search). Поэтому длину ищем в обеих.
_MAX_LEN_MM = 12000   # длиннее пиломатериала у склада не бывает; выше — мусор импорта


def _product_length_mm(p: dict[str, Any]) -> float | None:
    """Длина позиции в мм, с какой бы колонки она ни пришла. None — длины у товара нет."""
    for key in ("length_mm", "width_mm"):
        v = p.get(key)
        if v and 1000 <= float(v) <= _MAX_LEN_MM:
            return float(v)
    return None


_LEN_NUM_RE = re.compile(r"\d+(?:[.,]\d+)?")
_LEN_AGREE_RE = re.compile(r"(да|давай|ладно|хорошо|согласен|согласна|пойдёт|подойдёт|годится|беру)",
                           re.IGNORECASE)


def _strip_length(text: str, length_mm: float) -> str:
    """Убрать из строки упоминание конкретной длины — и в метрах, и в миллиметрах."""
    m = length_mm / 1000
    forms = {f"{m:g}", f"{m:g}".replace(".", ","), f"{length_mm:g}"}
    if m == int(m):
        forms |= {f"{int(m)},0", f"{int(m)}.0"}
    else:  # «2,7» в речи звучит и как «2,70»
        forms |= {f"{m:.2f}", f"{m:.2f}".replace(".", ",")}
    out = text
    for f in sorted(forms, key=len, reverse=True):
        out = re.sub(rf"(?<!\d){re.escape(f)}(?!\d)\s*(мм|м(?:етр\w*)?)?", " ", out)
    out = re.sub(r"\s*(на|по)\s*(?=[,.]|$)", " ", out)
    out = re.sub(r"\s+([,.;])", r"\1", out)          # «наличник , давайте» → «наличник, давайте»
    out = re.sub(r"([,;])\s*(?=[,;])", "", out)
    return re.sub(r"\s{2,}", " ", out).strip(" ,.;-") or text


def _chosen_length(transcript: str, have: list[float]) -> float | None:
    """Клиент ответил на наш вопрос «какую длину записать» — какую именно он выбрал.

    Нужна, потому что ответ приходит отдельной короткой репликой («давайте 2,20»), а
    extract_query разбирает её вместе с историей и склеивает обе длины в одну строку —
    Вера проговаривала «записала наличник на 2,70, давайте 2,20». None — выбора не видно
    (клиент оставил свою длину, переспросил или заговорил о другом).
    """
    for raw in _LEN_NUM_RE.findall(transcript):
        v = float(raw.replace(",", "."))
        mm = v * 1000 if v < 20 else v        # «2,2» — метры, «2200» — миллиметры
        for h in have:
            if abs(h - mm) <= max(10.0, h * 0.01):
                return h
    # Вариант один и клиент просто согласился — выбирать не из чего.
    if len(have) == 1 and _LEN_AGREE_RE.search(transcript):
        return have[0]
    return None


def _mark_length_mismatch(it: dict[str, Any], products: list[dict[str, Any]]) -> None:
    """Клиент назвал длину, которой нет ни у одной найденной позиции — пометить это.

    Звонок 14.10.2026, 14:41: просили «наличник на 2,70». Наличники у склада только
    2200 мм, и поиск честно вернул их (длину он ослабляет сам, когда точной нет). Но
    наверх не ушло никакого сигнала, что длина другая, — Вера сказала «записала, наличник
    на 2,70» и передала заявку менеджеру. Клиентка положила трубку в уверенности, что
    товар такой длины есть.

    Это та же молчаливая подстановка, что и с сортом (_mark_grade_mismatch), только по
    длине: отказ честнее, чем согласие с несуществующим размером. Метка идёт в промпт,
    в детерминированную реплику и в журнал — чтобы дайджест видел это как промах.
    """
    it.pop("length_missing", None)
    it.pop("lengths_available", None)
    want = catalog._to_num(it.get("length_mm"))
    if not (want and products):
        return
    found = {_product_length_mm(p) for p in products}
    found.discard(None)
    if not found:
        return  # длины у этих товаров вообще нет — сравнивать не с чем
    # Допуск 1%: 2.5 м и 2500 мм должны совпасть несмотря на округления разбора.
    if any(abs(f - want) <= max(10.0, want * 0.01) for f in found):
        return
    it["length_missing"] = want
    it["lengths_available"] = sorted(found)


def _price_phrase(p: dict[str, Any]) -> str:
    """«… за упаковку» для пакованных товаров (евровагонка ×10), иначе «… за штуку»."""
    unit = "упаковку" if p.get("pack_count") else "штуку"
    return f"{_rubles(int(p['price']))} за {unit}"


def _per_unit_tail(n: Any, unit: Any, price: Any) -> str:
    """Хвост «— по 882 рубля за штуку» к итоговой сумме по позиции.

    Звонки 25.11 и 27.11.2026: на «Цена» Вера называла ТОЛЬКО итог — «6 174 рубля» за
    7 листов ОСБ, «5 160 рублей» за 60 реек. На слух это читается как цена за штуку, и
    клиент приезжает с другим ожиданием. Называем обе цифры: итог и цену за единицу.
    Для одной штуки хвост не нужен — там итог и есть цена за штуку.
    """
    n = catalog._to_num(n) or 0
    price = catalog._to_num(price) or 0
    if n < 2 or not price:
        return ""
    word = "упаковку" if unit == "уп" else "штуку"
    return f" — по {_rubles(int(price))} за {word}"


def _distinct_types(products: list[dict[str, Any]]) -> set[str]:
    return {_type_word(p).lower() for p in products}


def _confident_pick(it: dict[str, Any], products: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Выбрать один вариант с учётом описательных слов запроса и интонации «дешевле»."""
    if not products:
        return None
    raw = (it.get("raw") or "").lower()
    cand = products
    if _wants_natural_moisture(raw):
        natural = [p for p in cand if "сух" not in (p.get("name") or "").lower()]
        if natural:
            cand = natural
    for w in _desc_words_in(raw):
        f = [p for p in cand if w[:7] in (p.get("name") or "").lower()]
        if f:
            cand = f
    cand = _grade_filter(it, cand)  # уважать названный сорт (А/В/АВ), зашитый в название
    qty = catalog._to_num(it.get("quantity_pieces"))
    if qty:
        enough = [p for p in cand if not p.get("pack_count") and (p.get("count") or 0) >= qty]
        if enough:
            return min(enough, key=lambda p: p.get("price") or 0)
    if any(w in raw for w in _CHEAP_WORDS):
        return min(cand, key=lambda p: p.get("price") or 0)
    return cand[0]  # порядок поиска = по убыванию остатка (самый ходовой)


def _has_disambig(it: dict[str, Any]) -> bool:
    """Есть ли в запросе сигнал, позволяющий уверенно выбрать вариант среди разных типов."""
    raw = (it.get("raw") or "").lower()
    return (bool(_desc_words_in(raw)) or _wants_natural_moisture(raw) or any(w in raw for w in _CHEAP_WORDS)
            or bool(catalog._to_num(it.get("quantity_pieces"))) or bool(catalog._to_num(it.get("packs"))))


def _amt_word(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def _plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    d, u = n % 100, n % 10
    if 11 <= d <= 14:
        return many
    if u == 1:
        return one
    if 2 <= u <= 4:
        return few
    return many


def _rubles(n: int) -> str:
    return f"{_amt_word(int(n))} {_plural(n, 'рубль', 'рубля', 'рублей')}"


def _shtuk(n: int) -> str:
    return f"{int(n)} {_plural(n, 'штука', 'штуки', 'штук')}"


def _req_dims(it: dict[str, Any]) -> tuple[float | None, float | None, float | None, float | None]:
    """Запрошенные размеры (мм) с поправкой на круглые товары («столб 100» → диаметр)."""
    th = catalog._to_num(it.get("thickness_mm"))
    w = catalog._to_num(it.get("width_mm"))
    l = catalog._to_num(it.get("length_mm"))
    d = catalog._to_num(it.get("diameter_mm"))
    text = (it.get("text") or "").lower()
    if any(x in text for x in _CYL_WORDS) and not d and th and not w:
        d, th = th, None
    return th, w, l, d


def _pair_close(pt: Any, pw: Any, th: float, w: float, tol: float) -> bool:
    """Сравнить пару (толщина, ширина) ПОРЯДОК-НЕЗАВИСИМО: клиент мог сказать «12 на 45»
    вместо «45 на 12». Безопасно для погонажа (плинтус/галтель), где первое число > второго."""
    if pt is None or pw is None:
        return False
    pt, pw = float(pt), float(pw)
    same = abs(pt - th) <= tol and abs(pw - w) <= tol
    swap = abs(pt - w) <= tol and abs(pw - th) <= tol
    return same or swap


def _exact_match(p: dict[str, Any], it: dict[str, Any]) -> bool:
    """Товар ТОЧНО соответствует названным размерам (по тем, что клиент указал).

    Толщина/ширина сравниваются порядок-независимо (см. _pair_close); длина и диаметр —
    строго. Защита от тихой подмены: фиксируем заказ ТОЛЬКО при точном совпадении.
    """
    th, w, l, d = _req_dims(it)
    for val, col in ((l, "length_mm"), (d, "diameter_mm")):
        if val is not None:
            pv = p.get(col)
            if pv is None or abs(float(pv) - val) > 0.5:
                return False
    if th is not None and w is not None:
        return _pair_close(p.get("thickness_mm"), p.get("width_mm"), th, w, 0.5)
    for val, col in ((th, "thickness_mm"), (w, "width_mm")):
        if val is not None:
            pv = p.get(col)
            if pv is None or abs(float(pv) - val) > 0.5:
                return False
    return True


def _dim_distance(it: dict[str, Any], p: dict[str, Any]) -> float:
    """Дистанция размеров запроса до товара (мм). Толщина/ширина — порядок-независимо,
    длину учитываем мягче. Для ранжирования «ближайшего» варианта."""
    th, w, l, d = _req_dims(it)
    s = 0.0
    pt, pw = p.get("thickness_mm"), p.get("width_mm")
    if th is not None and w is not None and pt is not None and pw is not None:
        same = abs(float(pt) - th) + abs(float(pw) - w)
        swap = abs(float(pt) - w) + abs(float(pw) - th)
        s += min(same, swap)
    else:
        for val, col in ((th, "thickness_mm"), (w, "width_mm")):
            if val is not None and p.get(col) is not None:
                s += abs(float(p[col]) - val)
    if d is not None and p.get("diameter_mm") is not None:
        s += abs(float(p["diameter_mm"]) - d)
    if l is not None and p.get("length_mm") is not None:
        s += abs(float(p["length_mm"]) - l) / 100.0
    return s


def _dim_distance_core(it: dict[str, Any], p: dict[str, Any]) -> float:
    """Дистанция только по сечению (толщина/ширина/диаметр), БЕЗ длины. Для определения
    «тот же товар, что обсуждаем» — клиент мог принять близкую по сечению позицию другой длины."""
    th, w, _l, d = _req_dims(it)
    s = 0.0
    pt, pw = p.get("thickness_mm"), p.get("width_mm")
    if th is not None and w is not None and pt is not None and pw is not None:
        s += min(abs(float(pt) - th) + abs(float(pw) - w), abs(float(pt) - w) + abs(float(pw) - th))
    else:
        for val, col in ((th, "thickness_mm"), (w, "width_mm")):
            if val is not None and p.get(col) is not None:
                s += abs(float(p[col]) - val)
    if d is not None and p.get("diameter_mm") is not None:
        s += abs(float(p["diameter_mm"]) - d)
    return s


# Типовые слова (не «исполнение», а вид товара) — для приоритета при выборе ближайшего.
_TYPE_HINTS = ("каркасн", "строган", "палубн", "террас", "полов", "шпунт", "обрезн")


def _nearest_alt(it: dict[str, Any], pool: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Из пула выбрать товар, БЛИЖАЙШИЙ по размеру к запросу. При равной дистанции —
    приоритет тем, чьё название совпадает со словами клиента (сухая/каркасная/…), потом по остатку."""
    if not pool:
        return None
    raw = (it.get("raw") or it.get("text") or "").lower()

    def key(p: dict[str, Any]) -> tuple[float, int, int]:
        name = (p.get("name") or "").lower()
        bonus = 0
        for wrd in (*_DESC_WORDS, *_TYPE_HINTS):
            ws = wrd[:5]
            if ws in raw and ws in name:
                bonus -= 1  # меньше = выше приоритет
        return (round(_dim_distance(it, p), 2), bonus, -(p.get("count") or 0))

    return sorted(pool, key=key)[0]


def _nearest_in_catalog(it: dict[str, Any], products: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Ближайший по размеру товар ТОГО ЖЕ типа во всём каталоге, а не только в выборке поиска.

    Пул берём широкий (search_loose, limit=80), чтобы РАНЖИРОВАТЬ по близости размера, а не
    по остатку: с маленьким limit ближайший размер мог не попасть в выборку и Вера уводила
    клиента на дальний (45×145 → 50×150).
    """
    text = (it.get("text") or "").lower()
    type_tok = text.split()[0] if text else ""
    pool = list(products)
    pool += catalog.search_loose(it.get("text") or "", limit=80)
    seen: set = set()
    pool = [p for p in pool if not (p.get("id") in seen or seen.add(p.get("id")))]
    if type_tok:
        same_type = [p for p in pool if type_tok[:4] in (p.get("name") or "").lower()]
        pool = same_type or pool
    pool = _grade_filter(it, pool)  # уважать названный сорт (А/В) в подборе замены
    return _nearest_alt(it, pool)


def _near_size_note(sid: str, it: dict[str, Any]) -> str:
    """Оговорка «точного такого размера в каталоге нет» к записи позиции со слов клиента.

    Звонок 28.11.2026 (брус клееный 140 на 146): такого размера нет — есть 140×140, — но
    Вера трижды подтвердила «Записала — 140 на 146», и клиент ушёл уверенный, что заказал
    свой размер. Заявку по-прежнему пишем ЕГО словами (размер клиента не подменяется
    каталожным, правка 10.11.2026), но вслух больше не делаем вид, что размер наш.

    КАТАЛОЖНУЮ ЗАМЕНУ здесь НЕ называем и наличие не сверяем: по умолчанию Вера принимает
    заявку, а не отказывает по наличию (разворот Артёма 22.09.2026). Ближайший размер она
    предлагает только когда клиент САМ спросил про наличие или цену — ветка ниже.
    Оговорка звучит один раз на позицию, иначе повторяется в каждой реплике.
    """
    if not (it.get("thickness_mm") or it.get("width_mm") or it.get("diameter_mm")):
        return ""   # размер клиент не называл — нечего и оговаривать
    key = _request_key(it)
    if key in NEAR_SIZE_SAID[sid]:
        return ""
    NEAR_SIZE_SAID[sid].add(key)
    return " Точно такого размера у меня в каталоге нет — менеджер подберёт и подтвердит."


# Взаимоисключающие профили одного товара: назвал один — товар с другим НЕ подходит.
# Звонок Артёма 09.10.2026: клиент трижды сказал «планкен скошенный», но «скошен»/«прям»
# не были исполнениями из _DESC_WORDS, конфликта не возникало — и _continues_locked
# держался уже зафиксированного «Планкен прямой», повторяя «Записала: прямой» на каждую
# поправку. Для raw держим точные формы («прямо сейчас» ≠ «прямой планкен»).
_PROFILE_GROUPS = (
    (("скошен", r"скошен"),
     ("прям",   r"прям(?:ой|ого|ом|ым|ая|ую|ое|ые|ых)")),
)


def _profile_conflict(raw: str, name: str) -> bool:
    """Клиент назвал профиль из группы, а у товара профиль ДРУГОЙ из той же группы."""
    for group in _PROFILE_GROUPS:
        asked = [sub for sub, pat in group if re.search(pat, raw)]
        if not asked:
            continue
        others = [sub for sub, _ in group if sub not in asked]
        if any(o in name for o in others) and not any(a in name for a in asked):
            return True
    return False


def _desc_conflict(it: dict[str, Any], p: dict[str, Any]) -> bool:
    """Клиент назвал исполнение (сухая/антисептир…), которого у товара p НЕТ — нельзя его подсовывать."""
    raw = (it.get("raw") or "").lower()
    name = (p.get("name") or "").lower()
    if _wants_natural_moisture(raw) and "сух" in name:
        return True  # просил не сухую/естественной влажности — сухая p не подходит
    if _profile_conflict(raw, name):
        return True
    return any(w[:5] not in name for w in _desc_words_in(raw))


def _continues_locked(it: dict[str, Any], locked: dict[str, Any]) -> bool:
    """Клиент уточняет количество/подтверждает по товару, который мы УЖЕ обсуждаем
    (предложили/назвали). Тогда расчёт идёт по той же позиции — оффер и итог не разъезжаются."""
    it_type = (it.get("text") or "").split()
    lp_type = _type_word(locked).lower()
    if it_type and it_type[0][:4] != lp_type[:4]:
        return False  # перешёл к другому типу товара
    th, w, l, d = _req_dims(it)
    if th is None and w is None and d is None:
        # размеры не названы — чистое уточнение количества; но иная длина = другой товар
        if l is not None and locked.get("length_mm") and abs(float(locked["length_mm"]) - l) > 100:
            return False
        return True
    # размеры названы — должны точно совпасть с обсуждаемым товаром (порядок-независимо)
    if th is not None and w is not None and not _pair_close(locked.get("thickness_mm"), locked.get("width_mm"), th, w, 1.0):
        return False
    if d is not None and (locked.get("diameter_mm") is None or abs(float(locked["diameter_mm"]) - d) > 1.0):
        return False
    if l is not None and locked.get("length_mm") and abs(float(locked["length_mm"]) - l) > 100:
        return False
    return True


def _locked_or_pick(sid: str, it: dict[str, Any], exact: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Если среди точных совпадений есть товар, который мы уже обсуждали (locked) — берём ЕГО
    (чтобы цена в итоге = цене из предложения). Иначе выбираем обычным образом."""
    lp = LOCKED.get(sid)
    if lp:
        match = next((p for p in exact if p.get("id") == lp.get("id")), None)
        if match and not _desc_conflict(it, match):
            return match
    return _confident_pick(it, exact)


def _present(sid: str, it: dict[str, Any], p: dict[str, Any],
             asked_avail: bool = False, asked_price: bool = False) -> str:
    """Озвучить выбранный товар p: либо итог по количеству, либо цену + вопрос «сколько?».
    Запоминает p как обсуждаемый (LOCKED), чтобы следующая реплика считалась по нему же.

    Разворот Артёма 22.09.2026: наличие/остатки и цену Вера озвучивает ТОЛЬКО если клиент
    спросил про них прямо (asked_avail/asked_price). По умолчанию — просто фиксирует заявку,
    остаток/цену не называет; цену всего заказа клиент услышит в конце (см. _order_summary)."""
    LOCKED[sid] = p
    PENDING.pop(sid, None)  # количество подтверждено/озвучено — ожидание снято
    tot = catalog.compute_total(p, it)
    ref = _full_ref(p)   # полное наименование (с исполнением), просьба Артёма 2026-06-01
    cnt = p.get("count") or 0
    qn = catalog._to_num(it.get("quantity_pieces"))
    short = bool(qn) and not p.get("pack_count") and qn > cnt
    if short and asked_avail:
        return (f"{ref.capitalize()} — в наличии только {_shtuk(cnt)}. Оформить {cnt} сейчас, "
                f"а остальное передать в сметный отдел под заказ?")
    if tot and not short:
        _record_order_item(sid, it, [p])  # в заказ для доставки/сводки
        if tot["unit"] == "уп":
            packs_w = _plural(tot["n"], "упаковка", "упаковки", "упаковок")
            qty_phrase = f"{tot['n']} {packs_w} ({_shtuk(tot['pieces'])})"
        else:
            qty_phrase = _shtuk(tot["n"])
        price_part = ""
        if asked_price:
            price_part = (f", {_rubles(tot['total'])}"
                          f"{_per_unit_tail(tot['n'], tot['unit'], tot.get('price'))}")
        return f"Записала: {ref} — {qty_phrase}{price_part}.{_intro_once(sid)} Что-то ещё?"
    if short:
        # По умолчанию (наличие не спросили) — не сверяемся с остатком вслух, просто фиксируем.
        # Записать в заявку обязательно: раньше эта ветка говорила «записала», а позиция в
        # заказ не попадала, и менеджеру уходило «позиции не записаны» (11.10.2026).
        _record_order_item(sid, it, [p])
        return (f"Записала: {ref} — {_shtuk(int(qn))}. Передам заявку менеджеру, он уточнит "
                f"по наличию на сегодня. Что-то ещё?")
    ask = "Сколько упаковок вам нужно?" if p.get("pack_count") else "Сколько вам нужно?"
    price_part = f" — {_price_phrase(p)}" if asked_price else ""
    return f"Есть {ref}{price_part}. {ask}"


def _recorded_price_reply(sid: str) -> str | None:
    """Прямой вопрос о цене по позиции, которая УЖЕ записана в заявку, — отвечаем КОДОМ.

    Звонок 13.10.2026: на «Да, а сколько это будет стоить?» ход ушёл в нейросеть (позиция
    записана, ожидание количества уже снято) — та назвала 17 500 ₽ за куб и итог 26 775 ₽,
    которых в каталоге нет, а менеджеру в заявку ушли верные 32 963 ₽. Цифра, которую слышит
    клиент, и цифра в заявке расходиться не должны: берём сумму из той же записи заказа.
    """
    p = LOCKED.get(sid)
    if not p:
        return None
    rec = ORDER[sid].get(p.get("name") or "")
    if not rec or not rec.get("total") or rec.get("estimate") or rec.get("backorder"):
        return None
    if rec.get("unit") == "уп":
        qty_phrase = f"{rec['n']} {_plural(rec['n'], 'упаковка', 'упаковки', 'упаковок')}"
    else:
        qty_phrase = _shtuk(rec["n"])
    tail = _per_unit_tail(rec.get("n"), rec.get("unit"), p.get("price"))
    return f"{rec['ref']} — {qty_phrase}, {_rubles(rec['total'])}{tail}. Что-то ещё?"


_AVAIL_UNKNOWN_PHRASE = ("Я цифровой сотрудник, у меня данные на утро — возможно, за сегодня что-то "
                         "уже произвели или привезли, но я этого не знаю. Давайте запишу ваши пожелания, "
                         "и менеджер свяжется с вами с конкретикой.")


def _variant_question(sid: str, it: dict[str, Any], products: list[dict[str, Any]]) -> str | None:
    """Вариантов аксессуара несколько и различаются они цветом/объёмом/моделью («Масло
    Неомид 2л Бесцветный / Орех / Тик», «AM 150 / AM 130») — молча взять первый нельзя:
    ровно так в заявку уходил не тот профиль и не тот сорт (звонки 09.10 и 10.10.2026).
    Спрашиваем один раз на НАБОР вариантов, дальше называем первый вслух и записываем —
    иначе вопрос повторяется слово в слово: формулировка запроса от реплики к реплике
    меняется («масло для террас неомид» → «масло неомид орех»), а набор остаётся тот же."""
    if len(products) < 2:
        return None
    key = ",".join(sorted(str(x.get("id")) for x in products))
    if key in VARIANT_ASKED[sid]:
        return None
    VARIANT_ASKED[sid].add(key)
    names = ", ".join(_accessory_ref(x) for x in products[:3])
    return f"Есть несколько вариантов: {names}. Какой записать?"


def _product_reply(sid: str, per_item: list[tuple[dict[str, Any], list[dict[str, Any]]]],
                    asked_avail: bool = False, asked_price: bool = False) -> str | None:
    """Детерминированная реплика для ОДИНОЧНОЙ определённой позиции.

    Цену/итог считает и озвучивает КОД по каталогу. Возвращает None — тогда отвечает LLM
    (мультизаказ, позиция без размеров, разные типы одного размера без сигнала выбора).

    Разворот Артёма 22.09.2026: приоритет — принять и записать заявку, а не свериться с наличием.
    Наличие/остаток и подбор БЛИЖАЙШЕГО варианта (когда точного размера/исполнения нет) Вера
    озвучивает только если клиент спросил про наличие/цену НАПРЯМУЮ (asked_avail/asked_price) —
    иначе просто уточняет недостающее (обычно длину) и фиксирует позицию как есть, наличие
    решит менеджер. Исключение — обработка пропиткой (антисептик/огнезащита): по ней всегда
    фиксированный ответ «2-3 дня, под заказ», это не вопрос наличия.
    """
    real = [(it, pr) for (it, pr) in per_item if (it.get("text") or "").strip()]
    if len(real) != 1:
        return None  # 0 или мультизаказ → LLM (раздробит по одной, без цен)
    it, products = real[0]

    # Названного сорта по этому размеру нет — спросить ДО записи, а не подставлять молча
    # (звонок 10.10.2026: просили БЦ, в заявку ушёл ВС — см. _mark_grade_mismatch).
    # Один раз на сорт: дальше клиент либо согласился, либо назвал другой размер.
    g_missing = it.get("grade_missing")
    if g_missing and g_missing not in GRADE_ASKED[sid]:
        GRADE_ASKED[sid].add(g_missing)
        have = it.get("grades_available") or []
        # «По этому размеру» — только если размер правда назван. Клиент 02.12.2026 сказал
        # один сорт и ни одной цифры, а услышал «сорта С по этому размеру нет» — про какой
        # размер речь, непонятно ни ему, ни потом нам при разборе звонка.
        scope = (" по этому размеру"
                 if any(it.get(k) for k in ("thickness_mm", "width_mm", "length_mm", "diameter_mm"))
                 else "")
        # Один сорт — вопрос «да/нет»; несколько — вопрос «какой», иначе ответ «да» ничего
        # не выбирает и код опять записал бы первый по остатку, то есть тот же молчаливый
        # подлог, только с разрешением клиента.
        if len(have) == 1:
            return (f"Сорта {g_missing}{scope} сейчас нет — есть сорт {have[0]}. "
                    f"Записать его?")
        have_s = ", ".join(f"сорт {x}" for x in have)
        return (f"Сорта {g_missing}{scope} сейчас нет — есть {have_s}. "
                f"Какой записать?")

    # Названной длины нет ни у одной найденной позиции — сказать вслух и дать выбор,
    # а не записывать несуществующий размер (звонок 14.10.2026 14:41 про наличник 2,70).
    # Отказом это не становится: вторая половина вопроса всегда оставляет заявку живой.
    # Один раз на длину — дальше клиент либо выбрал, либо назвал другой размер.
    l_missing = it.get("length_missing")
    if l_missing and l_missing not in LENGTH_ASKED[sid]:
        LENGTH_ASKED[sid].add(l_missing)
        want = _len_phrase(l_missing)
        have = it.get("lengths_available") or []
        LENGTH_PENDING[sid] = {"want": l_missing, "have": list(have)}
        if len(have) == 1:
            return (f"Длины {want} по этому товару сейчас нет — есть {_len_phrase(have[0])}. "
                    f"Записать её или оставить {want}, менеджер поищет?")
        have_s = ", ".join(_len_phrase(x) for x in have)
        return (f"Длины {want} по этому товару сейчас нет — есть {have_s}. "
                f"Какую записать? Или оставить {want}, менеджер поищет.")

    # Позиция нашлась только в прайсе, остатка на складе нет (catalog.search_backorder).
    # Называем найденное вслух и фиксируем в заявке: до 11.10.2026 Вера на такой товар
    # отвечала «этого нет в каталоге, передам в сметный отдел» — человек слышал, что
    # его товара у склада вообще нет, и уходил (звонок 12:54 про мембрану AM-150).
    # Цену и остаток не называем: по нулевому остатку их подтверждает сметный отдел.
    if products and all(p.get("backorder") for p in products):
        # Позицию уже называли и записали — на ответе про количество вариант заново не
        # переспрашиваем: STT отдаёт «два рулона» без модели, и в выборку опять попадают
        # и AM 150, и AM 130 (живая проверка 11.10.2026).
        known = next((x for x in products if x["name"] in ORDER[sid]), None)
        if known is None:
            q = _variant_question(sid, it, products)
            if q:
                return q
        p = known or _pick_product(products, it)
        announced = p["name"] in ORDER[sid]   # эту позицию уже называли вслух
        _record_order_item(sid, it, [p])
        qty = (ORDER[sid].get(p["name"]) or {}).get("n")
        # Клиент отвечает на «сколько нужно?» — повторять длинное наименование второй раз
        # незачем, по телефону это звучит как заевшая пластинка.
        if announced:
            qty_part = f": {_shtuk(int(qty))}" if qty else ""
            return (f"Записала{qty_part}. Передам в сметный отдел — подтвердят срок "
                    f"и стоимость и перезвонят. Что-то ещё?")
        tail = "Что-то ещё?" if qty else "Сколько нужно?"
        return (f"{_accessory_ref(p)} — такая позиция у нас есть, но не на складе: "
                f"пойдёт под заказ. Записала в заявку, сметный отдел подтвердит срок "
                f"и стоимость и перезвонит. {tail}")

    # Продолжение разговора по уже обсуждаемому товару: клиент назвал количество/подтвердил.
    # Считаем по той же позиции (locked) — цена в итоге совпадёт с озвученной в предложении.
    locked = LOCKED.get(sid)
    if locked and _continues_locked(it, locked) and not _desc_conflict(it, locked):
        return _present(sid, it, locked, asked_avail=asked_avail, asked_price=asked_price)

    has_dims = any(_req_dims(it))
    if not has_dims:
        # Товар без размеров. Если найденные позиции — аксессуары/крепёж/изоляция (у них вообще нет
        # размеров в каталоге) — авто-расчёта по ним нет (решение Sveta): передаём в сметный отдел.
        # Если же это пиломатериал без названного размера («нужна доска») — у него размеры ЕСТЬ,
        # просто клиент их не назвал → возвращаем None, LLM уточнит параметры.
        accessory = products and all(
            not (p.get("thickness_mm") or p.get("width_mm") or p.get("length_mm") or p.get("diameter_mm"))
            for p in products)
        if accessory and not any(x.get("loose_dropped") for x in products):
            # Расчёта по аксессуарам у нас нет (решение Sveta), но позиция всё равно должна
            # попасть в заявку менеджеру: раньше она оставалась только в тексте «о чём
            # говорили», а в списке позиций стояло «не записаны» (звонок 11.10.2026).
            # Если поиск нашёл эти позиции, только выбросив слово клиента («орех» — такого
            # цвета в наличии нет), детерминированно не отвечаем: пусть ответит LLM, ей в
            # контекст уже положено честное «точного совпадения нет, предложи похожее».
            known = next((x for x in products if x["name"] in ORDER[sid]), None)
            if known is None:
                q = _variant_question(sid, it, products)
                if q:
                    return q
            p = known or _pick_product(products, it)
            p["no_price"] = True
            _record_order_item(sid, it, [p])
            # Второй ход по той же позиции (клиент назвал количество) — короткое
            # подтверждение: полное наименование второй раз звучит как заевшая пластинка.
            if known is not None:
                qty = (ORDER[sid].get(p["name"]) or {}).get("n")
                qty_part = f": {_shtuk(int(qty))}" if qty else ""
                return (f"Записала{qty_part}. Расчёт сделает сметный отдел и менеджер "
                        f"перезвонит. Что-то ещё подобрать?")
            return (f"{_accessory_ref(p)} — записала, расчёт сделает сметный отдел и "
                    f"менеджер перезвонит. Что-то ещё подобрать?")
        return None  # «нужна рейка» без размеров → LLM уточнит параметры

    # Только товары, ТОЧНО совпавшие по названным размерам (без «съезда» поиска).
    exact = [p for p in products if _exact_match(p, it)]

    # По умолчанию (клиент не попросил именно сухую) — приоритет НЕ сухой, естественной влажности
    # (п.4 разворота Артёма 22.09.2026). Если сухая всё же выбрана, но строганная/завальцованная
    # не названа явно — приоритет НЕстроганной. Срабатывает только если такой вариант реально есть.
    raw_full = (it.get("raw") or "").lower()
    if exact and "сух" not in raw_full:
        natural_pref = [p for p in exact if "сух" not in (p.get("name") or "").lower()]
        if natural_pref:
            exact = natural_pref
    if exact and not any(w in raw_full for w in ("строган", "завальцован")):
        unplaned_pref = [p for p in exact if not any(w in (p.get("name") or "").lower()
                                                       for w in ("строган", "завальцован"))]
        if unplaned_pref:
            exact = unplaned_pref

    if not exact:
        if not (asked_avail or asked_price):
            # ДЕФОЛТ: наличие не спросили — не сверяемся и не отказываем, просто уточняем
            # недостающее (обычно длину) и фиксируем позицию как есть, дальше решит менеджер.
            # Товара такого размера в каталоге нет — привязать позицию не к чему, но запрос
            # клиента в заявке остаться ДОЛЖЕН: раньше Вера говорила «записала», а менеджеру
            # уходило «позиции не записаны» (звонок 11.10.2026 про вагонку 14х120).
            _record_request_item(sid, it)
            key = _request_key(it)
            # Длину спрашиваем до ДВУХ раз за звонок, и никогда два вопроса подряд: второй —
            # только когда по позиции уже прозвучало «записала», а длины в ней всё ещё нет
            # (звонок 28.11.2026: «нужен брус 140 на 146 м длины» — распознавание отдало
            # 146 как ширину, Вера трижды сказала «записала», заявка ушла без длины).
            # Больше двух раз нельзя: звонок 18.10.2026 16:14 — клиент на каждый ход получал
            # одно и то же «уточните длину», трижды попросил оператора и ушёл.
            asks = REQUEST_LEN_ASKS[sid]
            if not it.get("length_mm") and (asks == 0 or (asks == 1 and REQUEST_SAID[sid])):
                REQUEST_LEN_ASKS[sid] = asks + 1
                LENGTH_ASKED[sid].add(0.0)   # прежний сентинел: на него смотрят другие ветви
                known = _said_label(it) or _request_ref(it)
                if asks:   # спрашиваем во второй раз — не повторяем «поняла» слово в слово
                    return ("Уточню по длине: три метра или шесть? Без неё менеджер "
                            "не посчитает.")
                head = f"Поняла, {known}. " if known else "Поняла. "
                return (head + "Какая длина нужна — три или шесть метров? Запишу заявку, "
                        "дальше менеджер подскажет по наличию.")
            # Проговариваем РАЗОБРАННУЮ позицию, а не сырую расшифровку: звонок
            # 18.10.2026 13:42 — клиенту вслух и менеджеру в заявку ушло «10 листов
            # 10 хлыстов шестиметровых», как распознал движок речи.
            label = _request_ref(it) or it.get("text") or "эту позицию"
            # Позицию уже подтверждали — второй раз то же самое слово в слово не говорим.
            if key in REQUEST_SAID[sid]:
                return f"Эту позицию я уже записала — {label}. Что-то ещё?"
            REQUEST_SAID[sid].add(key)
            return (f"Записала — {label}.{_near_size_note(sid, it)} Передам заявку "
                    f"менеджеру, он свяжется и уточнит по наличию. Что-то ещё?")
        # Точного размера в наличии нет — предлагаем БЛИЖАЙШИЙ по размеру того же типа
        # (раньше брали первый по остатку — мог увести с 45×145 на 50×150).
        # Если уже обсуждаем товар того же сечения (STT повторил неточные размеры/старую длину) —
        # держимся ЕГО (клиент уже принял эту замену), а не выбираем заново другой SKU.
        if locked and _dim_distance_core(it, locked) <= 5.0 and not _desc_conflict(it, locked):
            a = locked
        else:
            a = _nearest_in_catalog(it, products)
        if a:
            qn = catalog._to_num(it.get("quantity_pieces"))
            pk = catalog._to_num(it.get("packs"))
            # Этот вариант уже предлагали и клиент назвал количество/пачки → сразу считаем, не переспрашиваем.
            if locked and a.get("id") == locked.get("id") and (qn or pk):
                return _present(sid, it, a, asked_avail=asked_avail, asked_price=asked_price)
            LOCKED[sid] = a
            # Запомнить запрошенное количество — чтобы на «да» озвучить итог, а не уйти молча.
            PENDING[sid] = {"quantity_pieces": qn, "packs": pk} if (qn or pk) else {}
            price_part = f", {_price_phrase(a)}" if asked_price else ""
            return f"Точно такого размера сейчас нет. Есть близкое — {_full_ref(a)}{price_part}. Подойдёт?"
        return _AVAIL_UNKNOWN_PHRASE

    # Запрошено особое исполнение (профилированный/сухой/антисептир...) — а его в наличии нет
    # среди точных совпадений: НЕ подменяем молча, предлагаем имеющийся вариант как близкое.
    raw_low = (it.get("raw") or "").lower()
    natural = _wants_natural_moisture(raw_low)
    desc_req = _desc_words_in(raw_low)
    if desc_req or natural:
        with_desc = exact
        if natural:
            with_desc = [p for p in with_desc if "сух" not in (p.get("name") or "").lower()]
        if desc_req:
            with_desc = [p for p in with_desc if all(w[:7] in (p.get("name") or "").lower() for w in desc_req)]
        if not with_desc:
            a = _confident_pick(it, exact)
            LOCKED[sid] = a
            qn = catalog._to_num(it.get("quantity_pieces"))
            pk = catalog._to_num(it.get("packs"))
            PENDING[sid] = {"quantity_pieces": qn, "packs": pk} if (qn or pk) else {}
            # Пропитка биозащитой/огнезащитой — фиксированный ответ (Артём 22.09.2026), не вопрос
            # наличия: всегда «2-3 дня, под заказ», независимо от того, спросили про наличие или нет.
            if any(t in raw_low for t in _TREATMENT_WORDS):
                return (f"Такую обработку — антисептирование или огнезащиту — мы делаем за два-три дня "
                        f"после заказа, это под заказ. Базовый материал — {_full_ref(a)} — в наличии. "
                        f"Оформить заявку с обработкой?")
            if not (asked_avail or asked_price):
                return ("Поняла, записала пожелание по этому исполнению — менеджер уточнит "
                        "по наличию и перезвонит с конкретикой. Что-то ещё?")
            price_part = f", {_price_phrase(a)}" if asked_price else ""
            if natural:
                return (f"Естественной влажности этого размера сейчас нет, только сухая. "
                        f"Есть {_full_ref(a)}{price_part}. Подойдёт?")
            return f"Именно в таком исполнении этого размера сейчас нет. Есть {_full_ref(a)}{price_part}. Подойдёт?"
        exact = with_desc

    # Разные ТИПЫ товара одного размера (доска/планкен/штакетник) без сигнала выбора → LLM уточнит назначение.
    if len(_distinct_types(exact)) > 1 and not _has_disambig(it):
        return None

    p = _locked_or_pick(sid, it, exact)
    if not p:
        return None
    return _present(sid, it, p, asked_avail=asked_avail, asked_price=asked_price)


# Ослышки распознавания речи по НАЗВАНИЯМ ПОРОД — там, где подсказать нечему: порода не
# размер, рядом с ней нет цифр, и движок речи уверенно отдаёт похожее слово из своего
# словаря. Звонок 28.11.2026 12:24: «Афина вагонка или ольха» — в каталоге 130 позиций
# вагонки ОСИНЫ и 44 по ольхе, но «Афина» ушла в поиск как порода, ничего не нашлось,
# Вера ответила «точно такого не вижу», и клиент бросил трубку.
# Пополнять ТОЛЬКО по журналу звонков: каждая строка — реально услышанное слово, а не
# догадка. Замена идёт по целому слову, до разбора запроса; в журнал клиентская реплика
# пишется В ИСХОДНОМ виде, чтобы было видно, что сказал человек и что мы поправили.
_MISHEARD_SPECIES = {
    "афина": "осина", "афины": "осины", "афине": "осине",
    "офина": "осина", "офины": "осины",
}
_MISHEARD_RE = re.compile(r"\b(" + "|".join(_MISHEARD_SPECIES) + r")\b", re.IGNORECASE)


def _fix_misheard(sid: str, transcript: str) -> str:
    """Поправить известные ослышки распознавания в реплике клиента (см. _MISHEARD_SPECIES)."""
    def sub(m: re.Match) -> str:
        return _MISHEARD_SPECIES[m.group(1).lower()]

    fixed = _MISHEARD_RE.sub(sub, transcript)
    if fixed != transcript:
        log.info("sid=%s ослышка исправлена: %r → %r", sid, transcript, fixed)
    return fixed


async def build_reply(session_id: str, transcript: str) -> str:
    """Полный цикл: extract → поиск по каждой позиции → контекст → LLM-ответ.

    Обновляет историю диалога session_id. Может бросить исключение из llm.chat —
    ловит вызывающий (Telegram/HTTP-обёртка).
    """
    sid = str(session_id)

    # ── Быстрый детерминированный ход «имя» (сразу после приветствия) ──────────────
    # Приветствие уже спросило «как могу обращаться?». Первая реплика клиента — имя.
    # Отвечаем мгновенно, БЕЗ двух LLM-вызовов → нет паузы и нет филлера «Секунду».
    # Если клиент сразу про заказ (_maybe_name → None) — уходим в обычный ход.
    if not HISTORY[sid]:
        nm = _maybe_name(transcript)
        if nm is not None and not _is_confused(transcript) and (
                _carries_request(transcript) or _asks_operator(transcript)):
            # Клиент с первой секунды о деле («а Ирину будьте добры, Александр», «мне
            # нужен брус на баню»). Шаблонное «Очень приятно! Расскажите, что вам нужно»
            # здесь — ответ мимо: человек уже сказал, и повторяет во второй раз
            # (звонки 17–18.10.2026). Имя из этой же фразы забираем, отвечает модель.
            NAME[sid] = nm or _name_in_text(transcript) or NAME.get(sid, "")
            if not NAME[sid]:
                NAME.pop(sid, None)
            nm = None
        if nm is not None:
            if nm:
                NAME[sid] = nm
            if _is_confused(transcript):
                # Человек не понял, КУДА попал, — «очень приятно» тут звучит глухо.
                # Представляемся заново, коротко и по делу (звонок 11.10.2026 10:28).
                answer = ("Это компания Азбука Леса, я принимаю заявки на пиломатериалы. "
                          "Подскажите, какой материал вас интересует?")
                HISTORY[sid].append({"role": "user", "content": transcript})
                HISTORY[sid].append({"role": "assistant", "content": answer})
                HISTORY[sid] = HISTORY[sid][-HISTORY_MAX:]
                _log_turn(sid, "user", transcript)
                _log_turn(sid, "assistant", answer)
                return answer
            greet = f"Очень приятно, {nm}! " if nm else "Очень приятно! "
            # Утверждённое вступление про приём заявки (как в SYSTEM_PROMPT, режим приёма заявок) —
            # говорится ОДИН раз сразу после имени. Раньше быстрый ход отдавал укороченную версию.
            answer = greet + "Расскажите, что вам нужно, — подберу и запишу."
            HISTORY[sid].append({"role": "user", "content": transcript})
            HISTORY[sid].append({"role": "assistant", "content": answer})
            _log_turn(sid, "user", transcript)
            _log_turn(sid, "assistant", answer)
            return answer

    # Реплику клиента журналим ДО вызовов LLM: если провайдер отвалится и ответ
    # уйдёт фолбэком из обёртки, в журнале всё равно будет видно, что клиент сказал
    # (урок 25 плейбука — «наблюдаемая тишина» не должна путаться с настоящей).
    _log_turn(sid, "user", transcript)
    # Известные ослышки по породам правим ПОСЛЕ журнала и ДО разбора: в журнале остаётся
    # то, что сказал человек, а искать и отвечать мы идём по исправленному слову.
    transcript = _fix_misheard(sid, transcript)
    try:
        q = await llm.extract_query(transcript, history=HISTORY[sid][-HISTORY_MAX:])
    except Exception as e:
        log.exception("extract_query failed: %s", e)
        q = {"items": []}
    items = q.get("items") or []
    for it in items:                 # окна/рамы/стёкла: сантиметры клиента → мм, см. _normalize_cm_item
        _normalize_cm_item(it)
    # Ответ на наш же вопрос «какую длину записать»: подменяем длину в позиции до поиска,
    # иначе ниже по стеку останется длина, которой нет, и Вера проговорит обе.
    if LENGTH_PENDING.get(sid):
        pend = LENGTH_PENDING[sid]
        chosen = _chosen_length(transcript, pend["have"])
        if chosen is not None:
            for it in items:
                it["length_mm"] = chosen
                it.pop("length_missing", None)
                # Отвергнутую длину вычищаем из текста запроса: extract_query склеивает
                # ответ с историей («наличник на 2,70, давайте 2,20»), и нейросеть потом
                # зачитывает клиенту обе — ту, которой нет, первой.
                for key in ("raw", "text"):
                    if it.get(key):
                        it[key] = _strip_length(it[key], pend["want"])
            LENGTH_PENDING.pop(sid, None)
        elif items:
            LENGTH_PENDING.pop(sid, None)   # заговорил о другом — вопрос снят
    log.info("sid=%s items=%s", sid, items)

    per_item = [(it, _search_item(it)) for it in items]
    for it, products in per_item:          # до журнала: несовпадение сорта и длины должно попасть и в него
        _mark_grade_mismatch(it, products)
        _mark_length_mismatch(it, products)
    _log_found(sid, per_item)
    low = transcript.lower()

    # Просьбу о живом человеке помечаем ВСЕГДА, до всех ветвлений: ниже ход может уйти
    # в заказ или к нейросети, и тогда пометка в заявку не попадёт. Менеджеру важно
    # видеть такие звонки первыми, даже если Вера успела всё записать.
    if _asks_operator(transcript) or _asks_callback(low):
        MANAGER_REQUEST[sid] += 1

    # ── Просьба соединить с человеком — ДЕТЕРМИНИРОВАННО ──────────────────────────
    # 5 звонков из 7 за 17–18.10.2026. Импровизация нейросети («живых сотрудников на
    # линии нет») звучала как отказ навсегда. Срабатывает только когда в реплике нет
    # товарных позиций: «мне нужен брус, соедините с менеджером» — это всё-таки заказ.
    if not items and _asks_operator(transcript):
        answer = _operator_reply(sid, bool(ORDER.get(sid)), _transfer_target(transcript))
        clean_for_history, _ = split_end(answer)
        HISTORY[sid].append({"role": "user", "content": transcript})
        HISTORY[sid].append({"role": "assistant", "content": clean_for_history})
        HISTORY[sid] = HISTORY[sid][-HISTORY_MAX:]
        _log_turn(sid, "assistant", clean_for_history)
        return answer

    dstate = DELIVERY[sid]
    stage = dstate.get("stage")

    # ── ДОСТАВКА как ДЕТЕРМИНИРОВАННАЯ state-machine ──────────────────────────────
    # Реплики по доставке (сумма, адрес, дата) бот выдаёт ГОТОВЫМ текстом из кода —
    # нейросеть к цифрам доставки не подпускается (иначе озвучивала выдуманные суммы:
    # «600»/«4000» вместо посчитанных 7000). direct_reply != None → llm.chat пропускается.
    pickup = any(w in low for w in ("самовывоз", "заберу", "забер", "сам приеду", "сам заберу"))
    enter_delivery = ("достав" in low) and stage not in ("await_place", "await_date")
    direct_reply: str | None = None
    context_block = ""

    def _amt(a: int) -> str:
        return f"{a:,}".replace(",", " ") + " рублей"

    # ── Сигнал «это всё / больше ничего» → ПОВТОР заказа с ОБЩЕЙ суммой (просьба Артёма 2026-06-01) ──
    last_assistant = next((m["content"] for m in reversed(HISTORY[sid]) if m.get("role") == "assistant"), "")
    asked_more = ("что-то ещё" in last_assistant.lower()) or ("что-то еще" in last_assistant.lower())
    no_new_item_glob = not any((it.get("text") or "").strip() for it, _ in per_item)
    explicit_done = any(s in low for s in ("это всё", "это все", "больше ничего", "на этом всё",
                                           "на этом все", "ничего больше", "достаточно", "пока всё", "пока все"))
    neg_more = any(w in low for w in ("нет", "не надо", "не нужно", "всё", "все", "закончил", "хватит"))
    done_signal = (no_new_item_glob and bool(ORDER.get(sid)) and len(low) < 40
                   and stage not in ("await_place", "await_date", "await_name", "confirm", "done")
                   and not pickup and not enter_delivery
                   and (explicit_done or (asked_more and neg_more)))

    def _ask_name_or_close(prefix: str) -> str:
        """Следующий шаг закрытия: спросить имя, если ещё не знаем, иначе сразу прощание.

        Имя спрашиваем В КОНЦЕ, а не в приветствии (решение Светы и Артёма 09.10.2026):
        номер звонящего телефония отдаёт сама, а имя в финале не стоит клиенту ожидания.
        """
        if NAME.get(sid):
            # Имя обычно известно из приветствия, поэтому прощание НЕ склеиваем со сводкой:
            # «хорошего дня» кладёт трубку, а клиент не успел бы поправить дату/адрес.
            DELIVERY[sid]["stage"] = "confirm"
            return prefix + " Всё верно?"
        DELIVERY[sid]["stage"] = "await_name"
        return prefix + " И подскажите, как вас записать в заявке?"

    if pickup and len(low) < 60 and stage != "await_date":
        DELIVERY[sid] = {"stage": "await_name", "mode": "pickup"}
        direct_reply = _ask_name_or_close(
            "Самовывоз бесплатный — со склада в Красном Селе, улица Свободы, дом 44 А.")
    elif stage == "await_name":
        nm = _maybe_name(transcript, asked=True)
        if nm:
            NAME[sid] = nm
        DELIVERY[sid]["stage"] = "done"
        direct_reply = ((f"Записала, {nm}. " if nm else "Поняла. ")
                        + CLOSING_LINE + END_TAG)
    elif stage == "confirm":
        # Клиент ответил на «Всё верно?» → прощание (звонок завершается) либо правка.
        if any(w in low for w in ("не верно", "неверно", "не так", "не правильно", "неправильно",
                                  "подожд", "поправ", "измен", "другой", "другую", "лучше")):
            DELIVERY[sid]["stage"] = None
            direct_reply = "Поняла, поправим. Подскажите, что изменить?"
        else:
            DELIVERY[sid]["stage"] = "done"
            direct_reply = CLOSING_LINE + END_TAG
    elif done_signal:
        # Повторяем собранный заказ + общая сумма, затем сразу к вопросу доставки.
        summ = _order_summary(sid)
        if summ:
            direct_reply = summ + " Подскажите, нужна доставка или самовывоз со склада в Красном Селе?"
    elif any(w in low for w in _PAINT_WORDS) and stage not in ("await_place", "await_date", "await_name", "confirm", "done"):
        # Покраска — отдельная услуга: без поиска цены/количества, заявка менеджеру (просьба Артёма 2026-06-01).
        direct_reply = ("Покраску материала выполняет менеджер по отдельной заявке — я обязательно её "
                        "зафиксирую и передам, он свяжется с вами и всё рассчитает. Подобрать вам сам материал?")
    elif enter_delivery:
        DELIVERY[sid] = {"stage": "await_place", "mode": "delivery"}
        direct_reply = "В какой город или населённый пункт нужно доставить заказ?"
    elif stage == "await_place" and len(low) < 60:
        # Улицу/дом НЕ спрашиваем (просьба Артёма 2026-06-01): достаточно населённого пункта,
        # цена усреднённая по нему. После пункта сразу спрашиваем день доставки.
        # Снимаем ведущий предлог («в Гатчину»→«Гатчину»), чтобы не вышло «доставка в в Гатчину».
        place = re.sub(r"^(в|во|на)\s+", "", transcript.strip(), flags=re.IGNORECASE)
        zone = delivery.zone_from_place(place)
        gkm = None
        # Незнакомый пункт (нет в выверенной таблице, не общий СПб) → геокодинг OSM → зона по расстоянию.
        if zone is None and not delivery.is_spb_generic(place):
            zone, gkm = await delivery.geocode_zone(place)
        if delivery.is_spb_generic(place) and zone is None:
            # Назвали город целиком — переспрашиваем район; со 2-го раза не зацикливаемся.
            tries = dstate.get("place_tries", 0) + 1
            dstate["place_tries"] = tries
            if tries >= 2:
                dstate.update({"place": "Санкт-Петербург", "zone": None, "stage": "await_date"})
                direct_reply = ("Санкт-Петербург большой — точную стоимость доставки рассчитает менеджер. "
                                "На какой день вам нужна доставка?")
            else:
                direct_reply = ("Санкт-Петербург большой, стоимость зависит от района. Подскажите район "
                                "или ближайший населённый пункт — например, Красное Село, Горелово или Пушкин.")
        elif zone is None:
            # Незнакомый/нерасслышанный пункт: один переспрос, потом — на менеджера, без зацикливания.
            tries = dstate.get("place_tries", 0) + 1
            dstate["place_tries"] = tries
            if tries >= 2:
                dstate.update({"place": place, "zone": None, "stage": "await_date"})
                direct_reply = ("Поняла. Точную стоимость доставки по этому пункту рассчитает менеджер. "
                                "На какой день вам нужна доставка?")
            else:
                direct_reply = "Не расслышала пункт. Повторите, пожалуйста, в какой город или посёлок доставить заказ?"
        else:
            vol, maxlen = _order_volume_length(sid)
            # km нужен для дальней зоны (50+ км, тариф за км) — берём из геокодинга, если был.
            amount, note = delivery.compute(maxlen, vol, zone, manip=False, km=gkm) if vol else (None, "no_order")
            dstate.update({"place": place, "zone": zone, "stage": "await_date"})
            if amount is not None:
                dstate["amount"] = amount
                direct_reply = (f"Доставка в {delivery.place_spoken(place)} — {_amt(amount)}. "
                                f"На какой день вам нужна доставка?")
            else:
                direct_reply = ("Точную стоимость доставки по этому пункту рассчитает менеджер. "
                                "На какой день вам нужна доставка?")
    elif stage == "await_date":
        resolved_date = _resolve_relative_date(transcript)
        dstate.update({"date": transcript.strip(), "date_resolved": resolved_date})
        amt = dstate.get("amount")
        place = dstate.get("place", "")
        # Пункт зачитываем в сводке ТОЛЬКО если он распознан (zone != None). Иначе это мог быть
        # не расслышанный топоним — не выдаём его за факт.
        place_ok = dstate.get("zone") is not None and place
        loc = f"в {delivery.place_spoken(place)}" if place_ok else "по указанному адресу"
        cost_part = f", стоимость доставки {_amt(amt)}" if amt else ", стоимость доставки рассчитает менеджер"
        # «послезавтра»/«в пятницу» и т.п. — распознаём в реальную календарную дату (МСК), а не
        # только повторяем слова клиента (иначе заявка в сметный отдел уходит без точной даты).
        said = transcript.strip()
        said = said[:1].lower() + said[1:]   # «В пятницу» → «в пятницу»: это середина фразы
        date_part = f"{said} ({resolved_date})" if resolved_date else said
        direct_reply = _ask_name_or_close(
            f"Записала: доставка {date_part} {loc}{cost_part}.")
    else:
        # Голое подтверждение («да, давайте») к предложенной замене с уже названным количеством →
        # озвучиваем ИТОГ детерминированно (иначе LLM подтвердит без суммы — баг «итог не озвучен»).
        affirm = any(w in low for w in ("да", "давай", "подойд", "хорош", "согла", "беру", "годит", "устра", "ага", "угу")) and len(low) < 30
        no_new_item = not any((it.get("text") or "").strip() for it, _ in per_item)
        # Прямой вопрос про наличие/цену (разворот Артёма 22.09.2026) — иначе Вера в них не лезет.
        asked_avail = _asks_availability(low)
        asked_price = _asks_price(low)
        det = None
        # Прямой вопрос о цене по уже зафиксированной позиции тоже считаем КОДОМ, а не нейросетью:
        # «affirm» ограничен длиной реплики (<30 символов), и звонок 13.10.2026 в него не попал —
        # «Да, а сколько это будет стоить?» (31 символ) ушёл в LLM, та выдумала 17 500 ₽ за куб и
        # итог 26 775 ₽, а менеджеру в заявку ушли верные 32 963 ₽. Цифры клиенту и в заявке
        # разъезжаться не должны.
        if (affirm or asked_price) and no_new_item and LOCKED.get(sid) and PENDING.get(sid):
            p = LOCKED[sid]
            synth = {"text": _type_word(p), "raw": "",
                     "quantity_pieces": PENDING[sid].get("quantity_pieces"),
                     "packs": PENDING[sid].get("packs")}
            if catalog.compute_total(p, synth):
                det = _present(sid, synth, p, asked_avail=asked_avail, asked_price=asked_price)
        # Иначе — обычный детерминированный ход: одиночная определённая позиция считается кодом.
        if det is None:
            det = _product_reply(sid, per_item, asked_avail=asked_avail, asked_price=asked_price)
        # Цену по уже записанной позиции называем из заявки, а не отдаём нейросети — см.
        # _recorded_price_reply (звонок 13.10.2026: выдуманные 17 500 ₽ за куб).
        if det is None and asked_price and no_new_item:
            det = _recorded_price_reply(sid)
        if det is not None:
            direct_reply = det
        else:
            # Мультизаказ / уточнение / разные типы — отвечает LLM (без цифр цен, см. промпт).
            context_block = _build_context_block(per_item, asked_avail=asked_avail, asked_price=asked_price)
            for it, products in per_item:
                # В заказ пишем товар каталога ТОЛЬКО если он совпадает с названным размером.
                # Иначе в заявку уходила соседняя позиция, и в повторе заказа звучал её
                # размер, а не размер клиента (разбор недели 03-09.11.2026: просили колья
                # 80 мм — в повторе «диаметр 60»). Размер клиента держим в заявке, пока он
                # сам не согласился на другой: сметный отдел подберёт замену.
                if products and any(_exact_match(pr, it) for pr in products):
                    _record_order_item(sid, it, products)
                elif (it.get("text") or "").strip():
                    # Товара в каталоге нет совсем, а Вера обещает «передам в сметный отдел» —
                    # пусть запрос останется в позициях заявки: без этого менеджер видел
                    # «позиции не записаны» и сам запрос только в тексте разговора.
                    _record_request_item(sid, it)

    if direct_reply is not None:
        # Детерминированный ответ по доставке — нейросеть не вызываем.
        answer = direct_reply
    else:
        # Второй system-блок — динамический: дата, день недели и открыт ли склад сейчас.
        # Отдельным сообщением, чтобы не ломать кэш префикса на большом SYSTEM_PROMPT.
        msgs = [{"role": "system", "content": prompts.SYSTEM_PROMPT},
                {"role": "system", "content": _today_block()}]
        msgs += HISTORY[sid][-HISTORY_MAX:]
        msgs.append({"role": "user", "content": transcript + "\n\n" + context_block})
        answer = await llm.chat(msgs, temperature=0.3, max_tokens=110)
        answer = delivery.render_tags(answer)  # на случай, если LLM всё же выставит тег

    # Просьбу «пусть мне перезвонят» подтверждаем ОДИН раз за звонок и ПЕРВОЙ фразой —
    # иначе она теряется: детерминированные ходы нейросеть не зовут, а в её ответе
    # подтверждение может не прозвучать (см. _asks_callback). Если Вера уже сказала это
    # сама, второй раз не дублируем.
    if _asks_operator(transcript) and sid not in OPERATOR_ACKED:
        OPERATOR_ACKED.add(sid)
        answer = f"Хорошо, оставлю сотрудникам напоминание — {_callback_promise()}. " + answer

    if _asks_callback(low) and sid not in CALLBACK_ACKED:
        CALLBACK_ACKED.add(sid)
        if not _CALLBACK_RE.search(answer):
            answer = _CALLBACK_ACK + " " + answer

    # В историю кладём БЕЗ служебного END_TAG, чтобы модель не копировала его в будущих репликах.
    clean_for_history, _ = split_end(answer)
    HISTORY[sid].append({"role": "user", "content": transcript})
    HISTORY[sid].append({"role": "assistant", "content": clean_for_history})
    HISTORY[sid] = HISTORY[sid][-HISTORY_MAX:]
    _log_turn(sid, "assistant", clean_for_history)
    return answer
