"""Проверка перемещения по партиям: ORDER_DB=live.db SRC=Бишкек DST=Кара-Балта
python3 tools/transfer_check.py < заказ.txt (строки «Товар фасовка N к|шт MM/YY»).
"""
import os, sys, re
os.environ.setdefault("TELEGRAM_TOKEN", "x"); os.environ.setdefault("ANTHROPIC_API_KEY", "x")
os.environ["DB_PATH"] = os.environ["ORDER_DB"]
sys.path.insert(0, "/home/user/my-claude-bot")
import db, prices, bot
db.init(bot.ADMIN_ID, bot.WAREHOUSE_NAMES, bot.STAFF)
if hasattr(bot, "_refresh_price_dependents"): bot._refresh_price_dependents()
wh = db.warehouse_by_name(os.environ.get("SRC","Бишкек")); dst = db.warehouse_by_name(os.environ.get("DST","Кара-Балта"))
def norm_exp(s):
    m = re.match(r"(\d{1,2})[./](\d{2,4})$", s); mm, yy = int(m.group(1)), int(m.group(2))
    if yy < 100: yy += 2000
    return f"{mm:02d}.{yy}"
for line in sys.stdin:
    line = line.strip()
    if not line: continue
    m = re.match(r"^(.*?)\s*(\d+)\s*(к|шт)\s*(\d{1,2}/\d{2})$", line)
    pname, n, unit, exp = m.group(1).strip(), int(m.group(2)), m.group(3), norm_exp(m.group(4))
    label, pids, rest, cands = bot._parse_sales_query(pname)
    if len(pids) != 1 or rest:
        print("⚠️ неоднозначно:", line, label, pids, rest, cands); continue
    p = prices.BY_ID[pids[0]]
    qty = n * p["box"] if unit == "к" else n
    stock = db.stock_qty(wh["id"], p["id"])
    bs = db.product_batches_of(wh["id"], p["id"])
    bl = "; ".join(f"{b['expiry']}×{b['qty']}" for b in bs)
    have = sum(b['qty'] for b in bs if b['expiry'] == exp)
    flag = "OK" if have >= qty else f"НЕТ ({have} в партии {exp})"
    dst_stock = db.stock_qty(dst["id"], p["id"])
    print(f"№{p['id']} {p['name']} | кор {p['box']} | нужно {qty} шт ({n} {unit}) срок {exp} | Бишкек {stock} [{bl}] | {flag} | в КБ сейчас {dst_stock} | прайс {p['price']}")
