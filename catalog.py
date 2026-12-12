"""Поиск по каталогу Азбуки Леса (SQLite).

LLM передаёт сюда структурированные параметры, мы возвращаем top-N товаров.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

import product_attrs

DB_PATH = Path(__file__).resolve().parent / "catalog.db"


def _to_num(v: Any) -> float | None:
    """Достать число из int/float/строки («10 штук»→10, «2,5 куба»→2.5). None если нет."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    import re
    m = re.search(r"\d+(?:[.,]\d+)?", str(v))
    return float(m.group().replace(",", ".")) if m else None


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def get_yml_date() -> str:
    with _connect() as con:
        row = con.execute("SELECT value FROM meta WHERE key='yml_date'").fetchone()
        return row["value"] if row else ""


# Слова-«модификаторы», которые в названиях товаров часто отсутствуют
# (они в категориях). Если запрос содержит только их + общее слово — отрубаем их.
# ВАЖНО: «строганная/строганый» и «сухая/сухой» реально есть в названиях товаров
# (проверено в catalog.db) и различают товары (напр. «доска сухая строганная» vs
# «доска сухая каркасная» — разные позиции с разной ценой). Раньше они были в этом
# списке и отбрасывались как шум — из-за этого поиск подменял товар молча (2026-07-23).
# «бруса» — другой случай: это НЕ атрибут, различающий товары (как сухая/мокрая), а
# половина категорийного словосочетания «имитация бруса». В каталоге реальные позиции
# называются по профилю без слова «бруса» («Имитация Карельский профиль», «Имитация
# Скандинавский профиль») — если клиент назвал только общее «имитация бруса» (не назвал
# профиль), строгий AND-поиск требовал буквальное «бруса» в названии и находил 0, хотя
# сотни штук в наличии под именем без «бруса» (вопрос Артёма 17.08). «имитация» одна
# уже однозначно ведёт только в эту товарную линейку (проверено — других категорий с
# этим словом в каталоге нет), так что дропать «бруса» безопасно.
_GENERIC_MODIFIERS = {"обрезная", "обрезной", "необрезная", "бруса"}

# Окна, верандные рамы, стёкла к ним и декоративные заборы склад мерит в САНТИМЕТРАХ
# («Рама верандная 120х150 см»), и клиент называет их так же — «рама сто двадцать на
# сто пятьдесят». Числа при этом приезжают в поля *_mm, и сравнение шло 120 мм против
# 1200 мм в базе (мм там теперь верные, см. CM_TAIL_RE в data_loader). Для этих семейств
# маленькое число — это сантиметры: окна или рамы 120 мм не бывает, минимальная в
# каталоге — 30х30 см. Порог 300: ниже него считаем сантиметрами, выше оставляем как мм
# (клиент мог сказать «метр двадцать» — тогда извлечение уже отдало 1200).
# Звонок 02.12.2026, 14:00 — та самая потерянная рама 1,2×1,5 м.
_CM_FAMILY_RE = re.compile(
    r"\b(окн[оаеуиы]|окон|рам[аыуе]|рамк|веранд|стекл|частокол|палисад)", re.IGNORECASE)
_CM_MAX_MM = 300.0


# Сорт в каталоге лежит в трёх разных местах: поле sort («Э», «А», «В», «Б»), слова
# «сорт АВ» в названии (доска, планкен, евровагонка) и буквы в кавычках («"А"», «"Э"»).
# Фильтровать сорт ПОСЛЕ выборки, как делал brain, нельзя: поиск отдаёт только 8 позиций
# по убыванию остатка, и нужный сорт в них может не попасть. Звонок 02.12.2026, 12:54:
# клиент просил вагонку сорта «цэ» (латинская C = каталожный «С»), а Вера ответила
# «сорта С нет, есть А и ШТИЛЬ» — при 53 упаковках «Евровагонка сорт С» на складе
# (992 и 1102 ₽). Поэтому сорт уходит в SQL, до лимита.
# На вход ждём КАНОНИЧЕСКИЙ сорт (кириллица, без разделителей) — его готовит
# brain._canon_grade, он же сводит «цэ»→«С», «а-бэ»→«АВ».
_GRADE_SQL_RE = re.compile(r"^[АБВСЭ]{1,3}$")


def _grade_sql(grade: str) -> tuple[str, list[Any]]:
    g = (grade or "").strip().upper()
    if not _GRADE_SQL_RE.match(g):
        return "", []
    gl = g.lower()
    ors = ["UPPER(COALESCE(sort,'')) = ?", "name_lower LIKE ?", "name_lower LIKE ?"]
    prm: list[Any] = [g, f"%сорт {gl}%", f'%"{gl}"%']
    if len(g) > 1:  # «Вагонка "Штиль" АВ 13х126мм» — сорт стоит в названии без слова «сорт».
        ors.append("name_lower LIKE ?")
        prm.append(f"% {gl} %")   # LIKE матчит строку ЦЕЛИКОМ — без хвостового % не сработает
    return "(" + " OR ".join(ors) + ")", prm


def is_cm_family(text: str | None) -> bool:
    """Окна, верандные рамы, стёкла к ним, декоративные заборы — их размеры в сантиметрах.

    Один источник правды для каталога, поиска и озвучки (brain): и склад в названиях,
    и клиент в речи называют эти товары сантиметрами, а не миллиметрами.
    """
    return bool(text and _CM_FAMILY_RE.search(text))


def _cm_dims(text: str | None, *vals: float | None) -> tuple[float | None, ...]:
    """Размеры сантиметрового семейства перевести в мм. Остальные вернуть как есть."""
    if not is_cm_family(text):
        return vals
    return tuple(v * 10 if v is not None and 0 < float(v) <= _CM_MAX_MM else v for v in vals)



# Слова назначения и вежливости: в названиях товаров они ничего не значат, а в поиске
# работали как фильтр и роняли выдачу в ноль. Звонок 02.12.2026, 13:54: «Окно для веранды
# нестандартного размера» — строгий поиск дал 0, свободный нашёл 8 деревянных окон, но
# выбросил ради этого «для», «веранды», «нестандартного», «размера» и пометил выдачу как
# «точного совпадения нет». Вера прочитала пометку и сказала клиенту, что окон у нас
# вообще не бывает — при 19 окнах в наличии от 1610 ₽.
# Выкидываем их ДО поиска: по названию товар всё равно находится остальными словами
# («дверь для бани» → «дверь» + «бани»), а ложного промаха больше нет.
_STOP_WORDS_RE = re.compile(
    r"^(для|под|при|над|без|около|примерно|нужн\w*|надо|хочу|хотел\w*|как(ой|ая|ое|ие)|"
    r"сколько|стоит|стоимость|цена|цену|цены|можно|пожалуйста|нестандартн\w*|нестандарт|"
    r"размер\w*|люб(ой|ая|ое|ые|ых)|вообще|типа|вроде|что-то|чего-то|какие-то)$",
    re.IGNORECASE)


def _tokens(text: str) -> list[str]:
    """Понизим регистр и разобьём по пробелам — для case-insensitive Cyrillic LIKE.
    Слова назначения («для», «нестандартного размера») отбрасываем — см. _STOP_WORDS_RE."""
    return [t for t in text.lower().split()
            if t and len(t) >= 3 and not _STOP_WORDS_RE.match(t)]


_VOWELS = "аеёиоуыэюя"

# Окончания прилагательных: род/число/падеж. Нужны, чтобы «скошенная» (так STT
# расслышал на звонке Артёма 09.10.2026) и «скошенный» (как в названии товара)
# сводились к одной основе «скошенн». Старое правило срезало только последнюю
# гласную — «скошенная»→«скошенна», что не матчит «скошенный» НИ в одном названии,
# поиск давал 0, дальше search_loose выбрасывал слово и молча подсовывал
# «Планкен прямой» вместо скошенного (440 шт в наличии).
# Режем от длинных к коротким; порог длины основы — 4 символа, чтобы не сточить
# короткие существительные («сосна», «доска», «рейка» сюда не попадают).
_ADJ_SUFFIXES = (
    "ыми", "ими", "ого", "его", "ому", "ему",
    "ый", "ий", "ой", "ая", "яя", "ое", "ее", "ые", "ие",
    "ым", "им", "ом", "ем", "ых", "их", "ую", "юю",
)


def _stem_token(t: str) -> str:
    """Грубый стемминг под падежи/формы: «планки»/«планка»→«планк» (ловит «планкен»),
    «доски»→«доск», «скошенная»/«скошенный»→«скошенн». Сначала пробуем срезать
    окончание прилагательного, иначе — хвостовую гласную у слов длиннее 4 символов."""
    for suf in _ADJ_SUFFIXES:
        if t.endswith(suf) and len(t) - len(suf) >= 4:
            return t[: -len(suf)]
    return t[:-1] if len(t) > 4 and t[-1] in _VOWELS else t


def _enrich_with_attrs(row: dict[str, Any]) -> dict[str, Any]:
    """Подмешать реальные характеристики карточки (product_attrs.py) — url и
    Влажность/Тех.обработка/Поверхность/Порода/Сорт. Нет данных — не трогаем строку,
    ничего не выдумываем (см. правило 18а в tyos_prompts.py)."""
    scraped = product_attrs.get(str(row["id"]))
    if scraped:
        if scraped.get("url"):
            row["url"] = scraped["url"]
        line = product_attrs.relevant_line(scraped.get("attrs") or {})
        if line:
            row["attrs_line"] = line
    return row


def _do_search(
    sql_parts: list[str],
    params: list[Any],
    limit: int,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM products WHERE " + " AND ".join(sql_parts) + " ORDER BY count DESC LIMIT ?"
    params = params + [limit]
    with _connect() as con:
        rows = [dict(r) for r in con.execute(sql, params).fetchall()]
    return [_enrich_with_attrs(r) for r in rows]


def search(
    text: str | None = None,
    thickness_mm: float | None = None,
    width_mm: float | None = None,
    length_mm: float | None = None,
    diameter_mm: float | None = None,
    species: str | None = None,
    grade: str | None = None,
    available_only: bool = True,
    limit: int = 8,
    _cm_done: bool = False,
) -> list[dict[str, Any]]:
    """Найти товары с graceful fallback: сначала строгий поиск, если 0 — ослабляем
    фильтры по очереди (сорт → порода → длина → дополнительные слова).

    `grade` — канонический сорт из brain._canon_grade («АВ», «ВС», «С», «Э»). Фильтрует
    в SQL, до лимита выборки (см. _grade_sql). Если с сортом не нашлось ничего — поиск
    повторяется без сорта, чтобы Вера могла назвать клиенту альтернативу вслух.
    `_cm_done` — внутренний флаг: размеры сантиметровых семейств уже переведены в мм.
    """
    base: list[str] = ["1=1"]
    base_params: list[Any] = []
    if available_only:
        base.append("available=1 AND count > 0")

    if not _cm_done:
        thickness_mm, width_mm, length_mm = _cm_dims(text, thickness_mm, width_mm, length_mm)

    grade_cond, grade_params = _grade_sql(grade) if grade else ("", [])
    if grade_cond:
        base.append(grade_cond)
        base_params.extend(grade_params)

    tokens = _tokens(text) if text else []
    # выкидываем общие модификаторы — их в названиях обычно нет
    primary = [t for t in tokens if t not in _GENERIC_MODIFIERS]

    has_dims = thickness_mm is not None or width_mm is not None or diameter_mm is not None
    has_filter = has_dims or species or primary

    def attempt(strict_species: bool, strict_length: bool, strict_tokens: bool,
                dim_tol: float = 0.0) -> list[dict[str, Any]]:
        sql_parts = list(base)
        params: list[Any] = list(base_params)

        def add_dim(col: str, val: float) -> None:
            if dim_tol > 0:  # допуск для приблизительных размеров («около 15»)
                sql_parts.append(f"{col} BETWEEN ? AND ?")
                params.extend([val * (1 - dim_tol), val * (1 + dim_tol)])
            else:
                sql_parts.append(f"{col} = ?"); params.append(val)

        # Толщина+ширина сравниваются ПОРЯДОК-НЕЗАВИСИМО: клиент/STT мог сказать «12 на 45»
        # вместо «45 на 12». Каталог хранит размер в фикс-порядке, поэтому матчим обе ориентации.
        if thickness_mm is not None and width_mm is not None:
            t, w = float(thickness_mm), float(width_mm)
            if dim_tol > 0:
                sql_parts.append(
                    "((thickness_mm BETWEEN ? AND ? AND width_mm BETWEEN ? AND ?) "
                    "OR (thickness_mm BETWEEN ? AND ? AND width_mm BETWEEN ? AND ?))")
                params.extend([t * (1 - dim_tol), t * (1 + dim_tol), w * (1 - dim_tol), w * (1 + dim_tol),
                               w * (1 - dim_tol), w * (1 + dim_tol), t * (1 - dim_tol), t * (1 + dim_tol)])
            else:
                sql_parts.append("((thickness_mm = ? AND width_mm = ?) OR (thickness_mm = ? AND width_mm = ?))")
                params.extend([t, w, w, t])
        elif thickness_mm is not None:
            add_dim("thickness_mm", float(thickness_mm))
        elif width_mm is not None:
            add_dim("width_mm", float(width_mm))
        if diameter_mm is not None:
            add_dim("diameter_mm", float(diameter_mm))
        if length_mm is not None and strict_length:
            sql_parts.append("length_mm = ?"); params.append(float(length_mm))
        if species and strict_species:
            sql_parts.append("species = ?"); params.append(species.lower())
        if strict_tokens and primary:
            for t in primary:
                sql_parts.append("name_lower LIKE ?"); params.append(f"%{_stem_token(t)}%")
        return _do_search(sql_parts, params, limit)

    # Если вообще никаких фильтров — ничего не возвращаем (не сыпем рандом).
    if not has_filter:
        return []

    # Двухчисловые товары без явной толщины (дверь/окно/щит «900х2000») — extract_query
    # кладёт первое число в width_mm, второе в length_mm (Ш×В на слух), а импорт
    # каталога для ЛЮБОГО товара парсит числа в названии по порядку в thickness_mm/
    # width_mm (см. data_loader.py) — для «Дверь... 900х2000» это thickness_mm=900,
    # width_mm=2000. Из-за разъезда конвенций строгий поиск даёт 0, а нижняя лесенка
    # (дропает токены) может подхватить случайный товар с тем же одним числом
    # («мебельный щит 900х900» вместо двери 900х2000) — баг найден в дайджесте 27.07
    # (дверь «Волна» 900х2000 → ответ «нет в каталоге», хотя товар есть). Поэтому
    # пробуем точный swap (thickness_mm=width_mm, width_mm=length_mm) ПЕРВЫМ делом,
    # раньше обычной лесенки — швап уже сам прогоняет полную лесенку с токенами.
    if diameter_mm is None and thickness_mm is None and width_mm is not None and length_mm is not None:
        swapped = search(text=text, thickness_mm=width_mm, width_mm=length_mm,
                         length_mm=None, diameter_mm=None, species=species, grade=grade,
                         available_only=available_only, limit=limit, _cm_done=True)
        if swapped:
            return swapped

    # Лесенка от строгого к мягкому. Минимум 1 фильтр всегда сохраняется,
    # чтобы не возвращать случайные товары.
    attempts: list[tuple[bool, bool, bool]] = [(True, True, True)]
    if species:
        attempts.append((False, True, True))  # снимаем породу
    if length_mm is not None and (has_dims or primary):
        attempts.append((False, False, True))  # снимаем длину — предложит то же сечение в другой длине (можно распилить)
    # «Только размеры» (без названия) — ТОЛЬКО когда названия вообще нет. Если primary
    # непустой (клиент назвал материал — «брусок», «доска» и т.п.), токены НИКОГДА не
    # дропаем: иначе поиск по одним размерам подсовывает товар другой категории с теми
    # же цифрами в названии («Брусок 40х60х2500» → «Уголок 40х60х2500» — разное назначение
    # в строительстве, баг от Артёма 17.08).
    if not primary and has_dims:
        attempts.append((False, False, False))

    seen = set()
    for flags in attempts:
        if flags in seen:
            continue
        seen.add(flags)
        results = attempt(*flags)
        if results:
            return results
    # Допуск по размерам: «около 15 см» ловит 16/18 мм и т.п., когда точного совпадения нет.
    # Та же граница: без названия — токены дропать некуда (их и не было), с названием —
    # держим токены строго во всех попытках допуска.
    if has_dims:
        tol_flags = [(False, True, True), (False, False, True)]
        if not primary:
            tol_flags.append((False, False, False))
        for flags in tol_flags:
            results = attempt(*flags, dim_tol=0.25)
            if results:
                return results
    # Названного сорта в каталоге нет — отдаём ту же выдачу без фильтра по сорту.
    # Пустой ответ тут был бы хуже: brain не смог бы ни назвать альтернативу,
    # ни пометить несовпадение сорта (_mark_grade_mismatch).
    if grade_cond:
        return search(text=text, thickness_mm=thickness_mm, width_mm=width_mm,
                      length_mm=length_mm, diameter_mm=diameter_mm, species=species,
                      grade=None, available_only=available_only, limit=limit, _cm_done=True)
    return []


def search_loose(text: str, limit: int = 8, available_only: bool = True) -> list[dict[str, Any]]:
    """Свободный поиск без размеров: токены из запроса через LIKE.

    Если по ВСЕМ токенам сразу ничего не нашлось (незнакомое/редкое слово исполнения,
    например «завальцованный», которого нет ни в одном названии) — пробуем без хвостовых
    токенов, чтобы всё равно найти товар того же типа для альтернативы (баг 2026-09:
    клиента без вариантов футболили в сметный отдел вместо ближайшего по размеру)."""
    tokens = [t for t in _tokens(text) if t not in _GENERIC_MODIFIERS]
    if not tokens:
        return []
    for n in range(len(tokens), 0, -1):
        subset = tokens[:n]
        sql_parts = ["available=1 AND count > 0"] if available_only else ["1=1"]
        params: list[Any] = []
        for t in subset:
            sql_parts.append("name_lower LIKE ?")
            params.append(f"%{_stem_token(t)}%")
        rows = _do_search(sql_parts, params, limit)
        if rows:
            # Если ради результата пришлось выбросить слова — это НЕ то, что просил
            # клиент, а ближайшая альтернатива. Помечаем, чтобы выше по стеку товар не
            # выдали за запрошенный (звонок Артёма 09.10.2026: выброшено «скошенная» →
            # молча записан «Планкен прямой»).
            dropped = tokens[n:]
            if dropped:
                for r in rows:
                    r["loose_dropped"] = dropped
            return rows
    return []


# Модель товара пишут и через дефис, и через пробел: клиент говорит «AM-150», в фиде
# «AM 150». Токен «am-150» не матчил ни одно название — поэтому перед поиском по прайсу
# дефис между буквами и цифрами разжимаем в пробел.
_MODEL_DASH_RE = re.compile(r"(?<=[A-Za-zА-Яа-я])-(?=\d)")


def search_backorder(text: str, limit: int = 3) -> list[dict[str, Any]]:
    """Поиск по ВСЕМУ прайсу, включая позиции с нулевым остатком — «под заказ».

    Зачем: в фиде 1548 позиций, остаток есть у 601. Вся неосновная линейка (мембраны,
    плёнки, профили) лежит с count=0, и поиск по наличию её не видел — на товар ИЗ
    ПРАЙСА Азбуки Вера отвечала «этого нет, передам в сметный отдел» (звонок 11.10.2026
    12:54: просили «диффузионную мембрану AM-150», в прайсе есть «Ондутис PRO AM 150»
    за 9 743 ₽ с остатком 0; клиент бросил трубку).

    Берём только позиции, совпавшие по ВСЕМ словам запроса (loose_dropped пуст): «похожее»
    вместо запрошенного тут не нужно — для этого есть обычный search_loose по наличию.
    И только БЕЗ размеров, то есть аксессуары (мембраны, плёнки, Ондулин, масла, крепёж —
    335 позиций с нулевым остатком): по пиломатериалу поведение остаётся прежним, его
    сценарий Артём отлаживал отдельно, и «нет на складе» про доску Вера не говорит.
    Найденное помечаем backorder=True: цену такой позиции вслух НЕ называем (остаток
    нулевой, срок и цену подтверждает сметный отдел) и в сумму заказа не кладём.
    """
    rows = search_loose(_MODEL_DASH_RE.sub(" ", text), limit=limit * 5, available_only=False)
    out = []
    for r in rows:
        if r.get("loose_dropped") or (r.get("count") or 0) > 0:
            continue
        if any(r.get(k) for k in ("thickness_mm", "width_mm", "length_mm", "diameter_mm")):
            continue   # пиломатериал — не наша ветка
        r["backorder"] = True
        out.append(r)
    return out[:limit]


def piece_volume_m3(thickness_mm: float | None, width_mm: float | None, length_mm: float | None,
                    diameter_mm: float | None = None) -> float | None:
    """Объём одной штуки в м³ (для расчёта кубатуры).

    Круглые товары (столб/бревно с диаметром) — объём цилиндра π·r²·длина.
    Прямоугольные (доска/брус) — толщина × ширина × длина.
    """
    import math
    if diameter_mm and length_mm:
        r = (diameter_mm / 1000) / 2
        return math.pi * r * r * (length_mm / 1000)
    if not (thickness_mm and width_mm and length_mm):
        return None
    return (thickness_mm / 1000) * (width_mm / 1000) * (length_mm / 1000)


def pieces_for_volume(thickness_mm: float, width_mm: float, length_mm: float, target_m3: float) -> int:
    """Сколько штук нужно для целевого объёма (округление вверх)."""
    v1 = piece_volume_m3(thickness_mm, width_mm, length_mm)
    if not v1:
        return 0
    import math
    return max(1, math.ceil(target_m3 / v1))


def _description_extra(p: dict[str, Any]) -> str | None:
    """Фолбэк, если карточку не удалось сопоставить (attrs_line нет): в description
    фида иногда есть то, чего нет в name (порода/влажность/сорт в скобках) — не
    выдумываем, просто берём то, что реально написано в фиде."""
    desc = (p.get("description") or "").strip()
    name = (p.get("name") or "").strip()
    if not desc or desc == name:
        return None
    groups = [g.strip() for g in re.findall(r"\(([^)]+)\)", desc)]
    extra = [g for g in groups if g and g not in name]
    return ", ".join(extra) if extra else None


def format_product_line(p: dict[str, Any]) -> str:
    """Однострочка для контекста LLM: имя, характеристики, цена, остаток, объём."""
    parts = [p["name"]]
    attrs_line = p.get("attrs_line") or _description_extra(p)
    if attrs_line:
        parts.append(attrs_line)
    parts.append(f"{int(p['price'])} ₽")
    if p.get("pack_count"):
        parts.append(f"уп. {p['pack_count']} шт")
    if p["count"]:
        parts.append(f"в наличии {p['count']}")
    v = piece_volume_m3(p.get("thickness_mm"), p.get("width_mm"), p.get("length_mm"), p.get("diameter_mm"))
    if v:
        parts.append(f"объём 1 шт = {v:.4f} м³")
    return " · ".join(parts)


def compute_total(p: dict[str, Any], it: dict[str, Any]) -> dict[str, Any] | None:
    """Детерминированный расчёт количества и итоговой суммы по одной позиции.

    LLM ошибается в округлении/умножении, поэтому считаем сами. Возвращает
    {"how": "<человекочитаемая выкладка с суммой>", "total": int} или None,
    если количество не задано (тогда LLM просто уточнит).
    """
    import math

    price = int(p["price"])
    pack = p.get("pack_count")
    v1 = piece_volume_m3(p.get("thickness_mm"), p.get("width_mm"), p.get("length_mm"), p.get("diameter_mm"))
    # LLM иногда отдаёт количество строкой («10 штук», «два куба») — вытаскиваем число.
    target = _to_num(it.get("target_m3"))
    qty = _to_num(it.get("quantity_pieces"))
    packs = _to_num(it.get("packs"))

    def fmt(n: int) -> str:
        return f"{n:,}".replace(",", " ")

    if pack:  # цена указана за упаковку из pack шт
        if packs:
            n = int(packs)
        elif qty:
            n = math.ceil(float(qty) / pack)
        elif target and v1:
            pieces = math.ceil(float(target) / v1)
            n = math.ceil(pieces / pack)
        else:
            return None
        total = n * price
        pieces = int(n * pack)
        return {"total": total, "n": int(n), "unit": "уп", "pack": int(pack), "pieces": pieces,
                "price": price, "how": f"{n} уп × {fmt(price)} = {fmt(total)} ₽ (по {pack} шт в упаковке)"}

    # цена за штуку
    if qty:
        n = int(qty)
    elif target and v1:
        n = math.ceil(float(target) / v1)
    else:
        return None
    total = n * price
    return {"total": total, "n": int(n), "unit": "шт", "pack": None, "pieces": int(n),
            "price": price, "how": f"{n} шт × {fmt(price)} = {fmt(total)} ₽"}
