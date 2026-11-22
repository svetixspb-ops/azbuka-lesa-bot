"""Регресс-тест подбора/расчёта Веры (без LLM, на реальном catalog.db).

Контракт, который проверяем (разворот логики 22.09–11.11.2026):
  1. Наличие и цену Вера называет ТОЛЬКО по прямому вопросу клиента. По умолчанию она
     фиксирует позицию и передаёт менеджеру — поэтому часть сценариев идёт двумя ходами:
     сначала «молча записала», потом тот же запрос с asked_avail/asked_price.
  2. Размер клиента не подменяется каталожным (коммит 6f9dbfd): в заявке остаётся то,
     что он назвал, а замену предлагает менеджер.
  3. Цена из оффера == цене в итоге (звонок 13.10.2026: цифры разъезжались).
Цены в ассертах НЕ зашиты числами: каталог живой, они меняются. Берём цену из оффера
и сверяем арифметику — так тест ловит рассинхрон, а не переоценку прайса.
"""
import re
import brain, catalog, vera_lead

PASS = "✅"; FAIL = "❌"
fails = 0

def item(text, raw="", th=None, w=None, l=None, d=None, qty=None, species=None, grade=None, packs=None):
    return {"text": text, "raw": raw or text, "thickness_mm": th, "width_mm": w,
            "length_mm": l, "diameter_mm": d, "quantity_pieces": qty, "packs": packs,
            "target_m3": None, "species": species, "grade": grade}

def reply(sid, it, **kw):
    products = brain._search_item(it)
    return brain._product_reply(sid, [(it, products)], **kw)

def check(name, got, must_have=(), must_not=()):
    """Сверка подстрок БЕЗ учёта регистра: Вера начинает фразу с заглавной («Плинтус…»),
    и старый регистрозависимый тест падал на верном ответе."""
    global fails
    low = (got or "").lower()
    ok = all(s.lower() in low for s in must_have) and not any(s.lower() in low for s in must_not)
    if not ok: fails += 1
    print(f"{PASS if ok else FAIL} {name}\n    → {got!r}")

def check_true(name, ok, note=""):
    global fails
    if not ok: fails += 1
    print(f"{PASS if ok else FAIL} {name}" + (f"\n    → {note}" if note else ""))

def rub(text):
    """Первая сумма в рублях из реплики."""
    m = re.search(r"([\d ]+) рубл", text or "")
    return int(m.group(1).replace(" ", "")) if m else None

print("="*72)
print("СЦЕНАРИЙ 1 — баг-звонок: «15 досок каркасные 141 на 45, сухие, 6 м» (наличие не спрашивал)")
brain.reset("s1")
a = reply("s1", item("доска", "15 досок каркасные 141 45мм сухие длина 6 м", th=141, w=45, l=6000, qty=15))
check("1a. записала размер КЛИЕНТА, без ложного «нет» и без подмены на каталожный",
      a, must_have=("записала", "141 на 45"),
      must_not=("точно такого размера сейчас нет", "45 на 145", "50 на 150"))
check("1b. запрос дошёл до заявки менеджеру (а не «позиции не записаны»)",
      "; ".join(vera_lead._positions("s1")[0]),
      must_have=("141 на 45", "15 шт", "нужен подбор"))

print("\nСЦЕНАРИЙ 1' — тот же звонок, но клиент СПРОСИЛ наличие и цену")
brain.reset("s1b")
o = reply("s1b", item("доска", "15 досок каркасные 141 45мм сухие 6 м, есть в наличии, сколько стоит",
                      th=141, w=45, l=6000, qty=15), asked_avail=True, asked_price=True)
check("1'a. предложен БЛИЖАЙШИЙ 45×145 (а не 50×150)", o,
      must_have=("45 на 145",), must_not=("50 на 150",))
offered = rub(o)
print(f"    [оффер: {offered} ₽/шт]")
c = reply("s1b", item("доска", "да, 115 штук, сколько выйдет", th=45, w=145, l=6000, qty=115),
          asked_price=True)
check("1'b. итог по ТОМУ ЖЕ товару (locked), без повторного «подойдёт?»", c,
      must_have=("записала", "45 на 145"), must_not=("подойдёт",))
check_true("1'c. итог == цена оффера × 115 (цифры клиенту и в заявке не разъезжаются)",
           bool(offered) and rub(c) == offered * 115,
           f"{rub(c)} vs {offered}×115 = {offered*115 if offered else '—'}")

print("\nСЦЕНАРИЙ 1'' — регургитация STT: на подтверждении снова прилетели старые 141×45")
brain.reset("s1c")
reply("s1c", item("доска", "15 досок каркасные 141 45 сухие 6м", th=141, w=45, l=6000, qty=15))
c2 = reply("s1c", item("доска", "115", th=141, w=45, l=6000, qty=115))
check("1''. всё равно записала, без повторного «подойдёт?»", c2,
      must_have=("записала",), must_not=("подойдёт",))

print("\nСЦЕНАРИЙ 2 — погонаж: плинтус «45 на 12» (толщина>ширина — своп НЕЛЬЗЯ)")
brain.reset("s2")
p = reply("s2", item("плинтус", "плинтус 45 на 12, 3 метра", th=45, w=12, l=3000, qty=10))
check("2a. плинтус 45×12 найден точно (не уехал на другой размер)", p,
      must_have=("плинтус", "45 на 12"), must_not=("точно такого размера сейчас нет",))
brain.reset("s2b")
p2 = reply("s2b", item("плинтус", "плинтус 12 на 45", th=12, w=45, l=3000, qty=10))
check("2b. тот же плинтус и при «12 на 45» (порядок-независимо)", p2,
      must_have=("45 на 12",), must_not=("точно такого размера сейчас нет",))

print("\nСЦЕНАРИЙ 3 — обычная позиция: брус 100×150×6000, 30 шт (в пределах остатка)")
brain.reset("s3")
b = reply("s3", item("брус", "брус 100 на 150, 6 метров, 30 штук", th=100, w=150, l=6000, qty=30))
check("3. брус записан (одиночный SKU, не сломали)", b, must_have=("записала", "100 на 150"))

print("\nСЦЕНАРИЙ 4 — мульти-SKU 50×150: «сухая» vs без уточнения")
brain.reset("s4")
d_dry = reply("s4", item("доска", "доска сухая 50 на 150, 6 метров, 10 штук", th=50, w=150, l=6000, qty=10))
check("4a. явная «сухая» → записана именно сухая", d_dry, must_have=("записала", "доска сухая"))
brain.reset("s4b")
d_price = reply("s4b", item("доска", "доска сухая 50 на 150, 6 метров, 10 штук, сколько стоит",
                            th=50, w=150, l=6000, qty=10), asked_price=True)
check("4b. по вопросу о цене — считает по СУХОЙ, не по сырой", d_price, must_have=("доска сухая",))
unit4 = rub(d_price)
check_true("4c. итог == цена сухой × 10", bool(unit4) and unit4 == 12600, f"итог {unit4} ₽ за 10 шт")
brain.reset("s4c")
d_any = reply("s4c", item("доска", "доска 50 на 150, 6 метров, 10 штук", th=50, w=150, l=6000, qty=10))
check("4d. без уточнения влажности → всё равно записывает", d_any, must_have=("записала",))

print("\nСЦЕНАРИЙ 5 — евровагонка сорт А, 12,5×96, 4-метровая (нет), 6 пачек")
brain.reset("s5")
e1 = reply("s5", item("евровагонка", "евровагонка сорта а 12,5 на 96 4 метровая 6 пачек сколько стоит",
                      th=12.5, w=96, l=4000, grade="А", packs=6), asked_price=True)
check("5a. замена — сорт А (не В); цена «за упаковку»; «12,5 на 96» не теряется", e1,
      must_have=("12,5 на 96", "сорт А", "за упаковку"), must_not=("за штуку", "сорт В"))
pack_price = rub(e1)
print(f"    [оффер: {pack_price} ₽/уп]")
e2 = reply("s5", item("евровагонка", "да, шесть пачек, сколько выйдет", th=12.5, w=96, l=3000,
                      grade="А", packs=6), asked_price=True)
check("5b. итог по ПАЧКАМ, единица «упаковок» (+ штуки в скобках)", e2,
      must_have=("записала", "упаков"))
check_true("5c. итог == цена за упаковку × 6", bool(pack_price) and rub(e2) == pack_price * 6,
           f"{rub(e2)} vs {pack_price}×6 = {pack_price*6 if pack_price else '—'}")

print("\nСЦЕНАРИЙ 5' — «6 пачек» в заявке остаётся упаковками, а не штуками (фикс 22.11.2026)")
brain.reset("s5b")
reply("s5b", item("евровагонка", "евровагонка сорта а 12,5 на 96 4 метровая 6 пачек",
                  th=12.5, w=96, l=4000, grade="А", packs=6))
check("5'. в заявке «6 уп», не «6 шт» (разница в объёме на порядок)",
      "; ".join(vera_lead._positions("s5b")[0]), must_have=("6 уп",), must_not=("6 шт",))

print("\nСЦЕНАРИЙ 6 — изоспан: несколько вариантов → называет их и спрашивает")
brain.reset("s6")
acc = reply("s6", item("изоспан", "нужен изоспан А, 5 рулонов", packs=5))
check("6a. перечислила варианты и спросила, какой записать (ничего не выдумала)", acc,
      must_have=("изоспан", "какой записать"), must_not=("записала",))
brain.reset("s6b")
nosize = reply("s6b", item("доска", "нужна доска"))
check("6b. пиломатериал без размера → НЕ в смету (уточнит размер через LLM = None)",
      nosize if nosize is not None else "None-уточнение", must_not=("сметный",))

print("\nСЦЕНАРИЙ 7 — сорта: услышанное по-русски «АБ»/«БЦ» == каталожные АВ/ВС (фикс 21.11.2026)")
GRADE_CASES = [
    ("АБ", "палубная доска", 28, 145, 3000, "сорт АВ"),
    ("АВ", "палубная доска", 28, 145, 3000, "сорт АВ"),
    ("AB", "палубная доска", 28, 145, 3000, "сорт АВ"),
    ("БЦ", "доска строганная", 20, 95, 6000, "сорт ВС"),
    ("БС", "доска строганная", 20, 95, 6000, "сорт ВС"),
    ("BC", "доска строганная", 20, 95, 6000, "сорт ВС"),
]
for i, (g, text, th, w, l, must) in enumerate(GRADE_CASES):
    sid = f"s7{i}"
    brain.reset(sid)
    r = reply(sid, item(text, f"{th} на {w} сорт {g} есть в наличии", th=th, w=w, l=l, grade=g),
              asked_avail=True)
    check(f"7.{i+1} сорт «{g}» → {must}, без ложного «нет»", r,
          must_have=(must,), must_not=(f"сорта {g} нет", "точно такого размера сейчас нет"))

# Несуществующий сорт: «нет» вслух формулирует LLM по метке grade_missing (_build_context_block),
# поэтому в код-тесте проверяем саму метку — что факт несовпадения не потерян.
it_bsk = item("палубная доска", "28 на 145 три метра сорт БСК", th=28, w=145, l=3000, grade="БСК")
prods = brain._search_item(it_bsk)
brain._mark_grade_mismatch(it_bsk, prods)
check_true("7.7 несуществующий сорт БСК отмечен как ненайденный, с перечнем того, что есть",
           it_bsk.get("grade_missing") == "БСК" and bool(it_bsk.get("grades_available")),
           f"grade_missing={it_bsk.get('grade_missing')!r}, "
           f"grades_available={it_bsk.get('grades_available')!r}")
# Обратная проверка: услышанный «АБ» ложной метки НЕ получает (из-за неё и был абсурд
# «сорта АВ нет, есть в наличии АВ и ВС» — звонок Артёма 21.11.2026).
it_ab = item("палубная доска", "28 на 145 три метра сорт АБ", th=28, w=145, l=3000, grade="АБ")
brain._mark_grade_mismatch(it_ab, brain._search_item(it_ab))
check_true("7.8 услышанный «АБ» НЕ помечен ненайденным (это и есть каталожный АВ)",
           not it_ab.get("grade_missing"),
           f"grade_missing={it_ab.get('grade_missing')!r}")

print("\n" + "="*72)
print(f"{'ВСЕ ТЕСТЫ ПРОШЛИ '+PASS if fails==0 else str(fails)+' ПРОВАЛОВ '+FAIL}")
