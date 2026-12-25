"""PDF «все движения клиента для 1С» (для сверки с 1С и для Dispatch).
Запуск из корня репозитория, база — копия /backup с моста:

    ORDER_DB=/path/live.db python3 tools/client_pdf.py <id клиента> <ДД.ММ.ГГГГ> [папка]

Внутри — проверки: сумма позиций = итог накладной, дельта долга каждой
операции, итоговый долг = долг клиента в базе. Упал assert — разбираться,
а не отдавать PDF. Только чтение.
"""
import os, sys, json, sqlite3
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import invoice_pdf
S = sys.argv[3] if len(sys.argv) > 3 else "."
c = sqlite3.connect("file:" + os.environ["ORDER_DB"] + "?mode=ro", uri=True)
CID, TODAY = int(sys.argv[1]), sys.argv[2]
NAME, WH = c.execute("select c.name, w.name from clients c join warehouses w on w.id=c.warehouse_id where c.id=?", (CID,)).fetchone()
def n(x): return f"{int(round(x)):,}".replace(",", "'")
def dt(ts): return f"{ts[8:10]}.{ts[5:7]}.{ts[0:4]}"
def pname(i): return f"{i['name'].split(' (')[0]} {i['volume']}"
ops = [(oid, ts, typ, json.loads(data)) for oid, ts, typ, data in c.execute(
    "select id, ts, type, data from operations where client_id=? and status='done' order by id", (CID,))]
assert all(t in ("invoice", "payment", "return") for _, _, t, _ in ops)
# Стартовый долг = долг в базе минус все дельты журнала (old_debt первой
# операции не годится: в него входит заменённая/отменённая накладная —
# проверка 25.12.2026); стартовый долг, записанный первой накладной нового
# клиента, тоже уходит в «долг на начало».
DB_DEBT = c.execute("select debt from clients where id=?", (CID,)).fetchone()[0]
start = DB_DEBT - sum(x[1] for _, _, _, d in ops for x in d["debt_deltas"] if x[0] == CID)
for _, _, typ, d in ops:
    if typ == "invoice":
        delta = sum(x[1] for x in d["debt_deltas"] if x[0] == CID)
        s = sum(i["qty"] * i["price"] for i in d["items"]); pay = d.get("payment") or 0
        if abs(delta - (s - pay)) >= 0.01:          # накладная создала клиента со стартовым долгом
            start += delta - (s - pay)
debt = start
moves, inv_secs, ret_secs, pays = [], [], [], []
tot = {"invoice": 0, "payment": 0, "return": 0}; cnt = {"invoice": 0, "payment": 0, "return": 0}
for oid, ts, typ, d in ops:
    delta = sum(x[1] for x in d["debt_deltas"] if x[0] == CID)
    if typ == "payment":
        debt -= d["amount"]; assert abs(delta + d["amount"]) < 0.01
        tot["payment"] += d["amount"]; cnt["payment"] += 1
        moves.append([dt(ts), "Оплата (приход денег)", f"№{oid}", "", n(d["amount"]), n(debt)])
        pays.append([dt(ts), f"№{oid}", n(d["amount"]), ""])
        continue
    rows = [[pname(i), n(i["qty"]), n(i["price"]), n(i["qty"] * i["price"])] for i in d["items"]]
    qty = sum(i["qty"] for i in d["items"]); s = sum(i["qty"] * i["price"] for i in d["items"])
    assert abs(s - d["total"]) < 0.01, oid
    if typ == "invoice":
        pay = d.get("payment") or 0
        debt += s; tot["invoice"] += s; cnt["invoice"] += 1
        moves.append([dt(ts), "Расходная накладная", f"№{oid}", n(s), "", n(debt)])
        foot = f"Итого: {len(rows)} поз., {n(qty)} шт, {n(s)} сом"
        if pay:
            debt -= pay; tot["payment"] += pay; cnt["payment"] += 1
            moves.append([dt(ts), "Оплата при накладной", f"№{oid}", "", n(pay), n(debt)])
            pays.append([dt(ts), f"№{oid}", n(pay), "оплата при накладной, в 1С отдельный документ"])
            foot += f". При накладной принята оплата {n(pay)} сом — в 1С отдельным документом"
        inv_secs.append({"title": f"Расходная накладная — {dt(ts)} — в боте №{oid} — покупатель: {NAME}",
            "headers": ["Товар, фасовка", "Кол-во, шт", "Цена", "Сумма"], "rows": rows,
            "widths": [100, 24, 24, 24], "numbered": True, "footer": foot})
    else:
        assert abs(delta + s) < 0.01, oid
        debt -= s; tot["return"] += s; cnt["return"] += 1
        moves.append([dt(ts), "Возврат товара", f"№{oid}", "", n(s), n(debt)])
        ret_secs.append({"title": f"Возврат товара от покупателя — {dt(ts)} — в боте №{oid} — покупатель: {NAME}",
            "headers": ["Товар, фасовка", "Кол-во, шт", "Цена", "Сумма"], "rows": rows,
            "widths": [100, 24, 24, 24], "numbered": True,
            "footer": f"Итого: {len(rows)} поз., {n(qty)} шт, {n(s)} сом"})
assert abs(debt - DB_DEBT) < 0.01, (debt, DB_DEBT)
first = dt(ops[0][1])
srows = [[f"Долг на начало учёта в боте (до {first})", "", n(start)],
         ["Расходные накладные (продажа)", str(cnt["invoice"]), n(tot["invoice"])]]
if cnt["return"]: srows.append(["Возврат товара от покупателя", str(cnt["return"]), n(tot["return"])])
srows += [["Оплаты (приход денег)", str(cnt["payment"]), n(tot["payment"])], [f"Долг на {TODAY}", "", n(debt)]]
chk = f"Проверка: {n(start)} + {n(tot['invoice'])}" + (f" − {n(tot['return'])}" if cnt["return"] else "") + f" − {n(tot['payment'])} = {n(debt)}"
sections = [{"title": "1. Итоги", "headers": ["Показатель", "Кол-во документов", "Сумма, сом"], "widths": [100, 40, 42], "rows": srows, "footer": chk},
            {"title": "2. Все движения по порядку", "numbered": True,
             "headers": ["Дата", "Документ", "№ в боте", "Товар (+)", "Оплата / возврат (−)", "Долг после"],
             "widths": [22, 52, 20, 26, 28, 24], "rows": moves}]
for k, s in enumerate(inv_secs):
    s["title"] = f"3.{k+1}. " + s["title"]; sections.append(s)
for k, s in enumerate(ret_secs):
    s["title"] = f"4.{k+1}. " + s["title"]; sections.append(s)
sections.append({"title": f"{5 if ret_secs else 4}. Оплаты (приход денег) — покупатель: {NAME}", "numbered": True,
    "headers": ["Дата", "№ в боте", "Сумма, сом", "Примечание"], "widths": [28, 26, 34, 84], "rows": pays,
    "footer": f"Итого оплат: {cnt['payment']} шт, {n(tot['payment'])} сом"})
buf = invoice_pdf.generate_report_pdf(f"{NAME} — все движения для 1С",
    f"ОсОО «ВЕТОП» · склад {WH} · период {first} – {TODAY} · данные бота на {TODAY}", sections,
    footer="Для 1С: каждая накладная — отдельный документ «Реализация» с датой из заголовка; "
           "каждая оплата — отдельный приход денег; возврат — отдельный документ возврата от покупателя.")
out = f"{S}/{NAME.replace(' ', '_')}_движения_для_1С_{TODAY}.pdf"
open(out, "wb").write(buf.getvalue()); print(out, len(buf.getvalue()))
print(cnt, tot, start, debt)
