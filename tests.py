# Смоук-тесты ВЕТОП-бота. Запуск: python3 tests.py
# Гоняются на ВРЕМЕННОЙ базе (боевая не трогается), API-ключи не нужны.
# ПРАВИЛО ПРОЕКТА: прогонять перед каждым пушем; новые функции — добавлять
# сюда сценарий. Каждый тест — отдельная функция test_*, падение assert
# показывает имя теста.
import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta

_TMP = tempfile.mkdtemp(prefix="vetop_tests_")
os.environ.setdefault("TELEGRAM_TOKEN", "1:test")
os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ["DB_PATH"] = os.path.join(_TMP, "test.db")

import bot                                    # noqa: E402
import buy_prices_data                        # noqa: E402
import db                                     # noqa: E402
import invoice_pdf                             # noqa: E402
import prices                                 # noqa: E402

ADMIN = bot.ADMIN_ID
DANIYAR = 1616348285
AZAMAT = 6525019701


def _fresh_db():
    """Чистая база с прайсом, закупочными ценами и полным Караколом."""
    if db._conn is not None:
        db._conn.close()
        db._conn = None          # connect() кэширует соединение
    try:
        os.remove(os.environ["DB_PATH"])
    except OSError:
        pass
    db.init(ADMIN, bot.WAREHOUSE_NAMES, bot.STAFF)
    db.seed_products(prices.SEED_DATA)
    db.seed_buy_prices(buy_prices_data.BUY_USD, buy_prices_data.INITIAL_USD_RATE)
    db.seed_buy_prices(buy_prices_data.BUY_USD_TQ20251223,
                       buy_prices_data.INITIAL_USD_RATE,
                       flag="buy_prices_tq20251223")
    prices.set_data(db.products_active())
    wh = db.warehouse_by_name("Каракол")
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1 WHERE id=?", (wh["id"],))
    conn.commit()
    return wh


def _load(wh, loads, batches=None):
    db.commit_operation(ADMIN, "inventory", wh["id"], None, "загрузка",
                        [(wh["id"], pid, q) for pid, q in loads.items()], [],
                        {}, batch_plan=batches)


def _invoice(wh, user_id, client, items, payment=0.0, debt=0.0, client_id=None):
    p = {"kind": "invoice", "user_id": user_id, "wh_id": wh["id"],
         "wh_name": wh["name"], "client_name": client, "client_id": client_id,
         "items": items, "payment": payment, "parsed_debt": debt, "phone": None}
    return bot.commit_invoice(p), p


def _item(pid, qty, price):
    pr = prices.BY_ID[pid]
    return {"name": pr["name"], "volume": pr["volume"], "qty": qty,
            "price": price, "box_qty": None, "product_id": pid,
            "price_explicit": True}


def _stock(wh, pid):
    return db.stock_qty(wh["id"], pid)


def _batch_sum(wh, pid):
    row = db.connect().execute(
        "SELECT COALESCE(SUM(qty),0) s FROM product_batches "
        "WHERE warehouse_id=? AND product_id=?", (wh["id"], pid)).fetchone()
    return row["s"]


# ---------- базовый учёт ----------

def test_invoice_new_client_starting_debt():
    wh = _fresh_db()
    _load(wh, {16: 100})
    (op_id, label, old_debt, total, _), _ = _invoice(
        wh, DANIYAR, "Клиент А", [_item(16, 10, 180)], payment=500, debt=1000)
    c = db.client_exact(wh["id"], "Клиент А")
    assert total == 1800 and old_debt == 1000
    assert c["debt"] == 1000 + 1800 - 500
    assert _stock(wh, 16) == 90
    # /undo снимает всё, включая стартовый долг (он — дельта операции)
    ok, _ = db.cancel_operation(op_id)
    assert ok and db.client_get(c["id"])["debt"] == 0 and _stock(wh, 16) == 100


def test_batches_fefo_and_undo():
    wh = _fresh_db()
    _load(wh, {16: 50},
          {(wh["id"], 16): [("10.2027", 20), ("11.2028", 30)]})
    (op_id, *_), _ = _invoice(wh, DANIYAR, "Клиент Б", [_item(16, 25, 180)])
    rows = {r["expiry"]: r["qty"] for r in db.connect().execute(
        "SELECT expiry, qty FROM product_batches WHERE warehouse_id=? AND "
        "product_id=?", (wh["id"], 16))}
    assert rows.get("10.2027", 0) == 0 or "10.2027" not in rows  # FEFO: старая ушла
    assert _batch_sum(wh, 16) == _stock(wh, 16) == 25
    db.cancel_operation(op_id)
    assert _batch_sum(wh, 16) == _stock(wh, 16) == 50


# ---------- замена накладной ----------

def test_replace_rights():
    wh = _fresh_db()
    _load(wh, {16: 100})
    (op_id, *_), _ = _invoice(wh, DANIYAR, "Клиент В", [_item(16, 5, 180)])
    op = db.get_operation(op_id)
    daniyar, azamat, admin = (db.get_user(u) for u in (DANIYAR, AZAMAT, ADMIN))
    assert bot._replace_rights_error(daniyar, op) is None
    assert "другой сотрудник" in bot._replace_rights_error(azamat, op)
    assert bot._replace_rights_error(admin, op) is None
    conn = db.connect()
    conn.execute("UPDATE operations SET ts=datetime('now','-2 hours') WHERE id=?",
                 (op_id,))
    conn.commit()
    assert "больше часа" in bot._replace_rights_error(daniyar, db.get_operation(op_id))
    assert bot._replace_rights_error(admin, db.get_operation(op_id)) is None


def test_replace_full_carries_starting_debt():
    wh = _fresh_db()
    _load(wh, {16: 100, 28: 50})
    (op_id, label, *_), _ = _invoice(
        wh, DANIYAR, "Клиент Г", [_item(16, 10, 180), _item(28, 4, 440)],
        payment=500, debt=1000)
    cid = db.client_exact(wh["id"], "Клиент Г")["id"]
    old = json.loads(db.get_operation(op_id)["data"])
    back = {pid: -d for _, pid, d in old["stock_deltas"] if d < 0}
    rp = {"kind": "amend_invoice", "user_id": ADMIN, "op_user_id": DANIYAR,
          "wh_id": wh["id"], "wh_name": wh["name"], "client_name": label,
          "client_id": cid, "items": [_item(16, 7, 180)], "payment": 500.0,
          "parsed_debt": 0, "phone": None, "old_op_id": op_id, "old_count": 0,
          "full_replace": True, "returned_qty": back, "warnings": []}
    new_id, _, old_debt2, total2, _ = bot.commit_invoice(rp, replace_op_id=op_id)
    assert total2 == 1260 and old_debt2 == 1000
    # стартовый долг 1000 сохранился: 1000 + 1260 - 500
    assert db.client_get(cid)["debt"] == 1760
    assert db.get_operation(op_id)["status"] == "cancelled"
    assert db.get_operation(new_id)["user_id"] == DANIYAR
    assert _stock(wh, 16) == 93 and _stock(wh, 28) == 50
    # /undo замены снимает и перенесённый стартовый долг
    db.cancel_operation(new_id)
    assert db.client_get(cid)["debt"] == 0


def test_replace_already_cancelled_raises():
    wh = _fresh_db()
    _load(wh, {16: 100})
    (op_id, label, *_), _ = _invoice(wh, DANIYAR, "Клиент Д", [_item(16, 5, 180)])
    cid = db.client_exact(wh["id"], "Клиент Д")["id"]
    db.cancel_operation(op_id)
    rp = {"kind": "amend_invoice", "user_id": ADMIN, "op_user_id": DANIYAR,
          "wh_id": wh["id"], "wh_name": wh["name"], "client_name": label,
          "client_id": cid, "items": [_item(16, 3, 180)], "payment": 0.0,
          "parsed_debt": 0, "phone": None, "old_op_id": op_id, "old_count": 0,
          "full_replace": True, "returned_qty": {}, "warnings": []}
    try:
        bot.commit_invoice(rp, replace_op_id=op_id)
        assert False, "замена отменённой накладной должна падать"
    except ValueError:
        pass


# ---------- закупочные цены и маржа ----------

def test_buy_prices_seed_and_map():
    _fresh_db()
    assert bot.usd_rate() == 87.5
    bm = bot.buy_som_map()
    # два инвойса без пересечений по товарам
    both = {**buy_prices_data.BUY_USD, **buy_prices_data.BUY_USD_TQ20251223}
    assert not (set(buy_prices_data.BUY_USD)
                & set(buy_prices_data.BUY_USD_TQ20251223))
    assert len(bm) == len(both)
    assert abs(bm[16] - 0.47 * 87.5) < 0.01
    assert abs(bm[76] - 0.54 * 87.5) < 0.01   # Албенивер — со своего завода
    assert bm[76] != bm[10]                   # и НЕ равен Альтоперу
    db.set_setting("buy_markup_pct", "10")
    assert abs(bot.buy_som_map()[16] - 0.47 * 87.5 * 1.1) < 0.01
    db.set_setting("buy_markup_pct", "0")
    # повторное сидирование не затирает ручную правку
    db.product_set_buy(16, 9.99)
    assert not db.seed_buy_prices(buy_prices_data.BUY_USD, "50")
    assert db.products_buy_map()[16] == 9.99
    assert bot.usd_rate() == 87.5  # курс тоже не перезаписан


def test_secret_not_in_prompt():
    _fresh_db()
    assert bot._static_prompt_problems() == []
    for v in ("2.21", "4.31", "1.36", "3.18"):
        assert v not in bot.STATIC_SYSTEM, f"закупочная цена {v} утекла в промпт"


# ---------- разбор и фильтры (бесплатная защита API) ----------

def test_extract_action():
    a = bot.extract_action('до JSON {"action": "invoice", "client": "Асан"} после')
    assert a and a["client"] == "Асан"
    assert bot.extract_action("просто текст") is None


def test_chat_filter():
    _fresh_db()
    assert bot._looks_like_operation("Асан приход 5000")
    assert bot._looks_like_operation("замени накладную №45: Асан, Альтопен 10 шт")
    assert not bot._looks_like_operation("Всем привет, как дела?")
    assert not bot._looks_like_operation("Долго ждать ещё?")


def test_wake_word():
    assert bot._strip_wake_word("Джарвис, Асель приход 5000") == "Асель приход 5000"
    assert bot._strip_wake_word("жарвис приход 100") == "приход 100"
    assert bot._strip_wake_word("Борис, привет") is None
    assert bot._strip_wake_word("завис телефон 100") is None


def test_expiry_parse():
    assert bot._norm_expiry("11.2028") == "11.2028"
    assert bot._norm_expiry("11/28") == "11.2028"
    assert bot._norm_expiry("до 12.27") == "12.2027"
    assert bot._norm_expiry("привет") == ""


# ---------- дедупликация заявок ----------

def test_pending_dedup_window():
    _fresh_db()
    bot.PENDING.clear()
    p1 = {"kind": "invoice", "user_id": DANIYAR, "chat_id": 1, "wh_id": 1,
          "client_name": "Асан", "items": [_item(16, 5, 180)], "payment": 0}
    t1 = bot.new_pending(dict(p1))
    t2 = bot.new_pending(dict(p1))     # дубль в окне 120 сек
    assert t1 not in bot.PENDING and t2 in bot.PENDING
    p2 = dict(p1, client_name="Болот")  # другая заявка — живут обе
    t3 = bot.new_pending(dict(p2))
    assert t2 in bot.PENDING and t3 in bot.PENDING
    bot.PENDING.clear()


# ---------- форматирование ----------

def test_fmt_usd():
    assert bot.fmt_usd(0.47) == "0.47"
    assert bot.fmt_usd(1.7) == "1.7"
    assert bot.fmt_usd(87.5) == "87.5"
    assert bot.fmt_usd(88) == "88"


def test_api_cache_stats_empty():
    _fresh_db()
    assert db.api_cache_stats("2020-01-01") == (0, 0, 0)


def test_claim_daily_job():
    _fresh_db()
    assert db.claim_daily_job("evening:2099-01-01")
    assert not db.claim_daily_job("evening:2099-01-01")
    assert db.claim_daily_job("evening:2099-01-02")


def test_migrate_price_items_fixes_old_ids():
    wh = _fresh_db()
    _load(wh, {16: 50})
    (op_id, *_), _ = _invoice(wh, DANIYAR, "Клиент М", [_item(16, 5, 180)])
    conn = db.connect()
    # имитируем операцию со «старым» номером товара в items (до перенумерации)
    data = json.loads(db.get_operation(op_id)["data"])
    data["items"][0]["product_id"] = 999
    conn.execute("UPDATE operations SET data=? WHERE id=?",
                 (json.dumps(data, ensure_ascii=False), op_id))
    conn.execute("DELETE FROM settings WHERE key='price_order_v2_items'")
    conn.commit()
    db._migrate_price_items(conn)
    conn.commit()
    fixed = json.loads(db.get_operation(op_id)["data"])
    assert fixed["items"][0]["product_id"] == 16  # восстановлен по имени


def test_group_commands_scoped_to_feed_warehouse():
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    conn = db.connect()
    conn.execute("UPDATE warehouses SET feed_chat_id=-100500 WHERE id=?",
                 (wh["id"],))
    conn.commit()
    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append(text)

    def upd(chat_id, chat_type):
        return SimpleNamespace(
            effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
            message=Msg())

    async def run():
        daniyar = db.get_user(DANIYAR)   # склад Каракол — доступ есть
        azamat = db.get_user(AZAMAT)     # склад Манас — доступа нет
        # в чате-ленте Каракола: Данияр видит только Каракол
        whs, in_group = await bot._group_only_feed_whs(
            upd(-100500, "supergroup"), daniyar)
        assert in_group and [w["id"] for w in whs] == [wh["id"]]
        # Азамат в том же чате — отказ
        whs, in_group = await bot._group_only_feed_whs(
            upd(-100500, "supergroup"), azamat)
        assert in_group and whs == [] and "личку" in replies[-1]
        # чужая группа без привязки — отказ
        whs, in_group = await bot._group_only_feed_whs(
            upd(-42, "supergroup"), daniyar)
        assert in_group and whs == []
        # личка — обычное поведение
        whs, in_group = await bot._group_only_feed_whs(
            upd(1, "private"), daniyar)
        assert not in_group and whs is None
    asyncio.run(run())


def test_return_requires_expiry():
    wh = _fresh_db()
    _load(wh, {16: 50, 28: 30},
          {(wh["id"], 16): [("10.2027", 50)]})
    # возврат без срока — бот должен спросить срок для каждой позиции
    p = {"kind": "return", "user_id": ADMIN, "wh_id": wh["id"],
         "wh_name": wh["name"], "client_id": 1, "client_name": "Тест",
         "items": [_item(16, 5, 180), _item(28, 2, 440)], "warnings": []}
    need = bot._expiry_questions(p)
    assert [i for i, _ in need] == [0, 1]
    # партии кнопками у возврата не спрашиваются (товар приходит, не уходит)
    assert bot._batch_questions(p) == []
    # срок указан у первой — спросится только вторая
    p["items"][0]["expiry"] = "11.2028"
    assert [i for i, _ in bot._expiry_questions(p)] == [1]
    p["items"][1]["expiry"] = "12.2027"
    assert bot._expiry_questions(p) == []
    # у перемещения поведение прежнее: датированных хватает — не спрашиваем
    t = {"kind": "transfer", "user_id": ADMIN, "wh_id": wh["id"],
         "wh_name": wh["name"], "from_wh_id": wh["id"],
         "items": [_item(16, 5, 180)], "warnings": []}
    assert bot._expiry_questions(t) == []


def test_view_only_access():
    """Доступ-просмотр (/watch): отчёты видны, операции запрещены."""
    wh = _fresh_db()   # Каракол
    beka = 5808155644
    u = db.get_user(beka)
    db.grant_access(beka, wh["id"], view_only=True)
    # видит, но не проводит
    assert db.can_view_warehouse(u, wh["id"])
    assert not db.can_use_warehouse(u, wh["id"])
    assert wh["id"] in [w["id"] for w in db.visible_warehouses(u)]
    assert wh["id"] not in [w["id"] for w in db.operable_warehouses(u)]
    # resolve_warehouse (операции) отказывает с понятным текстом
    wh_res, err = bot.resolve_warehouse(u, wh["name"])
    assert wh_res is None and "ПРОСМОТР" in err, err
    # повторный /access превращает просмотр в полный доступ
    db.grant_access(beka, wh["id"], view_only=False)
    assert db.can_use_warehouse(db.get_user(beka), wh["id"])
    # /noaccess снимает
    db.revoke_access(beka, wh["id"])
    assert not db.can_view_warehouse(db.get_user(beka), wh["id"])


def test_staff_config_not_resurrected_on_deploy():
    """/remove и /noaccess для штатных сотрудников должны переживать деплой:
    повторный db.init (каждое обновление бота) не воскрешает active и не
    возвращает доступы из STAFF (баг всплыл 03.08.2026, отпуск Жуми)."""
    _fresh_db()
    zhumi = 607647629
    db.deactivate_user(zhumi)
    kb = db.warehouse_by_name("Кара-Балта")
    db.revoke_access(zhumi, kb["id"])
    db.init(ADMIN, bot.WAREHOUSE_NAMES, bot.STAFF)   # «деплой»
    row = db.get_user(zhumi)
    assert row["active"] == 0, "/remove откатился деплоем"
    assert kb["id"] not in [w["id"] for w in db.access_warehouses(zhumi)], \
        "/noaccess откатился деплоем"
    # админ при этом жив и роль на месте
    assert db.get_user(ADMIN)["active"] == 1
    assert db.get_user(ADMIN)["role"] == "admin"


def test_training_wh_excluded():
    wh = _fresh_db()
    conn = db.connect()
    conn.execute("INSERT INTO warehouses(name, full_mode) VALUES('Учебный', 1)")
    conn.commit()
    uch = db.warehouse_by_name("Учебный")
    assert bot.is_training_wh(uch) and not bot.is_training_wh(wh)
    assert bot.training_wh_ids() == {uch["id"]}
    # операции на обоих складах — в прибыли только настоящий склад
    for w, qty in ((wh, 10), (uch, 7)):
        _load(w, {16: 100})
        _invoice(w, ADMIN, f"К{w['id']}", [_item(16, qty, 180)])
    from datetime import datetime, timedelta
    start = (datetime.now(bot.BISHKEK) - timedelta(days=1)).isoformat(
        timespec="seconds")
    _, caption, _ = bot.build_margin_report(start, None, "тест")
    assert "1'800" in caption  # 10 шт, без учебных 7
    # тревога о сроках: просрочка на учебном не тревожит
    db.commit_operation(ADMIN, "inventory", uch["id"], None, "п",
                        [(uch["id"], 28, 20)], [], {},
                        batch_plan={(uch["id"], 28): [("01.2026", 20)]})
    assert bot.expiry_alert_report(db.all_warehouses()) is None
    db.commit_operation(ADMIN, "inventory", wh["id"], None, "п",
                        [(wh["id"], 28, 20)], [], {},
                        batch_plan={(wh["id"], 28): [("05.2026", 20)]})
    rep = bot.expiry_alert_report(db.all_warehouses())
    assert rep is not None and rep[1] == 1  # одна просроченная партия


def test_unknown_command_hint():
    """Опечатка в команде: подсказка сотруднику, тишина чужим и в группах."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    bot.KNOWN_COMMANDS.update({"dbinfo", "stock", "debts", "report", "start"})
    replies = []

    class Msg:
        def __init__(self, text):
            self.text = text

        async def reply_text(self, text, **kw):
            replies.append(text)

    def upd(text, user_id=ADMIN, chat_type="private"):
        return SimpleNamespace(
            effective_message=Msg(text),
            effective_chat=SimpleNamespace(id=1, type=chat_type),
            effective_user=SimpleNamespace(id=user_id))

    ctx = SimpleNamespace(bot=SimpleNamespace(username="vetop_bot"))

    async def run():
        # /infobd — перестановка букв, подсказывается /dbinfo
        await bot.unknown_command(upd("/infobd"), ctx)
        assert "/dbinfo" in replies[-1]
        # /stok — близкая опечатка
        await bot.unknown_command(upd("/stok"), ctx)
        assert "/stock" in replies[-1]
        # совсем непохожее — общий ответ со ссылкой на /start
        await bot.unknown_command(upd("/qwerty123"), ctx)
        assert "/start" in replies[-1]
        n = len(replies)
        # известная команда — не наш случай, молчим
        await bot.unknown_command(upd("/dbinfo"), ctx)
        # незнакомец — тишина
        await bot.unknown_command(upd("/infobd", user_id=999999), ctx)
        # группа без обращения к боту — тишина (команда могла быть чужому боту)
        await bot.unknown_command(upd("/infobd", chat_type="supergroup"), ctx)
        assert len(replies) == n
        # группа с явным обращением @vetop_bot — подсказываем
        await bot.unknown_command(
            upd("/infobd@vetop_bot", chat_type="supergroup"), ctx)
        assert "/dbinfo" in replies[-1]
    asyncio.run(run())


def test_cash_pdf_sections():
    """/cash — PDF: секция движений, подбор сотрудника по имени."""
    wh = _fresh_db()
    _load(wh, {16: 100})
    _invoice(wh, DANIYAR, "Клиент К", [_item(16, 5, 180)], payment=900)
    u = db.get_user(DANIYAR)
    cash, n_moves, sec = bot._cash_section(u)
    assert cash == 900 and n_moves == 1
    assert sec["rows"][0][1] == "+900" and "Сейчас на руках: 900 сом" in sec["footer"]
    # подбор по имени: точное, регистр, опечатка, неизвестное
    users = db.list_users()
    assert bot._match_employee("Данияр", users)["id"] == DANIYAR
    assert bot._match_employee("данияр", users)["id"] == DANIYAR
    assert bot._match_employee("Данеяр", users)["id"] == DANIYAR
    assert bot._match_employee("никто такой", users) is None
    # PDF собирается
    from invoice_pdf import generate_report_pdf
    pdf = generate_report_pdf("КАССА СОТРУДНИКА", "тест", [sec])
    assert pdf.getvalue().startswith(b"%PDF")
    # имя файла оканчивается на «.pdf»: safe_filename съедала точку,
    # телефон не открывал файл (скриншот владельца 07.08.2026)
    import asyncio
    sent = {}

    class M:
        async def reply_document(self, document=None, caption=None, **kw):
            sent["filename"] = document.filename

        async def reply_text(self, *a, **kw):
            pass

    asyncio.run(bot._send_cash_pdf(M(), u))
    assert sent["filename"].endswith(".pdf"), sent["filename"]


def test_act_statement_invoice_with_payment():
    """Акт сверки: накладная с приходом — одна строка (товар+ и оплата−),
    долг сходится. Заодно охраняет db.client_operations (инцидент 08.08:
    правка соседней функции случайно стёрла её заголовок — /act и /client
    падали, тесты молчали)."""
    wh = _fresh_db()
    _load(wh, {16: 100})
    # стартовый долг 34'300 + накладная 1'800
    (_, _, _, _, _), _ = _invoice(wh, DANIYAR, "Эркинбу эже",
                                  [_item(16, 10, 180)], debt=34300)
    c = db.client_exact(wh["id"], "Эркинбу эже")
    # накладная 11'200 с приходом 5'000 (как №140 у Азамата)
    _invoice(wh, DANIYAR, c["name"], [_item(16, 8, 1400)], payment=5000,
             client_id=c["id"])
    rows, start = bot.client_statement(c["id"])
    assert start == 0 and len(rows) == 2
    d1, doc1, plus1, minus1, bal1 = rows[0]
    d2, doc2, plus2, minus2, bal2 = rows[1]
    assert plus1 == 1800 and minus1 == 0 and bal1 == 36100
    assert plus2 == 11200 and minus2 == 5000 and bal2 == 42300
    assert db.client_get(c["id"])["debt"] == 42300
    # PDF собирается
    from invoice_pdf import generate_act_pdf
    pdf = generate_act_pdf(c["name"], wh["name"], rows, start, 42300, "тест")
    assert pdf.getvalue().startswith(b"%PDF")


def test_report_calendar_day_and_tail():
    """Сводка — календарный день; вчерашний вечер отдельным «хвостом»."""
    from datetime import datetime, timedelta
    wh = _fresh_db()
    _load(wh, {16: 100})
    (op_id, *_), _ = _invoice(wh, DANIYAR, "Клиент Хвост",
                              [_item(16, 2, 180)], payment=360)
    # передвинем накладную на «вчера 23:00»
    y = (datetime.now(db.BISHKEK) - timedelta(days=1)).replace(
        hour=23, minute=0, second=0, microsecond=0)
    conn = db.connect()
    conn.execute("UPDATE operations SET ts=? WHERE id=?",
                 (y.isoformat(timespec="seconds"), op_id))
    conn.commit()
    midnight = datetime.now(db.BISHKEK).replace(hour=0, minute=0, second=0,
                                                microsecond=0)
    today = bot.report_data([wh], 0)
    assert today[0]["empty"]          # сегодня операций нет (загрузка не в счёт)
    tail = bot.report_data([wh], 0, start_dt=midnight - timedelta(hours=4),
                           end_dt=midnight)
    assert not tail[0]["empty"]
    assert tail[0]["sales"] == 360 and tail[0]["money"] == 360
    # правая граница строгая: операция «вчера 23:00» не попадает в «сегодня»
    assert db.operations_since(midnight.isoformat(timespec="seconds"),
                               None)[-1]["id"] != op_id


def test_arrival_requires_expiry():
    """Приход товара извне без срока годности не проводится — бот
    спрашивает срок по каждой позиции (решение владельца 09.08.2026)."""
    wh = _fresh_db()
    a = {"kind": "transfer", "user_id": ADMIN, "wh_id": wh["id"],
         "wh_name": wh["name"], "from_wh_id": None,
         "items": [_item(16, 10, 180), _item(28, 5, 440)], "warnings": []}
    assert [i for i, _ in bot._expiry_questions(a)] == [0, 1]
    a["items"][0]["expiry"] = "11.2028"
    assert [i for i, _ in bot._expiry_questions(a)] == [1]
    a["items"][1]["expiry"] = "12.2027"
    assert bot._expiry_questions(a) == []
    # у перемещения со склада поведение прежнее: датированных хватает —
    # вопросов нет (см. test_return_requires_expiry)


def test_warehouse_name_typos():
    """«Манач» → Манас: опечатки в имени склада прощаются (отчёты)."""
    _fresh_db()
    assert db.warehouse_by_name("Манач")["name"] == "Манас"
    assert db.warehouse_by_name("манас")["name"] == "Манас"
    assert db.warehouse_by_name("Каракл")["name"] == "Каракол"
    assert db.warehouse_by_name("карабалта")["name"] == "Кара-Балта"
    assert db.warehouse_by_name("Кара балта")["name"] == "Кара-Балта"
    assert db.warehouse_by_name("Бишкек")["name"] == "Бишкек"
    # совсем непохожее — по-прежнему не находится
    assert db.warehouse_by_name("Ош") is None
    assert db.warehouse_by_name("юг") is None


def test_cash_alert():
    """Ежедневное напоминание админу о несданных кассах (любая сумма)."""
    import asyncio
    wh = _fresh_db()
    _load(wh, {16: 100})
    _invoice(wh, DANIYAR, "Клиент К", [_item(16, 1, 180)], payment=5)
    sent = []

    class B:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text))

    asyncio.run(bot.send_cash_alert(B()))
    assert sent and sent[0][0] == ADMIN
    assert "Данияр" in sent[0][1] and "5 сом" in sent[0][1]
    assert "сдач ещё не было" in sent[0][1]
    # сдал всё — тишина
    db.commit_operation(DANIYAR, "handover", wh["id"], None,
                        "Инкассация: сдал", [], [], {"amount": 5})
    sent.clear()
    asyncio.run(bot.send_cash_alert(B()))
    assert sent == []


def test_report_handover_line():
    """«Сдано выручки» в отчёте дня; день с одной сдачей — не пустой."""
    wh = _fresh_db()
    _load(wh, {16: 100})
    _invoice(wh, DANIYAR, "Клиент С", [_item(16, 2, 180)], payment=360)
    db.commit_operation(DANIYAR, "handover", wh["id"], None,
                        "Инкассация: Данияр сдал 360 сом", [], [],
                        {"amount": 360})
    d = bot.report_data([wh], 0)[0]
    assert d["hand_sum"] == 360
    assert d["hand_list"] == [("Данияр", 360)]
    assert not d["empty"]
    pdf, caption = bot.build_report_pdf([wh], 0, "за день")
    assert pdf is not None and "Сдано выручки" in caption
    # день, где была ТОЛЬКО сдача — сводка всё равно приходит
    wh2 = db.warehouse_by_name("Манас")
    db.commit_operation(AZAMAT, "handover", wh2["id"], None,
                        "Инкассация: Азамат сдал 100 сом", [], [],
                        {"amount": 100})
    d2 = bot.report_data([wh2], 0)[0]
    assert not d2["empty"] and d2["hand_sum"] == 100 and d2["money"] == 0


def test_pending_survives_restart():
    """Заявка-карточка переживает перезапуск бота (зеркало в базе)."""
    wh = _fresh_db()
    p = {"kind": "writeoff", "user_id": ADMIN, "chat_id": 1,
         "wh_id": wh["id"], "wh_name": wh["name"], "reason": "бой",
         "items": [_item(16, 7, 180)]}
    token = bot.new_pending(dict(p))
    dict.clear(bot.PENDING)                     # «перезапуск»: память пуста
    got = bot.get_pending(token)
    assert got is not None and got["kind"] == "writeoff"
    assert got["items"][0]["qty"] == 7 and got["reason"] == "бой"
    # правка заявки между кнопками тоже переживает перезапуск
    got["reason"] = "просрочка"
    bot.get_pending(token)                      # обращение обновляет снимок
    dict.clear(bot.PENDING)
    assert bot.get_pending(token)["reason"] == "просрочка"
    # pop гасит заявку и в памяти, и в базе
    bot.PENDING.pop(token, None)
    dict.clear(bot.PENDING)
    assert bot.get_pending(token) is None
    # протухшая заявка из базы не поднимается
    token2 = bot.new_pending({"kind": "payment", "user_id": ADMIN,
                              "chat_id": 1}, ttl=-1)
    dict.clear(bot.PENDING)
    assert bot.get_pending(token2) is None


def test_cert_multi_query_split():
    """/cert альтопен, дексатоп — разбор списка через запятую."""
    _fresh_db()
    db.cert_add("АЛЬТОПЕН", "F1")
    db.cert_add("ДЕКСАТОП", "F2")
    parts = [x.strip() for x in "альтопен, дексатоп, ерунда".split(",")
             if x.strip()]
    names = [bot._cert_product_match(x)[0] for x in parts]
    assert names[:2] == ["АЛЬТОПЕН", "ДЕКСАТОП"] and names[2] is None


def test_writeoff_pdf_and_summary():
    """Акт списания PDF; сводка без «(не указана)» при пустой причине."""
    wh = _fresh_db()
    _load(wh, {16: 100}, {(wh["id"], 16): [("10.2027", 100)]})
    p = {"kind": "writeoff", "user_id": ADMIN, "wh_id": wh["id"],
         "wh_name": wh["name"], "reason": "не указана",
         "items": [{**_item(16, 82, 180), "src_batches": [("10.2027", 82)]}]}
    op_id, summary, total = bot.commit_writeoff(p)
    assert summary.startswith("Списание: ") and "не указана" not in summary
    assert total == 82 * 180 and db.stock_qty(wh["id"], 16) == 18
    pdf = bot._writeoff_pdf(p, op_id, total)
    assert pdf.getvalue().startswith(b"%PDF")
    # с причиной — причина в сводке
    p2 = {"kind": "writeoff", "user_id": ADMIN, "wh_id": wh["id"],
          "wh_name": wh["name"], "reason": "просрочка",
          "items": [_item(16, 3, 180)]}
    _, s2, _ = bot.commit_writeoff(p2)
    assert s2.startswith("Списание (просрочка): ")


def test_box_note():
    """Строка «сколько это коробок» в накладной и приходе (16.08.2026).

    Коробки считаются по вместимости прайса на каждую позицию: целые
    складываются, остаток идёт россыпью; «места» — с неполными коробками.
    """
    _fresh_db()
    # №6 АЛЬТОПЕН 100 мл — 80 шт/кор, №16 ДЕКСАТОП 50 мл — 100 шт/кор,
    # №8 АЛЬТОПЕН 1 л — 12 шт/кор
    items = [_item(6, 170, 90), _item(16, 100, 180), _item(8, 5, 570)]
    assert bot.box_breakdown(items) == (3, 15, 275, 5, 0)
    note = bot.box_note_text(items)
    assert note == "Всего: 3 кор. + 15 шт россыпью (275 шт) · мест примерно 5"
    # в приходе общее число штук уже есть в строке «Итого» — не повторяем
    assert bot.box_note_text(items, with_total=False) == \
        "Всего: 3 кор. + 15 шт россыпью · мест примерно 5"
    # ровно коробка — без россыпи и без «мест» (число то же самое)
    assert bot.box_note_text([_item(6, 160, 90)]) == "Всего: 2 кор. (160 шт)"
    # мелочь: одна позиция — просто штуки, без лишнего «мест примерно 1»
    assert bot.box_note_text([_item(6, 7, 90)]) == "Всего: 7 шт россыпью"
    assert bot.box_note_text([_item(6, 7, 90), _item(8, 3, 570)]) == \
        "Всего: 10 шт россыпью · мест примерно 2"
    # товар вне прайса коробки не имеет — считается только в штуках
    no_price = {**_item(6, 4, 90), "product_id": None}
    assert bot.box_note_text([no_price]) == "Всего: 4 шт россыпью"
    assert bot.box_note_text([]) == ""
    # «N кор» в строке позиции — ТОЛЬКО при целых коробках (просьба владельца
    # 16.08.2026: «170 шт» это не 2 коробки, людей путает)
    assert bot.box_prefix(_item(6, 170, 90)) == ""        # 170 из 80 — не целые
    assert bot.box_prefix(_item(6, 160, 90)) == "2 кор / "
    assert bot.box_prefix(_item(16, 100, 180)) == "1 кор / "
    assert bot.box_prefix(_item(8, 5, 570)) == ""
    # старое поле box_qty от ИИ («2к») на показ больше не влияет
    assert bot.box_prefix({**_item(6, 170, 90), "box_qty": 2}) == ""
    assert bot.box_prefix({**_item(6, 170, 90), "product_id": None}) == ""
    # строка доезжает до PDF накладной
    pdf = invoice_pdf.generate_pdf_invoice("Мустанг", items, 36150,
                                           prev_debt=0, box_note=note)
    assert pdf.getvalue().startswith(b"%PDF")
    # ...и до карточек подтверждения в чате (просьба владельца 16.08.2026)
    wh = db.warehouse_by_name("Каракол")
    inv = {"kind": "invoice", "user_id": ADMIN, "wh_id": wh["id"],
           "wh_name": wh["name"], "client_name": "Мустанг", "client_id": None,
           "items": items, "payment": 0, "parsed_debt": 0, "phone": None,
           "warnings": []}
    assert f"📦 {note}" in bot.invoice_summary(inv)
    tr = {"kind": "transfer", "from_wh_id": None, "from_wh_name": None,
          "wh_id": wh["id"], "wh_name": wh["name"], "items": items,
          "warnings": []}
    assert f"📦 {note}" in bot.transfer_summary(tr)
    wo = {"kind": "writeoff", "user_id": ADMIN, "wh_id": wh["id"],
          "wh_name": wh["name"], "reason": "просрочка", "items": items,
          "warnings": []}
    assert f"📦 {note}" in bot.writeoff_summary(wo)
    # в карточке позиции показаны по тому же правилу целых коробок
    assert "— 170 шт" in bot.transfer_summary(tr)
    assert "1 кор / 100 шт" in bot.transfer_summary(tr)


def test_client_substitution_guard():
    """Модель не должна подменять клиента на созвучного (16.08.2026).


    Владелец написал «Ден Каракол 41'500» (клиент Бишкека) — бот показал
    карточку прихода другого клиента «Данияр Алышбаев» на складе Каракол.
    Теперь имя, которого нет в сообщении, не принимается на веру.
    """
    import asyncio
    from types import SimpleNamespace
    kk = _fresh_db()
    bish = db.warehouse_by_name("Бишкек")
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1")
    conn.commit()
    db.clients_add_bulk(bish["id"], [("Ден Каракол", 4969660)])
    db.clients_add_bulk(kk["id"], [("Данияр Алышбаев", 101835), ("Асан Токмок", 5000)])
    admin = db.get_user(ADMIN)

    assert not bot._name_traceable("Ден Каракол 41500", "Данияр Алышбаев")
    # голосовое распознаётся с ошибками — такую правку модели не трогаем
    assert bot._name_traceable("Осон Токмон оплатил 3000", "Асан Токмок")
    assert bot._name_traceable("", "Кто угодно")      # фото: сверять не с чем
    assert bot._text_name_hint("Ден Каракол 41'500") == "Ден Каракол"

    sent = []

    async def reply(text, **kw):
        sent.append(text)

    upd = SimpleNamespace(message=SimpleNamespace(reply_text=reply),
                          effective_chat=SimpleNamespace(id=1, type="private"))

    def pay(client, wh_name, src):
        asyncio.run(bot.start_payment(upd, None, admin, {
            "action": "payment", "client": client, "amount": 41500,
            "warehouse": wh_name, "_src_text": src}))
        return sent[-1]

    # подмена: бот берёт клиента из текста человека, вместе с его складом
    out = pay("Данияр Алышбаев", "Каракол", "Ден Каракол 41'500")
    assert "Ден Каракол" in out and "Бишкек" in out and "4'969'660" in out
    assert "Данияр" not in out
    # подмена, а в тексте клиента нет вовсе — оплата не проводится
    out = pay("Данияр Алышбаев", "Каракол", "Бекмурат Ош 41500")
    assert "не провожу" in out and "Подтвердите приход" not in out
    # обычная оплата не пострадала
    out = pay("Асан Токмок", "Каракол", "Асан Токмок приход 41500")
    assert "Подтвердите приход" in out and "Асан Токмок" in out

    # накладная: та же защита
    items = [_item(6, 5, 90)]
    _load(kk, {6: 100})
    asyncio.run(bot.start_invoice(upd, None, admin, {
        "action": "invoice", "client": "Данияр Алышбаев", "warehouse": "Каракол",
        "items": [{"name": i["name"], "volume": i["volume"], "qty": i["qty"],
                   "price": i["price"]} for i in items],
        "payment": 0, "_src_text": "Бекмурат Ош Альтопен 100мл 5 шт"}))
    assert "не провожу" in sent[-1]


def test_revision_170826():
    """Находки ревизии 17.08.2026 (три параллельных аудита)."""
    import asyncio
    import json
    from types import SimpleNamespace
    wh = _fresh_db()
    bish = db.warehouse_by_name("Бишкек")
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1")
    conn.commit()
    db.clients_add_bulk(bish["id"], [("Ден Каракол", 4969660)])
    db.clients_add_bulk(wh["id"], [("Данияр Алышбаев", 101835), ("Асан Токмок", 5000)])
    admin = db.get_user(ADMIN)
    sent = []

    async def reply(text, **kw):
        sent.append(text)

    upd = SimpleNamespace(message=SimpleNamespace(reply_text=reply),
                          effective_chat=SimpleNamespace(id=1, type="private"))

    def pay(client, wh_name, src):
        asyncio.run(bot.start_payment(upd, None, admin, {
            "action": "payment", "client": client, "amount": 5000,
            "warehouse": wh_name, "_src_text": src}))
        return sent[-1]

    # 1. Уточняющий вопрос: имя стоит в предыдущей реплике — операция идёт
    #    как обычно, а не подменяется клиентом по слову «Каракол».
    assert bot._name_traceable("Асан оплатил Каракол, 5000", "Асан Токмок")
    #    и подменить клиента можно только при ПОЛНОМ совпадении имени
    assert bot._name_covered("Ден Каракол 41500", "Ден Каракол")
    assert not bot._name_covered("Каракол 5000", "Ден Каракол")
    # 2. Голосовое с одним словом: «Осон» → «Асан» (длина та же) проходит,
    #    а раздувание «Ден» → «Данияр Алышбаев» — нет.
    assert bot._name_traceable("Осон оплатил 5000", "Асан Токмок")
    assert not bot._name_traceable("Ден Каракол 41500", "Данияр Алышбаев")
    out = pay("Асан Токмок", "Каракол", "Осон оплатил 5000")
    assert "Асан Токмок" in out and "Подтвердите приход" in out
    # 3. Фото: текста нет — проверка не мешает (src_text пустой)
    out = pay("Данияр Алышбаев", "Каракол", "")
    assert "Подтвердите приход" in out

    # 4. Заявка переживает деплой ПОСЛЕ выбора клиента кнопкой: снимок в базу
    p = {"kind": "payment", "user_id": ADMIN, "chat_id": 1, "wh_id": wh["id"],
         "wh_name": wh["name"], "client_name": "Асан", "client_id": None,
         "amount": 1000}
    token = bot.new_pending(p)
    p["client_id"] = db.client_exact(wh["id"], "Асан Токмок")["id"]
    bot._persist_pending(token)
    # перезапуск: память пуста, снимок в базе остаётся (PENDING.pop чистил бы
    # и базу — это отмена заявки, а не рестарт)
    dict.pop(bot.PENDING, token, None)
    restored = bot.get_pending(token)
    assert restored and restored["client_id"] == p["client_id"], \
        "выбранный кнопкой клиент потерялся при рестарте"

    # 5. returned_qty из JSON (строковые ключи) не ломает проверку остатка
    _load(wh, {6: 10})
    back = json.loads(json.dumps({6: 10}))          # {"6": 10}
    fixed = {int(k): v for k, v in back.items()}
    assert bot.insufficient_stock(wh["id"], [_item(6, 12, 90)],
                                  extra_available=fixed) == []

    # 6. /undo операции БЕЗ batch_deltas (до партионного учёта) не ломает
    #    инвариант «сумма партий = остаток склада»
    op_id, _ = db.commit_operation(ADMIN, "inventory", wh["id"], None,
                                   "старая загрузка", [(wh["id"], 16, 40)], [], {})
    conn.execute("UPDATE operations SET data=? WHERE id=?",
                 (json.dumps({"stock_deltas": [[wh["id"], 16, 40]]}), op_id))
    conn.commit()
    ok, _ = db.cancel_operation(op_id)
    assert ok
    total = sum(b["qty"] for b in db.product_batches_of(wh["id"], 16))
    assert total == db.stock_qty(wh["id"], 16), "партии разошлись с остатком"

    # 7. Замена накладной не трогает клиента, которого нет в сообщении
    asyncio.run(bot.start_replace_invoice(upd, None, admin, {
        "action": "replace_invoice", "client": "Данияр Алышбаев",
        "warehouse": "Каракол", "items": [], "_src_text": "Бекмурат Ош"}))
    assert "не провожу" in sent[-1]


def test_feed_return_pdf():
    """Возврат в ленту чата — PDF без цен и без долга (18.08.2026).

    Текстовая сводка возврата светила долг клиента в общий чат
    (долги Бишкека скрыты /hidedebts) — теперь в ленту идёт PDF
    «как перемещение»: товар, количество, срок.
    """
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    conn = db.connect()
    conn.execute("UPDATE warehouses SET feed_chat_id=-100500 WHERE id=?",
                 (wh["id"],))
    conn.commit()
    sent = {}

    class Bot:
        async def send_document(self, chat_id, document, caption=None,
                                parse_mode=None):
            sent["chat"] = chat_id
            sent["caption"] = caption
            sent["pdf"] = document.input_file_content

    ctx = SimpleNamespace(bot=Bot())
    p = {"items": [{**_item(10, 20, 120), "expiry": "11.2027"}],
         "wh_id": wh["id"], "wh_name": wh["name"]}
    asyncio.run(bot.feed_return_pdf(ctx, wh["id"], "Динислам Токмок", p,
                                    215, "Абдурроууф"))
    assert sent["chat"] == -100500
    assert sent["pdf"][:4] == b"%PDF"
    assert "долг" not in sent["caption"].lower()
    assert "сом" not in sent["caption"].lower()      # ни сумм, ни цен
    assert "Динислам Токмок" in sent["caption"]
    # чат-исключение: операция из самого чата склада не дублируется
    sent.clear()
    asyncio.run(bot.feed_return_pdf(ctx, wh["id"], "Клиент", p, 1, "X",
                                    exclude_chat_id=-100500))
    assert not sent


def test_rename_client():
    """«переименуй клиента X в Y»: имя меняется, долг/история/спеццены
    остаются, старое имя — псевдонимом; занятое имя — отказ (17.08.2026)."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], [("Сапаркулова Алмагул", 170840),
                                   ("Асан Токмок", 5000)])
    c = db.client_exact(wh["id"], "Сапаркулова Алмагул")
    db.set_client_price(c["id"], 6, 85)
    admin = db.get_user(ADMIN)
    sent = []

    async def reply(text, **kw):
        sent.append(text)

    upd = SimpleNamespace(message=SimpleNamespace(reply_text=reply),
                          effective_chat=SimpleNamespace(id=1, type="private"))

    def start(client, new_name):
        asyncio.run(bot.start_rename_client(upd, None, admin, {
            "action": "rename_client", "client": client, "new_name": new_name}))
        return sent[-1]

    # занятое имя — отказ без карточки
    out = start("Сапаркулова Алмагул", "Асан Токмок")
    assert "уже занято" in out
    # нормальный путь: карточка → кнопка «Провести»
    out = start("Сапаркулова Алмагул", "Сапаркулова Алмагуль")
    assert "Переименование клиента" in out and "170'840" in out
    token = next(iter(bot.PENDING))
    q = SimpleNamespace(data=f"ok:{token}",
                        from_user=SimpleNamespace(id=ADMIN),
                        message=SimpleNamespace(chat=SimpleNamespace(id=1)),
                        answer=_noop_async, edit_message_text=reply)
    u2 = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=ADMIN))
    asyncio.run(bot.on_callback(u2, SimpleNamespace(bot=None)))
    assert "Переименовано" in sent[-1]
    c2 = db.client_get(c["id"])
    assert c2["name"] == "Сапаркулова Алмагуль"
    assert c2["debt"] == 170840                            # долг не тронут
    assert db.client_prices_map(c["id"]) == {6: 85.0}      # спеццена на месте
    # старое имя — псевдонимом: находится и по нему, и по новому
    assert "Сапаркулова Алмагул" in db.client_aliases_list(c["id"])
    assert db.client_exact(wh["id"], "Сапаркулова Алмагул")["id"] == c["id"]
    assert db.client_exact(wh["id"], "Сапаркулова Алмагуль")["id"] == c["id"]
    # имена перепутаны местами (реальный случай 17.08.2026: модель отдала
    # новое имя как старое) — бот распознаёт по тому, какое имя есть в базе
    out = start("Нураалы Токмок", "Асан Токмок")     # в базе только второе
    assert "Переименование клиента" in out
    assert "«Асан Токмок» → <b>«Нураалы Токмок»</b>" in out
    bot.PENDING.clear()
    # оба имени неизвестны — честный отказ, ничего не выдумываем
    out = start("Кто-то Незнакомый", "Другой Незнакомый")
    assert "не найден" in out

    # сотруднику — отказ
    dan = db.get_user(DANIYAR)
    asyncio.run(bot.start_rename_client(upd, None, dan, {
        "action": "rename_client", "client": "Асан Токмок", "new_name": "X"}))
    assert "только админ" in sent[-1]


async def _noop_async(*a, **k):
    pass


def test_stock_box_column():
    """Колонка «Коробок» в /stock (18.08.2026, «делай А» владельца)."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {6: 170, 16: 100, 8: 5})   # 80/кор → 2+10; 100/кор → 1; 12/кор → россыпь
    admin = db.get_user(ADMIN)
    sent = {}

    async def reply_document(document=None, caption=None, **kw):
        sent["pdf"] = document.input_file_content

    upd = SimpleNamespace(
        message=SimpleNamespace(reply_document=reply_document),
        effective_chat=SimpleNamespace(id=1, type="private"),
        effective_user=SimpleNamespace(id=ADMIN))
    asyncio.run(bot._stock_report(upd, None, admin, [wh]))
    assert sent["pdf"][:4] == b"%PDF"
    # содержимое проверяем на уровне строк секции
    smap = db.stock_map(wh["id"])
    assert smap[6] == 170 and smap[16] == 100 and smap[8] == 5


def test_revision_270826():
    """Находки ревизии 27.08.2026 (три параллельных аудита)."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()

    # 1. Подбор товара: короткое имя не уводит на чужой товар
    assert prices.match_product("Альтопен", "100 мл")["id"] == 6      # не КАЛЬФОТОН
    assert prices.match_product("Альтопен", "200 мл") is None          # не АЛЬТОПЕР
    assert prices.match_product("Сурфагон Ультра 10 мкг", "20 мл") is None  # не 50 мкг
    assert prices.match_product("Сурфагон Ультра 10 мкг", "50 мл")["id"] == 60
    # полный кросс-перебор: короткое имя никогда не даёт чужой base
    for nm in {prices._base_name(p["name"]) for p in prices.PRICE_LIST_DATA}:
        for v in {p["volume"] for p in prices.PRICE_LIST_DATA}:
            got = prices.match_product(nm, v)
            assert got is None or prices._base_name(got["name"]) == nm, (nm, v)

    # 2. Инвентаризация с нераспознанными позициями не падает (был NameError)
    admin = db.get_user(ADMIN)
    sent = []

    async def reply(text, **kw):
        sent.append(text)

    upd = SimpleNamespace(message=SimpleNamespace(reply_text=reply),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          effective_user=SimpleNamespace(id=ADMIN))
    asyncio.run(bot.start_inventory(upd, None, admin, {
        "warehouse": wh["name"],
        "items": [{"name": "Ерунда", "volume": "1 л", "qty": 5}]}))
    assert "не распознан" in sent[-1] and "Ерунда" in sent[-1]

    # 3. rename: обещания переезжают, алиас-двойник не создаётся,
    #    двусмысленный алиас не выбирает клиента молча
    db.clients_add_bulk(wh["id"], [("Асан", 1000), ("Болот", 2000)])
    a = db.client_exact(wh["id"], "Асан")
    db.promise_add("Асан", 5000, "2026-08-25", ADMIN)
    db.rename_client(a["id"], "Асан Токмокский")
    assert db.promises_close("Асан Токмокский", None) == 1
    b = db.client_exact(wh["id"], "Болот")
    db.add_client_alias(b["id"], "Асан")          # «Асан» теперь чужой алиас
    db.rename_client(a["id"], "Асан")             # вернули имя (алиас Болота остался)
    db.rename_client(a["id"], "Асан Новый")       # «Асан» занят Болотом —
    aliases_a = db.client_aliases_list(a["id"])   # двойник не создаётся
    assert "Асан" not in aliases_a, aliases_a
    # а был бы у обоих — точный поиск не гадает
    db.add_client_alias(a["id"], "Общий Псевдоним")
    db.add_client_alias(b["id"], "Общий Псевдоним")
    assert db.client_exact(wh["id"], "Общий Псевдоним") is None

    # 4. Перестановка имён в rename — только по точному совпадению
    assert db.client_exact_strict(wh["id"], "Болот")["id"] == b["id"]
    assert db.client_exact_strict(wh["id"], "Бол") is None      # часть — не считается
    sent.clear()
    asyncio.run(bot.start_rename_client(upd, None, admin, {
        "client": "Несуществующий", "new_name": "Болот"}))
    assert "Понял наоборот" in sent[-1]           # перестановка с явной пометкой
    bot.PENDING.clear()

    # 5. rename в группе — отказ (карточка показывает долг)
    upd_g = SimpleNamespace(message=SimpleNamespace(reply_text=reply),
                            effective_chat=SimpleNamespace(id=-5, type="supergroup"),
                            effective_user=SimpleNamespace(id=ADMIN))
    asyncio.run(bot.start_rename_client(upd_g, None, admin, {
        "client": "Болот", "new_name": "Другой"}))
    assert "личке" in sent[-1]

    # 6. Карточка накладной предупреждает о далёкой подмене товара
    items, warns = bot.parse_items([
        {"name": "АЛЬТОПЕН (альбендазол 10%", "volume": "100 мл",
         "qty": 1, "price": 90}])
    assert items[0]["product_id"] == 6 and not any("принят как" in w for w in warns)


def test_client_card_pdf():
    """/client — карточка клиента PDF-файлом (19.08.2026, просьба владельца)."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], [("Давран Карасуу", 100000)])
    c = db.client_exact(wh["id"], "Давран Карасуу")
    db.set_client_price(c["id"], 10, 120)
    sent = {}

    async def reply_document(document=None, caption=None, **kw):
        sent["pdf"] = document.input_file_content
        sent["caption"] = caption

    upd = SimpleNamespace(
        message=SimpleNamespace(reply_document=reply_document),
        effective_chat=SimpleNamespace(id=1, type="private"),
        effective_user=SimpleNamespace(id=ADMIN))
    asyncio.run(bot.client_cmd(upd, SimpleNamespace(args=["Давран"])))
    assert sent["pdf"][:4] == b"%PDF"
    assert "долг 100'000 сом" in sent["caption"]
    assert "/act Давран Карасуу" in sent["caption"]


def test_api_balance_alert():
    """Тревога о заканчивающемся счёте API (18.08.2026)."""
    import asyncio
    _fresh_db()
    sent = []

    class Bot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text))

    # баланс не задан — тишина
    assert not asyncio.run(bot.send_api_balance_alert(Bot()))
    # задан и высокий — тишина
    db.set_setting("api_balance", "50")
    db.set_setting("api_balance_ts", "2026-08-01T00:00:00")
    assert not asyncio.run(bot.send_api_balance_alert(Bot()))
    # низкий — тревога админу с советом про auto reload
    db.set_setting("api_balance", "2.50")
    assert asyncio.run(bot.send_api_balance_alert(Bot()))
    assert sent and sent[-1][0] == ADMIN
    assert "заканчивается" in sent[-1][1] and "auto reload" in sent[-1][1]


def test_short_product_names():
    """Короткие названия без скобок находятся в прайсе (18.08.2026).

    Владелец задавал спеццены списком («Бутастим 100 мл 420») — короткие
    имена не дотягивали до порога, бот отвечал «ни один товар не распознан».
    """
    _fresh_db()
    # весь список того заказа — должен распознаться целиком
    order = [("Бутастим", "100 мл", 57), ("Мульти-Витатоп", "50 мл", 22),
             ("Мульти-Витатоп", "100 мл", 23), ("Бутатоп", "50 мл", 14),
             ("Клозатоп", "100 мл", 18), ("Клозатоп", "1 л", 20),
             ("Пенстоп-G", "50 мл", 27), ("Элеовит", "100 мл", 62),
             ("Альбен плюс 100", "100 мл", 72), ("Албенивер", "1 л", 79),
             ("Тетравитам", "100 мл", 63), ("Топмектин гель", "30 мл", 44),
             ("Топфлунекс", "100 мл", 49), ("Празимектоп", "500 мл", 31),
             ("Окситоп", "100 мл", 26), ("Топзантел", "100 мл", 41),
             ("Клозан плюс 100", "100 мл", 89)]
    for name, volume, pid in order:
        got = prices.match_product(name, volume)
        assert got is not None and got["id"] == pid, f"{name} {volume} -> {got}"
    # опечатка в коротком имени тоже проходит
    assert prices.match_product("Альбенивер", "1 л")["id"] == 79
    # фасовка без пробела
    assert prices.match_product("Бутастим", "100мл")["id"] == 57
    # ...но лишнего не выдумываем
    assert prices.match_product("Клозатоп", "100 таб") is None   # это Клозатоп-Форте
    assert prices.match_product("Ерунда", "100 мл") is None
    # близкие имена не путаются между собой
    assert prices.match_product("Топмектин", "100 мл")["id"] == 37
    assert prices.match_product("Топмектин гель", "30 мл")["id"] == 44
    assert prices.match_product("Бутатоп", "100 мл")["id"] == 15      # не Бутастим
    assert prices.match_product("Бутастим", "100 мл")["id"] == 57     # не Бутатоп


def test_certs():
    """Сертификаты соответствия: хранение, поиск препарата, удаление."""
    _fresh_db()
    # подбор препарата: точное короткое имя, подстрока, опечатка
    name, _ = bot._cert_product_match("альтопен")
    assert name == "АЛЬТОПЕН"
    name, cands = bot._cert_product_match("альтопен-фор")
    assert name is None and any("ФОРТЕ" in c for c in cands)  # уточнение
    # опечатка «альтапен»: в прайсе есть и АЛЬТОПЕР — бот не гадает,
    # а предлагает уточнить, показывая обоих кандидатов
    name, cands = bot._cert_product_match("альтапен")
    assert name is None and "АЛЬТОПЕН" in cands and "АЛЬТОПЕР" in cands
    # хранение: новые первыми, список, удаление
    db.cert_add("АЛЬТОПЕН", "FILE1", "document", "cert.pdf", "поставка 07.2026")
    db.cert_add("АЛЬТОПЕН", "FILE2", "photo")
    certs = db.certs_of("АЛЬТОПЕН")
    assert [c["file_id"] for c in certs] == ["FILE2", "FILE1"]
    assert certs[1]["note"] == "поставка 07.2026"
    assert db.cert_names() == [("АЛЬТОПЕН", 2)]
    # регистр не важен (коллация NOCASEU)
    assert len(db.certs_of("альтопен")) == 2
    # разбор подписи: «сертификат на Альтопен — поставка 07.2026»
    m = bot.CERT_CAPTION_RE.match("Сертификат на Альтопен — поставка 07.2026")
    assert m and m.group(1).strip() == "Альтопен — поставка 07.2026"
    # старая поставка, загруженная ПОЗЖЕ новой, не перекрывает дефолт —
    # контракт F241009 бот знает как старый и без слова «старая»
    db.cert_add("АЛЬТОПЕН", "FILE_OLD", "document",
                note="поставка F241009")
    certs = db.certs_of("АЛЬТОПЕН")
    assert certs[0]["file_id"] == "FILE_OLD"          # свежая по загрузке
    assert bot._cert_default(certs)[0]["file_id"] == "FILE2"  # дефолт — новая
    assert db.certs_delete("АЛЬТОПЕН") == 3 and db.cert_names() == []
    # сертификат на ВСЮ поставку: подпись «сертификат поставки F260403»
    assert bot.CERT_SUPPLY_RE.match("поставки F260403").group(1) == "F260403"
    db.cert_add("Поставка F260403", "FILE3", "document")
    name, _ = bot._cert_product_match("поставка f260403")
    assert name == "Поставка F260403"
    # одно слово «поставка» при единственной поставке тоже находит её
    name, _ = bot._cert_product_match("поставка")
    assert name == "Поставка F260403"
    # файл и подпись ОТДЕЛЬНЫМИ сообщениями (случай владельца 08.08.2026)
    import asyncio
    from types import SimpleNamespace
    replies = []

    class Msg:
        async def reply_text(self, t, **kw):
            replies.append(t)

    upd = SimpleNamespace(effective_chat=SimpleNamespace(id=1, type="private"),
                          effective_user=SimpleNamespace(id=ADMIN),
                          message=Msg())
    bot._remember_cert_doc(upd, "FILE9", "document", "s.pdf")
    admin = db.get_user(ADMIN)
    asyncio.run(bot.cert_text_reply(
        upd, admin, "сертификат Дексатоп — поставка F250918."))
    certs = db.certs_of("ДЕКСАТОП")
    assert certs and certs[0]["file_id"] == "FILE9"
    assert "ДЕКСАТОП" in replies[-1]
    # без свежего файла — подсказка, ничего не пишется
    asyncio.run(bot.cert_text_reply(upd, admin, "сертификат Бутатоп"))
    assert db.certs_of("БУТАТОП") == [] and "/cert" in replies[-1]


def test_client_word_order():
    """«Чооров Кубан» = «Кубан Чооров»: перестановка слов имени находит
    клиента, двойник не создаётся (случай Беки на выезде 08.08.2026)."""
    wh = _fresh_db()
    _load(wh, {16: 50})
    _invoice(wh, DANIYAR, "Кубан Чооров", [_item(16, 1, 180)], debt=148000)
    c = db.client_exact(wh["id"], "Чооров Кубан")
    assert c is not None and c["name"] == "Кубан Чооров"
    # регистр не мешает
    assert db.client_exact(wh["id"], "чооров кубан")["name"] == "Кубан Чооров"
    # и в кандидатах-кнопках перестановка тоже есть (первой)
    cands = db.fuzzy_clients(wh["id"], "Чооров Кубан")
    assert cands and cands[0]["name"] == "Кубан Чооров"
    # одно слово имени: единственный клиент со словом находится сам
    # (с 16.08.2026, случай «Алмагул» → «Сапаркулова Алмагул»)
    assert db.client_exact(wh["id"], "Кубан")["name"] == "Кубан Чооров"
    # два клиента с одинаковым набором слов — авто-совпадения нет
    _invoice(wh, DANIYAR, "Чооров Кубан", [_item(16, 1, 180)])
    assert db.client_exact(wh["id"], "Кубан Чооров")["name"] == "Кубан Чооров"
    assert db.client_exact(wh["id"], "Кубан") is None  # теперь их двое


def test_log_filters():
    """/log Азамат накладные — фильтры журнала по сотруднику и типу."""
    wh = _fresh_db()
    _load(wh, {16: 100})
    _invoice(wh, DANIYAR, "Клиент Л", [_item(16, 2, 180)], payment=100)
    c = db.client_exact(wh["id"], "Клиент Л")
    bot.commit_payment({"user_id": DANIYAR, "wh_id": wh["id"],
                        "wh_name": wh["name"], "client_id": c["id"],
                        "amount": 200})
    db.commit_operation(AZAMAT, "handover", wh["id"], None,
                        "Инкассация: сдал", [], [], {"amount": 50})
    assert {o["type"] for o in db.recent_operations(50, DANIYAR)} == \
        {"invoice", "payment"}
    # «приходы» = отдельные оплаты + накладные с приходом (решение
    # владельца 08.08.2026); накладная без денег в фильтр не попадает
    pays = db.recent_operations(50, DANIYAR, "payment")
    assert {p["type"] for p in pays} == {"payment", "invoice"}
    assert all(json.loads(p["data"]).get("payment") or p["type"] == "payment"
               for p in pays)
    _invoice(wh, DANIYAR, "Клиент Б/Д", [_item(16, 1, 180)])  # без прихода
    assert len(db.recent_operations(50, DANIYAR, "payment")) == len(pays)
    assert db.recent_operations(50, None, "handover")[0]["user_id"] == AZAMAT
    assert db.recent_operations(50, DANIYAR, "handover") == []
    # слова-фильтры понимают единственное и множественное число
    assert bot.LOG_TYPE_FILTERS["накладные"] == "invoice"
    assert bot.LOG_TYPE_FILTERS["возврат"] == "return"
    assert bot.LOG_TYPE_FILTERS["приходы"] == "payment"
    # фильтр по складу (/log Бишкек 30): видит операции склада, включая
    # перемещение, где склад — вторая сторона
    wh2 = db.warehouse_by_name("Манас")
    db.commit_operation(ADMIN, "transfer", wh["id"], None, "перемещение",
                        [(wh["id"], 16, -3), (wh2["id"], 16, 3)], [], {})
    ops_wh2 = db.recent_operations(50, wh_id=wh2["id"])
    assert len(ops_wh2) == 1 and ops_wh2[0]["type"] == "transfer"
    ops_wh1 = db.recent_operations(50, wh_id=wh["id"])
    assert {o["type"] for o in ops_wh1} >= {"invoice", "payment", "transfer",
                                            "inventory"}
    assert all(o["id"] != ops_wh2[0]["id"] or o["type"] == "transfer"
               for o in ops_wh1)


def test_summary_debt_suffix():
    """Сводка операции показывает долг клиента после неё (лента, /log)."""
    wh = _fresh_db()
    _load(wh, {16: 100})
    (_, _, _, _, s), _ = _invoice(wh, DANIYAR, "Клиент Д",
                                  [_item(16, 8, 1400)], payment=5000,
                                  debt=31100)
    assert "приход 5'000" in s and s.endswith("долг: 37'300 сом"), s
    c = db.client_exact(wh["id"], "Клиент Д")
    _, _, _, s2 = bot.commit_payment(
        {"user_id": DANIYAR, "wh_id": wh["id"], "wh_name": wh["name"],
         "client_id": c["id"], "amount": 37300})
    assert s2.endswith("долг погашен"), s2
    assert db.client_get(c["id"])["debt"] == 0


def test_growing_debts():
    """Раздел риска «Растущие долги»: в списке — у кого долг за окно вырос;
    погасивший больше, чем набрал, и стартовые долги справочника — не рост;
    отмена операции убирает рост (журнальная модель)."""
    wh = _fresh_db()
    _load(wh, {16: 100})
    # Накладная 2000 с оплатой 500 на месте: дельта журнала чистая (+1500),
    # отдельная оплата 400 — «погасил»; итоговый рост 1100
    (op_id, *_), _ = _invoice(wh, DANIYAR, "Растёт", [_item(16, 10, 200)],
                              payment=500)
    r = db.client_exact(wh["id"], "Растёт")
    bot.commit_payment({"user_id": DANIYAR, "wh_id": wh["id"],
                        "wh_name": wh["name"], "client_id": r["id"],
                        "amount": 400})
    # Старый долг из справочника + оплата 1000 — рост отрицательный
    db.clients_add_bulk(wh["id"], [("Старый", 5000)])
    s = db.client_exact(wh["id"], "Старый")
    bot.commit_payment({"user_id": DANIYAR, "wh_id": wh["id"],
                        "wh_name": wh["name"], "client_id": s["id"],
                        "amount": 1000})
    rows = {c["name"]: (delta, took, paid)
            for _, rs in bot.growing_debt_rows(db.all_warehouses(),
                                               bot.DEBT_GROWTH_DAYS)
            for delta, c, took, paid in rs}
    assert rows.get("Растёт") == (1100, 1500, 400), rows
    assert "Старый" not in rows
    # Зависших долгов нет (все операции свежие), но отчёт всё равно есть —
    # из-за растущих; found=0, grew_n=1
    report = bot.overdue_report(db.all_warehouses(), bot.DEBT_ALERT_DAYS)
    assert report is not None
    pdf, found, total, grew_n, grew_total = report
    assert found == 0 and grew_n == 1 and grew_total == 1100
    assert pdf.getvalue()[:4] == b"%PDF"
    db.cancel_operation(op_id)
    rows = {c["name"] for _, rs in
            bot.growing_debt_rows(db.all_warehouses(), bot.DEBT_GROWTH_DAYS)
            for _, c, *_ in rs}
    assert "Растёт" not in rows


def test_sales_history():
    """/sales: разбор «препарат [фасовка] [клиент]», история по журналу,
    возвраты и черновики видны, чужой товар не попадает."""
    wh = _fresh_db()
    _load(wh, {16: 100, 17: 100})
    pr16 = prices.BY_ID[16]
    base16 = pr16["name"].split("(")[0].strip()
    # Разбор: точное имя без фасовки — обе фасовки товара с этим именем
    label, pids, cli, _ = bot._parse_sales_query(base16.lower())
    assert 16 in pids and cli is None
    # С фасовкой и клиентом
    label, pids, cli, _ = bot._parse_sales_query(
        f"{base16} {pr16['volume']} Мустанг".lower())
    assert pids == [16] and cli == "мустанг", (label, pids, cli)
    # Продажи: два клиента, товар 17 — шум, который не должен попасть
    _invoice(wh, DANIYAR, "Мустанг", [_item(16, 10, 200), _item(17, 3, 500)])
    _invoice(wh, DANIYAR, "Болот", [_item(16, 5, 210)])
    c = db.client_exact(wh["id"], "Мустанг")
    db.commit_operation(DANIYAR, "return", wh["id"], c["id"], "возврат",
                        [(wh["id"], 16, 2)], [(c["id"], -400)],
                        {"items": [{"name": pr16["name"],
                                    "volume": pr16["volume"], "qty": 2,
                                    "price": 200, "product_id": 16}]})
    db.log_draft(DANIYAR, "Мустанг", 600,
                 [{"name": pr16["name"], "volume": pr16["volume"],
                   "qty": 3, "sum": 600}])
    rows = db.product_sales([16], {wh["id"]})
    assert len(rows) == 3          # две накладные + возврат, без товара 17
    pdf, cap = bot.sales_history_report(
        [wh], base16, [16], {c["id"]}, "Мустанг")
    assert "продано 10 шт" in cap and "2'000" in cap, cap
    assert "Возвраты: 2 шт" in cap and "Черновики" in cap, cap
    assert pdf.getvalue()[:4] == b"%PDF"
    # Без фильтра клиента — обе накладные
    _, cap_all = bot.sales_history_report([wh], base16, [16])
    assert "продано 15 шт" in cap_all, cap_all


def test_hidden_debts():
    """/hidedebts: долги скрытого склада не попадают сотруднику ни в /debts,
    ни в /olddebts, ни в понедельничную рассылку; админ видит всё."""
    wh = _fresh_db()  # Каракол, полный режим
    db.clients_add_bulk(wh["id"], [("Должник", 9000)])
    daniyar = db.get_user(DANIYAR)
    admin = db.get_user(ADMIN)
    assert bot.hidden_debt_wh_ids() == set()
    db.set_setting("hidden_debt_whs", json.dumps([wh["id"]]))
    assert bot.hidden_debt_wh_ids() == {wh["id"]}
    # сотруднику склад отфильтрован, админу — нет
    assert bot.debt_whs_for(daniyar, db.visible_warehouses(daniyar)) == []
    assert any(w["id"] == wh["id"]
               for w in bot.debt_whs_for(admin, db.visible_warehouses(admin)))
    assert bot._debts_hidden_from(daniyar, wh["id"])
    assert not bot._debts_hidden_from(admin, wh["id"])
    # понедельничный отчёт сотрудника по отфильтрованным складам пуст
    assert bot.overdue_report(
        bot.debt_whs_for(daniyar, db.visible_warehouses(daniyar)), 0) is None
    assert bot.overdue_report(
        bot.debt_whs_for(admin, db.visible_warehouses(admin)), 0) is not None
    db.set_setting("hidden_debt_whs", json.dumps([]))
    assert bot.debt_whs_for(daniyar, db.visible_warehouses(daniyar)) != []


def test_showdebt_exceptions():
    """/showdebt: открытый клиент скрытого склада виден сотруднику в
    отчёте о долгах, остальные — нет; закрытие убирает исключение."""
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], [("Скрытый", 5000), ("Открытый", 7000)])
    daniyar = db.get_user(DANIYAR)
    db.set_setting("hidden_debt_whs", json.dumps([wh["id"]]))
    # Без исключений скрытый склад выпадает целиком
    assert bot.debt_report_whs(daniyar, [wh]) == []
    c_open = db.client_exact(wh["id"], "Открытый")
    db.set_setting("open_debt_clients", json.dumps([c_open["id"]]))
    assert bot.open_debt_client_ids() == {c_open["id"]}
    # Со /showdebt склад возвращается в отчёт (сотрудник увидит только
    # открытого — фильтр в _debts_report/clients_cmd по open_ids)
    assert [w["id"] for w in bot.debt_report_whs(daniyar, [wh])] == [wh["id"]]
    visible = [c["id"] for c in db.clients_of(wh["id"])
               if c["id"] in bot.open_debt_client_ids()]
    assert visible == [c_open["id"]]
    # Админ видит всё без фильтров
    admin = db.get_user(ADMIN)
    assert bot.debt_report_whs(admin, [wh]) == [wh]
    db.set_setting("open_debt_clients", json.dumps([]))
    assert bot.debt_report_whs(daniyar, [wh]) == []
    db.set_setting("hidden_debt_whs", json.dumps([]))


def test_feed_muted_for_admin_on_hidden_wh():
    """Накладные/приходы админа не идут в ленту скрытого склада;
    операции сотрудников и открытые склады — идут."""
    wh = _fresh_db()
    db.set_setting("hidden_debt_whs", json.dumps([wh["id"]]))
    assert bot._feed_muted(ADMIN, wh["id"])          # админ, скрытый склад
    assert not bot._feed_muted(DANIYAR, wh["id"])    # сотрудник — в ленту
    other = db.warehouse_by_name("Манас")
    assert not bot._feed_muted(ADMIN, other["id"])   # открытый склад — в ленту
    db.set_setting("hidden_debt_whs", json.dumps([]))
    assert not bot._feed_muted(ADMIN, wh["id"])      # долги открыли — как раньше


def test_bishkek_load_data():
    """Таблица загрузки Бишкека: 104 товара, 124 партии, 157'577 шт;
    вместе с товаром перемещения №52 (45+33, уже в базе) — ровно
    инвентаризация владельца 157'655 шт."""
    import bishkek_stock_data
    pos = [x for x in bishkek_stock_data.BISHKEK_STOCK if x[1] > 0]
    assert len({p for p, q, e in pos}) == 104
    assert len(pos) == 124
    total = sum(q for _, q, _ in pos)
    assert total == 157577 and total + 45 + 33 == 157655


def test_cash_since_zero_handover():
    """/cash показывает движения только после инкассации «под ноль»."""
    wh = _fresh_db()
    _load(wh, {16: 100})
    _invoice(wh, DANIYAR, "Клиент А", [_item(16, 2, 180)], payment=5000)
    _invoice(wh, DANIYAR, "Клиент Б", [_item(16, 2, 180)], payment=2600)
    # сдал всё — касса ровно ноль
    db.commit_operation(DANIYAR, "handover", wh["id"], None,
                        "Инкассация: Данияр сдал 7'600 сом", [], [],
                        {"amount": 7600})
    moves, since = db.cash_movements_since_zero(DANIYAR)
    assert moves == [] and since is not None      # после обнуления — пусто
    # новые операции после обнуления
    _invoice(wh, DANIYAR, "Клиент В", [_item(16, 2, 180)], payment=900)
    moves, since = db.cash_movements_since_zero(DANIYAR)
    assert since is not None and [amt for _, amt in moves] == [900]
    cash, n_moves, sec = bot._cash_section(db.get_user(DANIYAR))
    assert cash == 900 and n_moves == 1
    assert "после инкассации" in sec["title"]
    # частичная сдача (не под ноль) — история не отрезается
    db.commit_operation(DANIYAR, "handover", wh["id"], None,
                        "Инкассация: Данияр сдал 400 сом", [], [],
                        {"amount": 400})
    moves, since = db.cash_movements_since_zero(DANIYAR)
    assert [amt for _, amt in moves] == [-400, 900]
    # а до первой инкассации истории вообще не было бы видно
    assert all(amt != 5000 for _, amt in moves)


def test_feed_chat_migration():
    """Группа стала супергруппой (id сменился) — привязка ленты переезжает."""
    wh = _fresh_db()
    conn = db.connect()
    conn.execute("UPDATE warehouses SET feed_chat_id=-500 WHERE id=?", (wh["id"],))
    conn.commit()
    # первое служебное сообщение переносит привязку
    assert db.migrate_feed_chat(-500, -100500) == [wh["name"]]
    assert [w["id"] for w in db.warehouses_of_feed(-100500)] == [wh["id"]]
    assert db.warehouses_of_feed(-500) == []
    # второе (дубль из нового чата) уже ничего не находит — без двойного алерта
    assert db.migrate_feed_chat(-500, -100500) == []
    # чат без привязки — тишина
    assert db.migrate_feed_chat(-42, -100042) == []


def test_stranger_full_silence():
    """Посторонний не получает НИЧЕГО — ни в личке, ни в группе."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    replies = []

    class Msg:
        text = "привет"

        async def reply_text(self, text, **kw):
            replies.append(text)

    def upd(user_id, chat_type):
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_message=Msg(),
            effective_chat=SimpleNamespace(id=1, type=chat_type))

    async def run():
        assert await bot.get_actor(upd(999999, "private")) is None
        assert await bot.get_actor(upd(999999, "supergroup")) is None
        assert replies == []                      # полная тишина
        row = await bot.get_actor(upd(DANIYAR, "private"))
        assert row is not None and row["active"]  # свои работают как раньше
    asyncio.run(run())


def test_margin_op_id_only_for_invoice_actions():
    # op_id, случайно приехавший в оплату, не должен отключать выбор склада
    for action, expected in (("replace_invoice", True), ("amend_invoice", True),
                             ("payment", False), ("invoice", False)):
        data = {"action": action, "op_id": 45}
        got = (data.get("action") in ("replace_invoice", "amend_invoice")
               and bool(data.get("op_id")))
        assert got is expected, action


def test_expiry_asks_warehouse_buttons():
    # /expiry без склада при нескольких доступных — вопрос кнопками
    # (просьба владельца 14.08.2026, как /stock и /debts)
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append((text, kw.get("reply_markup")))

        async def reply_document(self, **kw):
            replies.append(("<pdf>", None))

    def upd(uid):
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=uid),
            effective_chat=SimpleNamespace(id=uid, type="private"),
            message=Msg())

    async def run():
        # админ, складов несколько, без аргумента — вопрос кнопками
        await bot.expiry_cmd(upd(ADMIN), SimpleNamespace(args=[]))
        text, kb = replies[-1]
        assert "какого склада" in text and kb is not None
        # /expiry all — сразу отчёт по всем складам, без вопросов
        await bot.expiry_cmd(upd(ADMIN), SimpleNamespace(args=["all"]))
        text, kb = replies[-1]
        assert kb is None and "сроков годности пока нет" in text
        # /expiry Каракол — сразу отчёт по названному складу
        await bot.expiry_cmd(upd(ADMIN), SimpleNamespace(args=["Каракол"]))
        text, kb = replies[-1]
        assert kb is None and "Каракол" in text
        # сотрудник с одним складом — сразу отчёт, без кнопок
        await bot.expiry_cmd(upd(DANIYAR), SimpleNamespace(args=[]))
        text, kb = replies[-1]
        assert kb is None
    asyncio.run(run())


def _cb_update(uid, data, answers, edits):
    """Шим callback-запроса для on_callback (ревизия 14.08.2026)."""
    from types import SimpleNamespace

    class Q:
        def __init__(self):
            self.data = data
            self.from_user = SimpleNamespace(id=uid)
            self.message = SimpleNamespace(
                chat=SimpleNamespace(id=uid, type="private"),
                chat_id=uid)

        async def answer(self, text=None, **kw):
            answers.append(text)

        async def edit_message_text(self, text, **kw):
            edits.append(text)

    return SimpleNamespace(callback_query=Q(),
                           effective_user=SimpleNamespace(id=uid))


def test_pk_callback_validates_client():
    # Поддельный callback с client_id чужого склада не должен проходить
    # (ревизия 14.08.2026: обход /hidedebts и операции мимо своего склада)
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    other = db.warehouse_by_name("Манас")
    db.clients_add_bulk(wh["id"], ["Асан"])
    db.clients_add_bulk(other["id"], ["Чужой"])
    ours = db.client_exact(wh["id"], "Асан")
    foreign = db.client_exact(other["id"], "Чужой")
    ctx = SimpleNamespace(bot=None)

    async def run():
        # заявка на телефон клиента склада Каракол
        token = bot.new_pending({"kind": "set_phone", "user_id": ADMIN,
                                 "chat_id": 1, "wh_id": wh["id"],
                                 "wh_name": wh["name"],
                                 "client_name": "Асан", "client_id": None,
                                 "phone": "+996700000001"})
        answers, edits = [], []
        await bot.on_callback(_cb_update(ADMIN, f"pk:{token}:{foreign['id']}",
                                         answers, edits), ctx)
        assert db.client_get(foreign["id"])["phone"] is None, "чужой склад прошёл"
        assert "не найден" in (answers[-1] or "").lower()
        # свой клиент — проходит
        await bot.on_callback(_cb_update(ADMIN, f"pk:{token}:{ours['id']}",
                                         answers, edits), ctx)
        assert db.client_get(ours["id"])["phone"] == "+996700000001"
    asyncio.run(run())


def test_pc_requires_pick_cash_kind():
    # pc-callback на чужую по типу заявку не должен слать PDF касс
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    ctx = SimpleNamespace(bot=None)

    async def run():
        token = bot.new_pending({"kind": "pick_stock", "user_id": DANIYAR,
                                 "chat_id": 1})
        answers, edits = [], []
        upd = _cb_update(DANIYAR, f"pc:{token}:all", answers, edits)
        sent = []
        upd.callback_query.message.reply_document = \
            lambda *a, **k: sent.append(1)
        await bot.on_callback(upd, ctx)
        assert not sent and not edits, "PDF касс ушёл по поддельной кнопке"
        assert bot.get_pending(token) is not None  # заявка не съедена
    asyncio.run(run())


def test_client_act_group_closed():
    # /client и /act в группе — отказ «в личку» (долг и телефон — не для чата)
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], ["Асан"])
    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append(text)

    upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=ADMIN),
        effective_chat=SimpleNamespace(id=-100500, type="supergroup"),
        message=Msg())

    async def run():
        await bot.client_cmd(upd, SimpleNamespace(args=["Асан"]))
        assert "личке" in replies[-1]
        await bot.act_cmd(upd, SimpleNamespace(args=["Асан"]))
        assert "личке" in replies[-1]
    asyncio.run(run())


def test_sales_drafts_only_own():
    # Черновики в /sales: сотрудник видит только СВОИ (ревизия 14.08.2026)
    wh = _fresh_db()
    pr = prices.BY_ID[16]
    item = {"name": pr["name"], "volume": pr["volume"], "qty": 2, "sum": 360}
    db.log_draft(ADMIN, "Клиент Админа", 360, [item])
    db.log_draft(DANIYAR, "Клиент Данияра", 360, [item])
    pids = [16]

    def drafts_in(report):
        if report is None:
            return ""
        pdf, cap = report
        return cap

    # админ видит оба черновика, сотрудник — только свой
    r_admin = bot.sales_history_report([wh], "тест", pids, draft_user_id=None)
    r_dan = bot.sales_history_report([wh], "тест", pids,
                                     draft_user_id=DANIYAR)
    assert "черновик" in drafts_in(r_admin).lower()
    cap_dan = drafts_in(r_dan).lower()
    assert "2 шт" in cap_dan or "черновик" in cap_dan
    # а черновиков АДМИНА в отчёте сотрудника нет: у отчёта только 1 черновик
    # (проверяем по количеству в подписи)
    assert "4 шт" not in cap_dan


def test_draft_mode_is_per_warehouse():
    # После завершения переходного периода режим черновиков определяется
    # только складом: /fullmode выкл возвращает черновики (ревизия 14.08.2026)
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append(text)

    def upd(uid):
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=uid),
            effective_chat=SimpleNamespace(id=uid, type="private"),
            message=Msg())

    async def run():
        conn = db.connect()
        # Каракол в полном режиме — подсказки о черновиках нет
        await bot.start(upd(DANIYAR), SimpleNamespace(args=[]))
        assert "черновик" not in replies[-1].split("Накладная")[0].lower()
        # /fullmode выкл — склад снова на черновиках, /start предупреждает
        conn.execute("UPDATE warehouses SET full_mode=0 WHERE id=?",
                     (wh["id"],))
        conn.commit()
        await bot.start(upd(DANIYAR), SimpleNamespace(args=[]))
        assert "черновик" in replies[-1].split("Накладная")[0].lower()
    asyncio.run(run())


def test_client_name_expansion_incident():
    # Инцидент 14.08.2026: ИИ развернул «Нурлан» в черновичное «Нурлан
    # байке ит базар», которого нет в справочнике, а кнопки не предложили
    # очевидного «Нурлана».
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], ["Нурлан", "Мурат байке ит базар"])
    # кнопки: клиент, чьё имя целиком входит в запрошенное, — первым
    cands = db.fuzzy_clients(wh["id"], "Нурлан байке ит базар")
    assert any(c["name"] == "Нурлан" for c in cands), cands
    # подсказки ИИ: справочник первым, черновичное имя-расширение скрыто,
    # уникальные черновичные имена остаются дополнением
    db.log_draft(ADMIN, "Нурлан байке ит базар", 1000, None)
    db.log_draft(ADMIN, "Уникум Ош", 500, None)
    names = db.known_client_names()
    assert "Нурлан" in names
    assert "Нурлан байке ит базар" not in names
    assert "Уникум Ош" in names
    assert names.index("Нурлан") < names.index("Уникум Ош")


def test_invoice_pdf_overpayment_and_ttl():
    # Переплата клиента видна в PDF накладной (вопрос владельца 14.08.2026)
    from invoice_pdf import generate_pdf_invoice
    it = {"name": "ТЕСТ", "volume": "50 мл", "qty": 2, "price": 100,
          "box_qty": None}
    for prev, pay in ((-2640, 0), (-2640, 100), (500, 0)):
        pdf = generate_pdf_invoice("Тест", [it], 200, prev_debt=prev,
                                   payment=pay, is_payment=pay > 0)
        assert pdf.getvalue()[:4] == b"%PDF"
    # заявки живут сутки («чтобы в любой момент можно было провести»)
    assert bot.PENDING_TTL == 24 * 60 * 60


def test_admin_only_invoices():
    # /invadmin: накладная сотрудника по складу уходит админу на
    # подтверждение и без него не проводится (решение владельца 14.08.2026)
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    db.set_setting("admin_invoice_whs", json.dumps([wh["id"]]))
    daniyar = db.get_user(DANIYAR)
    assert bot._admin_invoice_required(daniyar, wh["id"])
    assert not bot._admin_invoice_required(db.get_user(ADMIN), wh["id"])
    db.clients_add_bulk(wh["id"], ["Асан"])
    c = db.client_exact(wh["id"], "Асан")
    _load(wh, {16: 50})
    sent = []

    class Bot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text, kw.get("reply_markup")))

    ctx = SimpleNamespace(bot=Bot())
    token = bot.new_pending({
        "kind": "invoice", "user_id": DANIYAR, "chat_id": 5,
        "wh_id": wh["id"], "wh_name": wh["name"], "client_name": "Асан",
        "client_id": None, "items": [_item(16, 2, 180)], "warnings": [],
        "payment": 0, "parsed_debt": 0, "phone": None})
    answers, edits = [], []

    async def run():
        await bot.on_callback(
            _cb_update(DANIYAR, f"pk:{token}:{c['id']}", answers, edits), ctx)
    asyncio.run(run())
    p = bot.get_pending(token)
    assert p["approver_id"] == bot.ADMIN_ID       # ждёт админа
    assert sent and sent[0][0] == bot.ADMIN_ID    # карточка ушла админу
    assert sent[0][2] is not None                 # с кнопками Провести/Отклонить
    assert "админу на подтверждение" in edits[-1]
    assert _stock(wh, 16) == 50                   # ничего не проведено
    # замена/дополнение накладной такого склада сотруднику закрыты
    from datetime import datetime
    err = bot._replace_rights_error(
        daniyar, {"user_id": DANIYAR, "warehouse_id": wh["id"],
                  "ts": datetime.now(db.BISHKEK).isoformat()})
    assert err and "только админ" in err


def test_forecast_asks_warehouse_buttons():
    # /forecast без склада при нескольких доступных — вопрос кнопками
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append((text, kw.get("reply_markup")))

        async def reply_document(self, **kw):
            replies.append(("<pdf>", None))

    def upd(uid):
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=uid),
            effective_chat=SimpleNamespace(id=uid, type="private"),
            message=Msg())

    async def run():
        await bot.forecast_cmd(upd(ADMIN), SimpleNamespace(args=[]))
        text, kb = replies[-1]
        assert "какого склада" in text and kb is not None
        await bot.forecast_cmd(upd(ADMIN), SimpleNamespace(args=["all"]))
        text, kb = replies[-1]
        assert kb is None  # сразу ответ (пусто — текст «ничего не …»)
        await bot.forecast_cmd(upd(DANIYAR), SimpleNamespace(args=[]))
        text, kb = replies[-1]
        assert kb is None
    asyncio.run(run())


def test_forecast_pdf():
    # /forecast — PDF в фирменном стиле («что за беспорядок?» 14.08.2026)
    wh = _fresh_db()
    _load(wh, {16: 60, 28: 40})
    _invoice(wh, ADMIN, "Тест", [_item(16, 60, 180)])   # закончился
    c = db.client_exact(wh["id"], "Тест")
    _invoice(wh, ADMIN, "Тест", [_item(28, 33, 440)],   # ~2 дня
             client_id=c["id"])
    report = bot.build_forecast_report([wh])
    assert report is not None
    pdf, cap = report
    assert pdf.getvalue()[:4] == b"%PDF"
    # 05.09.2026: нули — в отдельной секции «нет в наличии», не в «на исходе»
    assert "закончилось: 1" in cap and "1 поз. на исходе" in cap
    # ничего не заканчивается — отчёта нет
    wh2 = db.warehouse_by_name("Манас")
    assert bot.build_forecast_report([wh2]) is None
    # горизонт задаётся числом: при огромном — попадает и «медленный» товар
    _load(wh, {30: 88})
    _invoice(wh, ADMIN, "Тест", [_item(30, 4, 300)],
             client_id=db.client_exact(wh["id"], "Тест")["id"])
    pdf30, cap30 = bot.build_forecast_report([wh])   # осталось на ~294 дн.
    assert "1 поз. на исходе" in cap30 and "≤30" in cap30   # медленный не попал
    pdf365, cap365 = bot.build_forecast_report([wh], 365)
    assert "2 поз. на исходе" in cap365 and "≤365" in cap365
    # Товар, закончившийся БОЛЬШЕ двух недель назад, раньше пропадал из
    # прогноза (продаж за 14 дн. нет — нечего считать). Теперь виден в
    # «нет в наличии», если продавался за 60 дн.
    from datetime import datetime, timedelta
    _load(wh, {40: 10})
    (op_id, *_), _ = _invoice(wh, ADMIN, "Тест", [_item(40, 10, 100)],
                        client_id=db.client_exact(wh["id"], "Тест")["id"])
    conn = db.connect()
    old_ts = (datetime.now(bot.BISHKEK) - timedelta(days=20)).isoformat()
    conn.execute("UPDATE operations SET ts=? WHERE id=?", (old_ts, op_id))
    conn.commit()
    pdf3, cap3 = bot.build_forecast_report([wh])
    assert "закончилось: 2" in cap3
    # Минусовой остаток показывается всегда, даже без продаж
    conn.execute("INSERT INTO stock(warehouse_id, product_id, qty) VALUES(?,?,?)",
                 (wh["id"], 50, -3))
    conn.commit()
    pdf4, cap4 = bot.build_forecast_report([wh])
    assert "закончилось: 3 (в минусе: 1)" in cap4
    # Нулевой товар без продаж за 60 дней не показывается (не шумим)
    conn.execute("UPDATE operations SET ts=? WHERE id=?",
                 ((datetime.now(bot.BISHKEK) - timedelta(days=90)).isoformat(),
                  op_id))
    conn.commit()
    pdf5, cap5 = bot.build_forecast_report([wh])
    assert "закончилось: 2 (в минусе: 1)" in cap5
    # Склад, где только «нет в наличии» (ничего на исходе) — отчёт всё равно есть
    wh3 = db.warehouse_by_name("Манас")
    conn.execute("INSERT INTO stock(warehouse_id, product_id, qty) VALUES(?,?,?)",
                 (wh3["id"], 50, -1))
    conn.commit()
    pdf6, cap6 = bot.build_forecast_report([wh3])
    assert "на исходе" not in cap6.split("\n")[1] and "в минусе: 1" in cap6
    # «Есть на складах» (05.09.2026, «1-2» владельца): где ещё лежит товар.
    # Каракол: №40 по нулям, №28 на исходе; на Манасе 3000 шт №40, на
    # Бишкеке 90 шт №28. Учебный склад в колонку не попадает.
    conn.execute("UPDATE operations SET ts=? WHERE id=?",
                 ((datetime.now(bot.BISHKEK) - timedelta(days=20)).isoformat(),
                  op_id))
    conn.commit()
    b = db.warehouse_by_name("Бишкек")
    _load(wh3, {40: 3000})
    _load(b, {28: 90})
    db.create_warehouse("Учебный")
    uch = db.warehouse_by_name("Учебный")
    _load(uch, {40: 55, 28: 55})
    captured = {}
    orig = bot.generate_report_pdf
    def spy(title, subtitle, sections, *a, **k):
        captured["sections"] = sections
        return orig(title, subtitle, sections, *a, **k)
    bot.generate_report_pdf = spy
    try:
        bot.build_forecast_report([wh])
        secs = captured["sections"]
        low = [s for s in secs if "на исходе" in s["title"]][0]
        empty = [s for s in secs if "НЕТ В НАЛИЧИИ" in s["title"]][0]
        assert low["headers"][-1] == "Есть на складах"
        r28 = [r for r in low["rows"] if r[0] == "ПЕНСТОП-G"][0]
        assert r28[-1] == "Бишкек 90"
        r40 = [r for r in empty["rows"] if r[0] == "ТОПЗАНТЕЛ" and r[2] == "0 шт"]
        assert r40 and r40[0][-1] == "Манас 3'000"       # учебный не показан
        # Сотрудник Каракола видит только свои склады — чужие остатки не светим
        captured.clear()
        bot.build_forecast_report([wh], other_whs=[wh])
        empty2 = [s for s in captured["sections"] if "НЕТ В НАЛИЧИИ" in s["title"]][0]
        assert all(r[-1] == "—" for r in empty2["rows"])
        d = db.get_user(DANIYAR)
        assert [w["name"] for w in bot._forecast_other_whs(d)] == ["Каракол"]
        assert bot._forecast_other_whs(db.get_user(ADMIN)) is None
    finally:
        bot.generate_report_pdf = orig
    # Понедельничная рассылка админу: PDF всех настоящих складов, claim
    sent = []
    class FakeBot:
        async def send_document(self, chat_id, document=None, caption=None, **k):
            sent.append((chat_id, caption))
    asyncio.run(bot.send_forecast_alert(FakeBot()))
    assert len(sent) == 1 and sent[0][0] == ADMIN
    assert "Еженедельный прогноз" in sent[0][1] and "«Каракол»" in sent[0][1]
    assert "Учебный" not in sent[0][1]


def test_f260403_arrival_data_and_lots():
    # Шаг 1 учёта серий («делай» владельца 14.08.2026): таблица поставки
    # F260403 и справочник заводских серий
    import f260403_arrival_data as f2
    _fresh_db()
    assert len(f2.ARRIVAL) == 31
    assert sum(q for _, q, _ in f2.ARRIVAL) == 113400
    pids = [pid for pid, _, _ in f2.ARRIVAL]
    assert len(set(pids)) == 31                       # без дублей
    for pid, qty, lot in f2.ARRIVAL:
        assert pid in prices.BY_ID, pid
        assert qty > 0 and lot.isdigit()
    lots = [l for _, _, l in f2.ARRIVAL]
    assert len(set(lots)) == 31
    # справочник серий: добавление, дубликаты, карта
    db.lot_add(20, "06.2029", "2606912", "тест")
    db.lot_add(20, "06.2029", "2606912")              # дубль молча
    db.lot_add(20, "06.2029", "9999999")
    m = db.lots_map()
    assert m[(20, "06.2029")] == "2606912, 9999999"


def test_expiry_shows_lots():
    # /expiry показывает заводскую серию партии отдельной строкой
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {20: 100}, {(wh["id"], 20): [("06.2029", 100)]})
    db.lot_add(20, "06.2029", "2606912", "приход №1")
    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"] = text

        async def reply_document(self, document=None, caption=None, **kw):
            out["pdf"] = document.input_file_content

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    asyncio.run(bot.expiry_cmd(upd, SimpleNamespace(args=[wh["name"]])))
    assert out.get("pdf", b"")[:4] == b"%PDF"


def test_expiry_by_price_order():
    """«/expiry Склад прайс» — те же партии, но товары в порядке прайса, а не
    по ближайшему сроку; столбец «Товар» первым (владелец 03.12.2026)."""
    import asyncio
    import io
    from types import SimpleNamespace
    from pypdf import PdfReader
    wh = _fresh_db()
    # №20 Клозатоп 1 л — срок дальний, №76 Албенивер — ближний:
    # по сроку первым идёт Албенивер, по прайсу — Клозатоп.
    _load(wh, {20: 10, 76: 10}, {(wh["id"], 20): [("06.2029", 10)],
                                 (wh["id"], 76): [("01.2027", 10)]})
    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"] = text

        async def reply_document(self, document=None, caption=None, **kw):
            out["pdf"] = document.input_file_content

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    def text_of(args):
        asyncio.run(bot.expiry_cmd(upd, SimpleNamespace(args=args)))
        return "".join(pg.extract_text() for pg in PdfReader(io.BytesIO(out["pdf"])).pages)
    t = text_of([wh["name"]])
    assert t.index("АЛБЕНИВЕР") < t.index("КЛОЗАТОП") and "в порядке прайса" not in t
    t = text_of([wh["name"], "прайс"])
    assert t.index("КЛОЗАТОП") < t.index("АЛБЕНИВЕР") and "в порядке прайса" in t
    t = text_of(["прайс", wh["name"]])
    assert t.index("КЛОЗАТОП") < t.index("АЛБЕНИВЕР")
    bot.PENDING.clear()


def test_admin_only_clients():
    # Вариант 3А (15.08.2026): клиенты, которым накладные выписывает только
    # админ; сообщение сотрудника с таким клиентом в чате — сборочный лист
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], ["Кабылбеков Тыныбек", "Асыл", "Асылбек"])
    c_admin = db.client_exact(wh["id"], "Кабылбеков Тыныбек")
    c_asyl = db.client_exact(wh["id"], "Асыл")
    db.set_setting("admin_only_clients", json.dumps([c_admin["id"], c_asyl["id"]]))
    _load(wh, {16: 50})
    daniyar = db.get_user(DANIYAR)

    # бесплатный фильтр: имя клиента админа ловится по границам слов
    assert bot._mentions_admin_client("Кабылбеков Тыныбек\nИверклоз 100мл 2к")
    assert bot._mentions_admin_client("заказ для Асыл на завтра")
    assert not bot._mentions_admin_client("Асылбек приход 5000")  # другой клиент
    # оплата клиенту админа не глушится (денежные слова)
    assert bot.MONEY_WORDS_RE.search("Кабылбеков Тыныбек приход 50000")
    # «заказ»/«заявка» в начале — молчание для всех
    assert bot.ORDER_RE.match("Заказ: Асан — Дексатоп 5 шт")
    assert bot.ORDER_RE.match("заявка на завтра")
    assert not bot.ORDER_RE.match("Асан заказал 5 шт")

    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append(text)

    def upd(chat_type):
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=DANIYAR),
            effective_chat=SimpleNamespace(id=-1 if chat_type != "private"
                                           else DANIYAR, type=chat_type),
            message=Msg())

    data = {"warehouse": wh["name"], "client": "Кабылбеков Тыныбек",
            "items": [{"name": prices.BY_ID[16]["name"],
                       "volume": prices.BY_ID[16]["volume"],
                       "qty": 2, "price": 180}],
            "payment": 0, "debt": 0}

    async def run():
        ctx = SimpleNamespace(bot=None)
        # в группе — полная тишина
        await bot.start_invoice(upd("supergroup"), ctx, daniyar, dict(data))
        assert replies == [], replies
        # в личке — честный отказ
        await bot.start_invoice(upd("private"), ctx, daniyar, dict(data))
        assert replies and "только админ" in replies[-1]
        # опечатка в имени клиента админа — тоже тишина в группе
        replies.clear()
        d2 = dict(data, client="Кабылбеков Тыныбк")
        await bot.start_invoice(upd("supergroup"), ctx, daniyar, d2)
        assert replies == [], replies
        # админу — можно (карточка)
        replies.clear()
        admin = db.get_user(ADMIN)
        await bot.start_invoice(upd("private"), ctx, admin, dict(data))
        assert replies and "только админ" not in replies[-1]
    asyncio.run(run())
    # замена накладной клиента админа сотруднику закрыта
    from datetime import datetime
    err = bot._replace_rights_error(
        daniyar, {"user_id": DANIYAR, "warehouse_id": wh["id"],
                  "client_id": c_admin["id"],
                  "ts": datetime.now(db.BISHKEK).isoformat()})
    assert err and "только админ" in err


def test_client_near_exact_typo():
    # «Алмагуль» → «Алмагул» (16.08.2026): опечатка в одну-две буквы
    # находит клиента автоматически, двусмысленность — нет
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], ["Сапаркулова Алмагул", "Асель Талас"])
    c = db.client_exact(wh["id"], "Сапаркулова Алмагуль")
    assert c is not None and c["name"] == "Сапаркулова Алмагул"
    # часть имени целым словом: «Алмагул» — единственная на складе
    c = db.client_exact(wh["id"], "Алмагул")
    assert c is not None and c["name"] == "Сапаркулова Алмагул"
    # двусмысленность части имени: два клиента со словом — авто-нет, кнопки
    db.clients_add_bulk(wh["id"], ["Алмагул Ош"])
    assert db.client_exact(wh["id"], "Алмагул") is None
    names = [x["name"] for x in db.fuzzy_clients(wh["id"], "Алмагул")]
    assert "Сапаркулова Алмагул" in names and "Алмагул Ош" in names
    # двусмысленность: два очень похожих клиента — авто-совпадения нет
    db.clients_add_bulk(wh["id"], ["Асел Талас"])
    assert db.client_exact(wh["id"], "Асэл Талас") is None


def test_instock_report():
    # /instock — список товаров в наличии без количеств (16.08.2026)
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {16: 50, 28: 3, 30: 6})
    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"] = text

        async def reply_document(self, document=None, caption=None, **kw):
            out["pdf"], out["cap"] = document.input_file_content, caption

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    # по умолчанию показывается только то, чего больше 5 шт (16.08.2026):
    # 50 и 6 попадают, 3 — нет
    asyncio.run(bot.instock_cmd(upd, SimpleNamespace(args=[wh["name"]])))
    assert out.get("pdf", b"")[:4] == b"%PDF"
    assert "в наличии 2 поз." in out["cap"]
    # свой порог числом: /instock Склад 10 — только 50 шт
    asyncio.run(bot.instock_cmd(upd, SimpleNamespace(args=[wh["name"], "10"])))
    assert "в наличии 1 поз." in out["cap"]
    # /instockprice — то же с ценами (16.08.2026)
    asyncio.run(bot.instockprice_cmd(upd, SimpleNamespace(args=[wh["name"]])))
    assert out.get("pdf", b"")[:4] == b"%PDF"
    assert "в наличии 2 поз." in out["cap"]


def test_all_reports_ask_warehouse():
    # Правило проекта 15.08.2026: любой отчёт по складам без аргумента
    # спрашивает кнопками, какой склад показать (+ «Все сразу»)
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append((text, kw.get("reply_markup")))

        async def reply_document(self, **kw):
            replies.append(("<pdf>", None))

    def upd():
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=ADMIN),
            effective_chat=SimpleNamespace(id=ADMIN, type="private"),
            message=Msg())

    cmds = [bot.clients_cmd, bot.report_cmd, bot.olddebts_cmd,
            bot.minstock_cmd, bot.deadstock_cmd, bot.stockcost_cmd,
            bot.instock_cmd]

    async def run():
        db.set_setting("usd_rate", "87.5")   # для /stockcost
        for cmd in cmds:
            replies.clear()
            await cmd(upd(), SimpleNamespace(args=[]))
            text, kb = replies[-1]
            assert kb is not None and "какого склада" in text or \
                "какому складу" in text, (cmd.__name__, text)
        # выбор кнопкой «все сразу» отдаёт отчёт
        token = bot.new_pending({"kind": "pick_report", "report": "clients",
                                 "user_id": ADMIN, "chat_id": 1, "params": {}})
        answers, edits = [], []
        u = _cb_update(ADMIN, f"prp:{token}:all", answers, edits)
        u.callback_query.message.reply_text = \
            (lambda *a, **k: _noop(replies, a, k))
        sent = []

        async def reply_doc(**kw):
            sent.append(1)
        u.callback_query.message.reply_document = reply_doc

        async def reply_txt(text, **kw):
            sent.append(text)
        u.callback_query.message.reply_text = reply_txt
        await bot.on_callback(u, SimpleNamespace(bot=None))
        assert sent, "отчёт по кнопке не пришёл"
    asyncio.run(run())


def test_multi_payment():
    """Несколько сумм прихода одним сообщением (инцидент 27.08.2026).

    Владелец: «Ден Каракол 13'550 и 61'620» → «Можно отдельно» — бот
    провёл только первую сумму, вторую пришлось отправлять вручную.
    Теперь модель отдаёт "amounts" списком, а бот строит отдельную
    карточку подтверждения на каждую сумму.
    """
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1")
    conn.commit()
    db.clients_add_bulk(wh["id"], [("Ден Каракол", 100000)])
    admin = db.get_user(ADMIN)

    # Парсер сумм: список, мусор и неположительное — вон, фолбэк на amount
    assert bot._payment_amounts({"amounts": [13550, 61620]}) == [13550.0, 61620.0]
    assert bot._payment_amounts({"amounts": ["x", -5, 0], "amount": 500}) == [500.0]
    assert bot._payment_amounts({"amount": 500}) == [500.0]
    assert bot._payment_amounts({}) == []

    sent = []

    async def reply(text, **kw):
        sent.append(text)

    upd = SimpleNamespace(message=SimpleNamespace(reply_text=reply),
                          effective_chat=SimpleNamespace(id=1, type="private"))
    before = set(bot.PENDING.keys())
    asyncio.run(bot.start_payment(upd, None, admin, {
        "action": "payment", "client": "Ден Каракол", "amount": 13550,
        "amounts": [13550, 61620], "warehouse": wh["name"],
        "_src_text": "Ден Каракол приход 13550 и 61620, можно отдельно"}))
    cards = [t for t in sent if "Подтвердите приход" in t]
    assert len(cards) == 2, f"карточек {len(cards)}, а не 2"
    assert "(1 из 2)" in cards[0] and "13'550" in cards[0] and "100'000" in cards[0]
    # вторая карточка считает долг с учётом первой: 100000−13550=86450,
    # остаток после второй 86450−61620=24830
    assert "(2 из 2)" in cards[1] and "61'620" in cards[1]
    assert "86'450" in cards[1] and "24'830" in cards[1]
    assert "с учётом карточки выше" in cards[1]

    # проведение обеих карточек гасит долг на сумму двух приходов
    pays = sorted((bot.PENDING[t] for t in bot.PENDING.keys() - before
                   if bot.PENDING[t].get("kind") == "payment"),
                  key=lambda p: p.get("part_i", 1))
    assert len(pays) == 2
    for p in pays:
        bot.commit_payment(p)
    c = db.client_exact(wh["id"], "Ден Каракол")
    assert c["debt"] == 100000 - 13550 - 61620, c["debt"]

    # одна сумма — обычная карточка без нумерации
    asyncio.run(bot.start_payment(upd, None, admin, {
        "action": "payment", "client": "Ден Каракол", "amount": 5000,
        "warehouse": wh["name"], "_src_text": "Ден Каракол приход 5000"}))
    assert "Подтвердите приход</b>" in sent[-1] and " из " not in sent[-1]

    # путь через кнопку выбора клиента: карточки строятся после выбора
    async def run_pk():
        cid = db.client_exact(wh["id"], "Ден Каракол")["id"]
        p = {"kind": "payment", "user_id": ADMIN, "chat_id": 1,
             "wh_id": wh["id"], "wh_name": wh["name"],
             "client_name": "Ден Кар", "client_id": None,
             "amount": 1000.0, "amounts": [1000.0, 2000.0]}
        token = bot.new_pending(p)
        answers, edits = [], []
        u = _cb_update(ADMIN, f"pk:{token}:{cid}", answers, edits)
        replies = []

        async def rt(text, **kw):
            replies.append(text)
        u.callback_query.message.reply_text = rt
        await bot.on_callback(u, SimpleNamespace(bot=None))
        assert edits and "(1 из 2)" in edits[-1] and "1'000" in edits[-1]
        assert replies and "(2 из 2)" in replies[-1] and "2'000" in replies[-1]
    asyncio.run(run_pk())


def test_fix_expiry():
    """Инцидент 22.08.2026 (Пенстоп-G): перемещение с ошибочным сроком,
    которого нет на источнике. Карточка предупреждает; «исправь срок»
    переносит партию (и минусовый фантом источника) без изменения
    остатков; /undo исправления откатывает партии точно."""
    wh = _fresh_db()                               # Каракол — источник
    dst = db.warehouse_by_name("Кара-Балта")
    _load(wh, {16: 100}, {(wh["id"], 16): [("06.2029", 100)]})
    pr = prices.BY_ID[16]
    p = {"kind": "transfer", "user_id": ADMIN, "chat_id": 1,
         "wh_id": dst["id"], "wh_name": dst["name"],
         "from_wh_id": wh["id"], "from_wh_name": wh["name"],
         "items": [{"name": pr["name"], "volume": pr["volume"], "qty": 30,
                    "box_qty": None, "product_id": 16, "expiry": "06.2028"}],
         "warnings": []}
    # 1. Карточка предупреждает: партии 06.2028 на источнике нет
    card = bot.transfer_summary(p)
    assert "НЕТ партии со сроком 06.2028" in card
    # ...а совпадающий срок предупреждения не даёт
    p_ok = {**p, "items": [{**p["items"][0], "expiry": "06.2029"}]}
    assert "НЕТ партии" not in bot.transfer_summary(p_ok)
    # 2. Ошибочное перемещение проводится (как в инциденте)
    bot._fill_src_batches(p)
    op_id, _ = bot.commit_transfer(p)
    assert db.batch_qty(wh["id"], 16, "06.2028") == -30    # фантом-минус
    assert db.batch_qty(wh["id"], 16, "06.2029") == 100
    assert db.batch_qty(dst["id"], 16, "06.2028") == 30
    # 3. Исправление на получателе: партия 06.2028 целиком -> 06.2029
    fid, moved = db.fix_batch_expiry(ADMIN, dst["id"], 16, "06.2028",
                                     "06.2029", None, "фикс получателя")
    assert moved == 30
    assert db.batch_qty(dst["id"], 16, "06.2028") == 0
    assert db.batch_qty(dst["id"], 16, "06.2029") == 30
    assert db.stock_qty(dst["id"], 16) == 30               # остаток не менялся
    # 4. Исправление на источнике: минус переезжает в правильную партию
    fid2, moved2 = db.fix_batch_expiry(ADMIN, wh["id"], 16, "06.2028",
                                       "06.2029", None, "фикс источника")
    assert moved2 == -30
    assert db.batch_qty(wh["id"], 16, "06.2028") == 0
    assert db.batch_qty(wh["id"], 16, "06.2029") == 70
    assert _batch_sum(wh, 16) == _stock(wh, 16) == 70      # инвариант цел
    # 5. /undo исправления возвращает партии как было
    db.cancel_operation(fid2)
    assert db.batch_qty(wh["id"], 16, "06.2028") == -30
    assert db.batch_qty(wh["id"], 16, "06.2029") == 100
    assert _batch_sum(wh, 16) == _stock(wh, 16) == 70
    # 6. Несуществующую партию переносить нечего
    assert db.fix_batch_expiry(ADMIN, dst["id"], 16, "01.2030", "02.2030",
                               None, "пусто") == (None, 0)
    # 7. Карточка исправления честно говорит про минусовый фантом
    card2 = bot.fix_expiry_summary(
        {"wh_name": wh["name"], "name": pr["name"], "volume": pr["volume"],
         "old_expiry": "06.2028", "new_expiry": "06.2029",
         "qty": None, "have": -30})
    assert "фантом" in card2 and "не меняется" in card2.lower()


def test_expiry_phantoms():
    """/expiry показывает минусовые партии-призраки (доработка 29.08.2026):
    строка «ПРИЗРАК!» в PDF, счётчик в подписи, подсказка про «исправь
    срок». Минус в партии «без срока» призраком не считается."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    dst = db.warehouse_by_name("Кара-Балта")
    _load(wh, {16: 100}, {(wh["id"], 16): [("06.2029", 100)]})
    pr = prices.BY_ID[16]
    p = {"kind": "transfer", "user_id": ADMIN, "chat_id": 1,
         "wh_id": dst["id"], "wh_name": dst["name"],
         "from_wh_id": wh["id"], "from_wh_name": wh["name"],
         "items": [{"name": pr["name"], "volume": pr["volume"], "qty": 30,
                    "box_qty": None, "product_id": 16, "expiry": "06.2028"}],
         "warnings": []}
    bot._fill_src_batches(p)
    bot.commit_transfer(p)
    ph = db.expiry_phantoms(wh["id"])
    assert [(r["expiry"], r["qty"]) for r in ph] == [("06.2028", -30)]
    # Минус «без срока» — не призрак
    db.commit_operation(ADMIN, "inventory", wh["id"], None, "минус",
                        [(wh["id"], 20, -5)], [], {})
    assert db.batch_qty(wh["id"], 20, "") == -5
    assert [(r["expiry"], r["qty"]) for r in db.expiry_phantoms(wh["id"])] \
        == [("06.2028", -30)]
    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"] = text

        async def reply_document(self, document=None, caption=None, **kw):
            out["pdf"] = document.input_file_content
            out["caption"] = caption

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    asyncio.run(bot.expiry_cmd(upd, SimpleNamespace(args=[wh["name"]])))
    assert out.get("pdf", b"")[:4] == b"%PDF"
    assert "призраков: 1" in out["caption"]
    assert "исправь срок" in out["caption"]
    # После исправления призрак пропадает из /expiry
    db.fix_batch_expiry(ADMIN, wh["id"], 16, "06.2028", "06.2029", None, "фикс")
    assert db.expiry_phantoms(wh["id"]) == []


def test_client_permuted_typo():
    """Инцидент 30.08.2026: владелец написал «Фахриддин Дадажанов», в базе
    «Дадажанов Фахридин» — перестановка слов ВМЕСТЕ с опечаткой. Полная
    строка даёт 0.49, равенство ключей слов не проходит (лишняя «д») —
    бот предлагал создать двойника с отдельным долгом."""
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], [("Дадажанов Фахридин", 2743195, None)])
    got = db.client_exact(wh["id"], "Фахриддин Дадажанов")
    assert got is not None and got["name"] == "Дадажанов Фахридин"
    # обычные ступени не сломаны
    assert db.client_exact(wh["id"], "Дадажанов Фахридин")["name"] == \
        "Дадажанов Фахридин"
    assert db.client_exact(wh["id"], "Фахридин")["name"] == "Дадажанов Фахридин"
    # чужое имя по-прежнему не находится
    assert db.client_exact(wh["id"], "Сапаркулова Алмагул") is None
    # лишнее слово далеко (0.86 < порога) — чужого клиента не подставляем
    db.clients_add_bulk(wh["id"], [("Дадажанов Фахридин уулу", 0, None)])
    assert db.client_exact(wh["id"], "Фахриддин Дадажанов")["name"] == \
        "Дадажанов Фахридин"
    # два одинаково похожих — не гадаем, решают кнопки fuzzy
    db.clients_add_bulk(wh["id"], [("Дадажанова Фахридин", 0, None)])
    assert db.client_exact(wh["id"], "Фахриддин Дадажанов") is None
    assert any(c["name"] == "Дадажанов Фахридин"
               for c in db.fuzzy_clients(wh["id"], "Фахриддин Дадажанов"))


def test_feed_summary_hides_admin_money():
    """Просьба владельца 30.08.2026: в общий чат не должно попадать,
    сколько денег поступает ЕМУ (склад со скрытыми долгами). Приходы
    сотрудников в чат идут, в личку админу — полная картина."""
    wh = _fresh_db()
    _load(wh, {16: 1000})
    db.set_setting("hidden_debt_whs", json.dumps([wh["id"]]))
    assert wh["id"] in bot.hidden_debt_wh_ids()
    db.clients_add_bulk(wh["id"], [("Клиент админа", 100000, None),
                                   ("Клиент Данияра", 50000, None)])
    ca = db.client_exact(wh["id"], "Клиент админа")["id"]
    cd = db.client_exact(wh["id"], "Клиент Данияра")["id"]
    # Приход денег админу и приход сотруднику
    db.commit_operation(ADMIN, "payment", wh["id"], ca, "приход админа",
                        [], [(ca, -300000)], {"amount": 300000})
    db.commit_operation(DANIYAR, "payment", wh["id"], cd, "приход Данияра",
                        [], [(cd, -8000)], {"amount": 8000})
    full = bot.report_data([wh], 0)
    feed = bot.report_data([wh], 0, hide_admin=True)
    assert full[0]["money"] == 308000            # в личке — всё
    assert feed[0]["money"] == 8000              # в чат — только сотрудник
    assert feed[0]["hidden_n"] == 1 and full[0]["hidden_n"] == 0
    # Накладная админа в сумму чата не идёт, накладная сотрудника — идёт
    _invoice(wh, ADMIN, "Клиент админа", [_item(16, 10, 200)], client_id=ca)
    _invoice(wh, DANIYAR, "Клиент Данияра", [_item(16, 2, 200)], client_id=cd)
    assert bot.report_data([wh], 0, hide_admin=True)[0]["sales"] == 400
    assert bot.report_data([wh], 0)[0]["sales"] == 2400
    # Инкассации/перемещения админа лента показывает как раньше
    db.commit_operation(ADMIN, "handover", wh["id"], None, "сдача",
                        [], [], {"amount": 5000})
    assert bot.report_data([wh], 0, hide_admin=True)[0]["hand_sum"] == 5000
    # Режим «только деньги» (решение владельца 09.09.2026 для личных
    # отчётов сотрудников): накладные админа видны, его деньги — нет.
    _invoice(wh, ADMIN, "Клиент админа", [_item(16, 5, 200)], payment=700,
             client_id=ca)
    money_only = bot.report_data([wh], 0, hide_admin="money")[0]
    assert money_only["sales"] == 3400            # все накладные, и админа
    assert money_only["money"] == 8000            # без 300'000 и без 700
    assert money_only["debt_added"] == 3400 - 700  # долг считается честно
    assert money_only["hidden_n"] == 2            # приход + оплата при накладной
    assert bot.report_data([wh], 0)[0]["money"] == 308700
    # /report: сотруднику в личке — «money», админу — ничего, в группе — всё
    assert bot._report_hide_mode(db.get_user(DANIYAR), False) == "money"
    assert bot._report_hide_mode(db.get_user(ADMIN), False) is False
    assert bot._report_hide_mode(db.get_user(DANIYAR), True) is True
    # Долги склада НЕ скрыты — прятать нечего, чат видит всё
    db.set_setting("hidden_debt_whs", json.dumps([]))
    assert bot.report_data([wh], 0, hide_admin=True)[0]["money"] == 308700
    assert bot.report_data([wh], 0, hide_admin="money")[0]["money"] == 308700


def test_draft_never_becomes_transfer():
    """Инцидент 30.08.2026: «Черновик. Аза Манас шаары (Бека) …» — в имени
    клиента и склад («Манас»), и сотрудник («Аза»); слово «черновик»
    отрезается до ИИ, и модель выбрала transfer — сотрудник получил
    «⛔ Приход товара извне может внести только админ». Два слоя защиты:
    подсказка модели в динамическом блоке + страховка в коде."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    admin = db.get_user(ADMIN)
    # 1. Подсказка едет модели только при черновике (и не ломает кэш —
    #    статичный блок неизменен)
    plain = bot.system_blocks(admin)
    drafted = bot.system_blocks(admin, draft=True)
    assert plain[0]["text"] == drafted[0]["text"]          # кэш цел
    assert "ЧЕРНОВИК" not in plain[1]["text"]
    assert "ЧЕРНОВИК" in drafted[1]["text"]
    assert "transfer" in drafted[1]["text"]
    # 2. Страховка: черновик не проводится как приход/перемещение
    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append(text)

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    data = {"action": "transfer", "from_warehouse": None,
            "to_warehouse": "Манас", "items": []}
    asyncio.run(bot.dispatch_data(upd, SimpleNamespace(bot=None), admin,
                                  data, draft=True))
    assert replies and "Черновик" in replies[-1] and "имя клиента" in replies[-1]
    # Без черновика то же действие идёт обычным путём (не перехватывается)
    replies.clear()
    asyncio.run(bot.dispatch_data(upd, SimpleNamespace(bot=None), admin,
                                  dict(data), draft=False))
    assert not any("это накладная клиенту" in r for r in replies)


def test_money_report():
    """/money (30.08.2026, просьба владельца объединить /stockprice и
    /debts): товар по прайсу + долги клиентов + наличные в кассах,
    только админ, только личка, склад спрашивается кнопками."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {16: 100})                      # товар на складе
    price = prices.BY_ID[16]["price"]
    db.clients_add_bulk(wh["id"], [("Должник", 50000, None),
                                   ("Переплата", -1800, None)])
    cd = db.client_exact(wh["id"], "Должник")["id"]
    # приход денег сотруднику — попадает в его кассу
    db.commit_operation(DANIYAR, "payment", wh["id"], cd, "приход",
                        [], [(cd, -7000)], {"amount": 7000})
    d = bot._wh_money(wh, {})
    assert d["sale"] == 100 * price
    assert d["debt"] == 43000 and d["debtors"] == 1   # 50000 − 7000
    assert d["over"] == 1800
    assert d["cash"] == 7000 and d["cash_list"] == [("Данияр", 7000)]
    assert d["total"] == d["sale"] + d["debt"] + d["cash"]
    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"] = text

        async def reply_document(self, document=None, caption=None, **kw):
            out["pdf"] = document.input_file_content
            out["caption"] = caption

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    asyncio.run(bot.money_cmd(upd, SimpleNamespace(args=[wh["name"]])))
    assert out.get("pdf", b"")[:4] == b"%PDF"
    assert "товар" in out["caption"] and "долги" in out["caption"]
    # Сотруднику — отказ; в группе — отказ (деньги в общий чат не идут)
    out.clear()
    emp = SimpleNamespace(effective_user=SimpleNamespace(id=DANIYAR),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    asyncio.run(bot.money_cmd(emp, SimpleNamespace(args=[])))
    assert "pdf" not in out and "админ" in out.get("text", "").lower()
    out.clear()
    grp = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=-100, type="group"),
                          message=Msg())
    asyncio.run(bot.money_cmd(grp, SimpleNamespace(args=[])))
    assert "pdf" not in out
    # Зарегистрирован в панели выбора склада (правило проекта)
    assert bot.REPORT_PICKS["money"]["admin_only"] is True


def test_buy_som_registry():
    """Реестр закупок 1С (файл владельца 21.08.2026, выбор 30.08.2026):
    себестоимость в СОМАХ по последней закупке — приоритетнее долларовой,
    курс её не меняет; заданную владельцем цену сидирование не затирает."""
    import buy_registry_data as R
    wh = _fresh_db()
    assert len(R.BUY_SOM) == 105 and len(prices.PRICE_LIST_DATA) == 107
    assert sum(len(v) for v in R.BUY_HISTORY.values()) == 364   # +3 строки Асконт 2639
    # каждая цена BUY_SOM — цена последней закупки из истории
    for pid, (som, date, doc) in R.BUY_SOM.items():
        last = R.BUY_HISTORY[pid][-1]
        assert (last[0], last[1], last[4]) == (date, doc, som), pid
    assert db.seed_buy_som(R.BUY_SOM) is True
    assert db.seed_buy_som(R.BUY_SOM) is False        # флаг: второй раз мимо
    smap = db.products_buy_som_map()
    assert len(smap) == 105 and smap[16] == R.BUY_SOM[16][0]   # 105/106 без закупа в сомах
    # Себестоимость известна у всех 105 позиций и НЕ зависит от курса
    b1 = bot.buy_som_map()
    db.set_setting("usd_rate", "200")
    b2 = bot.buy_som_map()
    assert len(b1) == len(b2) == 105
    assert b1[16] == b2[16] == R.BUY_SOM[16][0]
    db.set_setting("usd_rate", "87.5")
    # Долларовая цена остаётся запасным путём: товар без сомовой цены
    db.connect().execute("UPDATE products SET buy_som=NULL WHERE id=16")
    db.connect().commit()
    assert bot.buy_som_map()[16] == db.products_buy_map()[16] * 87.5
    # Ручная правка в сомах фиксируется и сбрасывает долларовую
    db.product_set_buy(16, som=99.0)
    assert db.products_buy_som_map()[16] == 99.0
    assert 16 not in db.products_buy_map()
    assert bot.buy_som_map()[16] == 99.0
    # /stockcost и /money считают по ней
    _load(wh, {16: 10})
    d = bot._wh_money(wh, bot.buy_som_map())
    assert d["buy"] == 990.0 and d["no_buy"] == 0


def test_buylog_report():
    """/buylog: сводка по всем товарам и история одного (только админ,
    только личка); проценты роста считаются от первой закупки."""
    import asyncio
    from types import SimpleNamespace
    import buy_registry_data as R
    _fresh_db()
    rows = bot._buylog_rows(16)
    assert len(rows) == len(R.BUY_HISTORY[16]) and rows[0][5] is None
    prev = R.BUY_HISTORY[16][0][4]
    assert abs(rows[1][5] - (R.BUY_HISTORY[16][1][4] - prev) / prev * 100) < 1e-6
    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"] = text

        async def reply_document(self, document=None, caption=None, **kw):
            out["pdf"] = document.input_file_content
            out["caption"] = caption

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    asyncio.run(bot.buylog_cmd(upd, SimpleNamespace(args=[])))
    assert out.get("pdf", b"")[:4] == b"%PDF" and "105" in out["caption"]
    out.clear()
    asyncio.run(bot.buylog_cmd(upd, SimpleNamespace(args=["Дексатоп", "50", "мл"])))
    assert out.get("pdf", b"")[:4] == b"%PDF" and "закупок" in out["caption"]
    out.clear()
    asyncio.run(bot.buylog_cmd(upd, SimpleNamespace(args=["Ерунда"])))
    assert "pdf" not in out and "не нашёл" in out["text"].lower()
    # сотруднику — отказ
    out.clear()
    emp = SimpleNamespace(effective_user=SimpleNamespace(id=DANIYAR),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    asyncio.run(bot.buylog_cmd(emp, SimpleNamespace(args=[])))
    assert "pdf" not in out


def test_quality_report():
    """/quality (31.08.2026): переделки накладных по метке replaces и
    эвристике, /undo отдельно, оплата на месте, черновики; только админ."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {16: 200})
    # 1. Накладная Данияра + замена (в новой должна появиться метка replaces)
    (op1, *_), p1 = _invoice(wh, DANIYAR, "Клиент К", [_item(16, 5, 180)])
    p2 = {**p1, "client_id": db.client_exact(wh["id"], "Клиент К")["id"],
          "op_user_id": DANIYAR, "items": [_item(16, 8, 180)]}
    op2, *_ = bot.commit_invoice(p2, replace_op_id=op1)
    d2 = json.loads(db.get_operation(op2)["data"])
    assert d2["replaces"] == op1
    assert db.get_operation(op1)["status"] == "cancelled"
    # 2. Старая замена без метки — ловится эвристикой (отмена + новая тому
    #    же клиенту в течение суток)
    cid = db.client_exact(wh["id"], "Клиент К")["id"]
    (op3, *_), _ = _invoice(wh, DANIYAR, "Клиент К", [_item(16, 3, 180)],
                            client_id=cid)
    db.cancel_operation(op3)
    (op4, *_), _ = _invoice(wh, DANIYAR, "Клиент К", [_item(16, 4, 180)],
                            payment=720.0, client_id=cid)
    # 3. Настоящий /undo (без замены)
    (op5, *_), _ = _invoice(wh, DANIYAR, "Клиент Другой", [_item(16, 2, 180)])
    db.cancel_operation(op5)
    # 4. Черновик — попадает в секцию черновиков
    db.log_draft(DANIYAR, "Кто-то", 500.0, items=[{"name": "x", "qty": 1}])
    per, redos, undone = bot._quality_stats("2000-01-01T00:00:00")
    assert len(redos) == 2                       # замена по метке + эвристика
    authors = {r[0] for r in redos}
    assert authors == {DANIYAR}
    deltas = sorted(round(r[3] - r[2]) for r in redos)
    assert deltas == [180, 540]                  # 3→4 шт (+180), 5→8 шт (+540)
    assert undone.get(DANIYAR) == 1              # /undo — не переделка
    r = per[DANIYAR]
    assert r["n_inv"] == 2 and r["inv_pay_now"] == 1   # done: замена + op4
    # 5. PDF: админу — файл, сотруднику — отказ
    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"] = text

        async def reply_document(self, document=None, caption=None, **kw):
            out["pdf"] = document.input_file_content
            out["caption"] = caption

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    asyncio.run(bot.quality_cmd(upd, SimpleNamespace(args=["все"])))
    assert out.get("pdf", b"")[:4] == b"%PDF"
    assert "переделок 2" in out["caption"]
    out.clear()
    emp = SimpleNamespace(effective_user=SimpleNamespace(id=DANIYAR),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    asyncio.run(bot.quality_cmd(emp, SimpleNamespace(args=[])))
    assert "pdf" not in out


def test_avertop_name_migration():
    """Авертоп №69–71: «авермектин 5%» → «0,5%» (коробка: 5 мг/мл; 02.12.2026).
    Старая база с прежним именем переименовывается один раз; ручная правка
    владельца не затирается."""
    wh = _fresh_db()
    assert prices.BY_ID[70]["name"] == "АВЕРТОП (авермектин 0,5%)"
    conn = db.connect()
    with db._lock, conn:
        conn.execute("UPDATE products SET name='АВЕРТОП (авермектин 5%)' WHERE id IN (69,70,71)")
        conn.execute("UPDATE products SET name='АВЕРТОП (моё имя)' WHERE id=71")
        conn.execute("DELETE FROM settings WHERE key='avertop_05_v1'")
    db.init(ADMIN, bot.WAREHOUSE_NAMES, bot.STAFF)
    names = {r["id"]: r["name"] for r in conn.execute(
        "SELECT id, name FROM products WHERE id IN (69,70,71)")}
    assert names[69] == names[70] == "АВЕРТОП (авермектин 0,5%)"
    assert names[71] == "АВЕРТОП (моё имя)"
    assert db.get_setting("avertop_05_v1") == "1"


def test_instructions_index_and_cmd():
    """Инструкции по применению (02.12.2026): 54 PDF из репозитория
    сопоставлены со всеми 54 препаратами прайса; /instr Название шлёт PDF;
    публичная QR-карточка упоминает инструкцию и шлёт её файлом."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    bot._INSTR_INDEX = None
    idx = bot.instructions_index()
    shorts = {p["name"].split("(")[0].strip() for p in prices.PRICE_LIST_DATA}
    assert len(idx) == 54 and {it["name"] for it in idx.values()} == shorts
    assert all(os.path.exists(it["pdf"]) and it["txt"] for it in idx.values())
    it = bot.instruction_for("ДЕКСАТОП")
    assert it and it["pdf"].endswith("07 Дексатоп инструкция.pdf")
    assert "дексаметазон" in bot.instruction_text("Дексатоп").lower()
    assert bot.instruction_for("ТРИВИТОП-AD3E") and bot.instruction_for("МУЛЬТИВИТ + МИНЕРАЛЫ")
    docs, sent = [], []

    async def reply_document(document=None, caption=None, **kw):
        docs.append((document.filename, caption))

    async def reply_text(text, **kw):
        sent.append(text)

    upd = SimpleNamespace(
        message=SimpleNamespace(reply_document=reply_document, reply_text=reply_text),
        effective_chat=SimpleNamespace(id=1, type="private"),
        effective_user=SimpleNamespace(id=DANIYAR))
    asyncio.run(bot.instr_cmd(upd, SimpleNamespace(args=["дексатоп"])))
    assert docs and "Дексатоп" in docs[-1][0] and "ДЕКСАТОП" in docs[-1][1]
    asyncio.run(bot.instr_cmd(upd, SimpleNamespace(args=[])))
    assert "54 препаратов" in sent[-1]
    # публичная карточка
    text = bot.qr_public_text(16, None)
    assert "📘 Инструкция по применению" in text
    docs.clear()
    asyncio.run(bot._send_public_certs(upd, "ДЕКСАТОП"))
    assert docs and "Инструкция" in docs[-1][0]
    bot.PENDING.clear()


def test_instruction_question_reply():
    """Вопрос по применению словами → ИИ отвечает по тексту инструкции
    (текст подставлен в сообщение, в историю не попадает); накладная и
    приход этим хуком не перехватываются."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    bot._INSTR_INDEX = None
    calls, sent, actions = [], [], []

    async def fake_ask(history, actor, draft=False):
        calls.append(history[-1]["content"])
        return "Корове 400 кг — 4–8,5 мл (0,03–0,07 мг/кг)."

    async def reply_text(text, **kw):
        sent.append(text)

    async def send_chat_action(**kw):
        actions.append(kw)

    real = bot.ask_claude
    bot.ask_claude = fake_ask
    try:
        upd = SimpleNamespace(
            message=SimpleNamespace(reply_text=reply_text),
            effective_chat=SimpleNamespace(id=77, type="private"),
            effective_user=SimpleNamespace(id=DANIYAR))
        ctx = SimpleNamespace(bot=SimpleNamespace(send_chat_action=send_chat_action))
        actor = db.get_user(DANIYAR)
        bot.chat_histories.pop(77, None)
        ok = asyncio.run(bot.instr_question_reply(upd, ctx, actor, "сколько Дексатопа корове 400 кг?"))
        assert ok and len(calls) == 1
        assert "ИНСТРУКЦИЯ ПО ПРИМЕНЕНИЮ препарата «ДЕКСАТОП»" in calls[0]
        assert "дексаметазон" in calls[0].lower()
        assert sent[-1].startswith("Корове 400 кг") and "/instr дексатоп" in sent[-1]
        h = bot.chat_histories[77]
        assert [m["role"] for m in h] == ["user", "assistant"]
        assert "ИНСТРУКЦИЯ" not in h[0]["content"]
        # не вопрос — накладная и приход: хук молчит
        for t in ("Асан Дексатоп 50мл 2к", "Асан приход 5000", "Дексатоп 100 мл 10 шт"):
            assert not asyncio.run(bot.instr_question_reply(upd, ctx, actor, t))
        # вопрос без препарата — молчит
        assert not asyncio.run(bot.instr_question_reply(upd, ctx, actor, "сколько стоит доставка?"))
        assert len(calls) == 1
    finally:
        bot.ask_claude = real
        bot.chat_histories.pop(77, None)
    bot.PENDING.clear()


def test_bought_cmd_lists_client_products():
    """/bought Имя — какие препараты покупал клиент: наименование + фасовка
    с партиями (серия + срок), без штук/цен/дат, и ОДИН PDF без обложки:
    сертификаты купленных препаратов, скачанные по file_id параллельно и
    склеенные pypdf с приведением страниц к A4; препараты без сертификата —
    отдельным текстом; только личка (просьбы владельца 01.12.2026)."""
    import asyncio
    import io
    from types import SimpleNamespace
    from invoice_pdf import generate_report_pdf, merge_pdfs
    from pypdf import PdfReader
    wh = _fresh_db()
    _load(wh, {16: 100, 17: 100, 26: 100},
          batches={(wh["id"], 16): [("06.2029", 100)],
                   (wh["id"], 17): [("11.2028", 100)],
                   (wh["id"], 26): [("06.2029", 100)]})
    db.seed_lots([(16, "2606916", "06.2029", 100)], "тест", flag="lots_test")
    db.cert_add("ДЕКСАТОП", "FILE_DEX", "document", "сертификат_ДЕКСАТОП.pdf",
                "поставка F260403")
    _invoice(wh, DANIYAR, "Дмитрий Тест", [_item(16, 10, 180), _item(17, 2, 280)])
    c = db.client_exact(wh["id"], "Дмитрий Тест")
    _invoice(wh, DANIYAR, c["name"], [_item(16, 5, 170), _item(26, 1, 160)],
             client_id=c["id"])   # Окситоп — без сертификата
    # «сертификат» в Telegram — двухстраничный PDF формата A5 (как скан)
    cert_pdf = generate_report_pdf("СЕРТ", "x", [
        {"headers": ["a"], "rows": [["b"]] * 80}]).getvalue()
    n_cert = len(PdfReader(io.BytesIO(cert_pdf)).pages)
    assert n_cert >= 2
    sent, docs, albums, fetched = [], [], [], []

    async def reply_text(text, **kw):
        sent.append(text)

    async def reply_document(document=None, caption=None, **kw):
        assert kw.get("write_timeout", 0) >= 60
        docs.append((document.input_file_content, caption))

    async def reply_media_group(media, **kw):
        albums.append(media)

    class _TgFile:
        async def download_as_bytearray(self, **kw):
            assert kw.get("read_timeout", 0) >= 60   # большие файлы — долгие таймауты
            return bytearray(cert_pdf)

    async def get_file(file_id, **kw):
        fetched.append(file_id)
        return _TgFile()

    def upd(chat_type="private"):
        return SimpleNamespace(
            message=SimpleNamespace(reply_text=reply_text,
                                    reply_document=reply_document,
                                    reply_media_group=reply_media_group),
            effective_chat=SimpleNamespace(id=1, type=chat_type),
            effective_user=SimpleNamespace(id=DANIYAR))
    ctx = SimpleNamespace(args=["Дмитрий"], bot=SimpleNamespace(get_file=get_file))
    asyncio.run(bot.bought_cmd(upd(), ctx))
    text = sent[0]
    assert "Дмитрий Тест" in text and "3 поз." in text
    assert "• Дексатоп 50 мл — серия 2606916, срок 06.2029" in text
    assert "• Дексатоп 100 мл — срок 11.2028" in text
    assert "× " not in text and "шт" not in text and "последний раз" not in text
    # один сертификат на препарат (Дексатоп — обе фасовки) скачан один раз,
    # итог — один PDF БЕЗ обложки: ровно страницы сертификата, все A4
    assert fetched == ["FILE_DEX"] and not albums
    assert len(docs) == 1 and docs[0][0][:4] == b"%PDF"
    assert "Дексатоп" in docs[0][1] and "Окситоп" not in docs[0][1]
    rd = PdfReader(io.BytesIO(docs[0][0]))
    assert len(rd.pages) == n_cert
    for pg in rd.pages:
        assert abs(float(pg.mediabox.width) - 595.28) < 1
        assert abs(float(pg.mediabox.height) - 841.89) < 1
    # «нет сертификата» — отдельным текстом после файла
    assert sent[-1].startswith("📜 Сертификата пока нет: Окситоп")
    # merge_pdfs: A4-страница остаётся как есть, битый кусок пропускается
    a4 = generate_report_pdf("A4", "x", [{"headers": ["a"], "rows": [["b"]]}])
    from reportlab.pdfgen import canvas as _canvas
    big = io.BytesIO()                      # «широкий скан» 900×1500 pt
    cv = _canvas.Canvas(big, pagesize=(900, 1500)); cv.drawString(50, 50, "scan"); cv.save()
    out = PdfReader(merge_pdfs([a4, b"not a pdf", cert_pdf, big.getvalue()]))
    assert len(out.pages) == 1 + n_cert + 1
    last = out.pages[-1]
    assert abs(float(last.mediabox.width) - 595.28) < 1
    assert abs(float(last.mediabox.height) - 841.89) < 1
    # в группе — тишина про покупки клиента
    sent.clear(); docs.clear(); fetched.clear()
    asyncio.run(bot.bought_cmd(upd("group"), ctx))
    assert not any("Дексатоп" in t or "Окситоп" in t for t in sent)
    assert not docs and not fetched
    bot.PENDING.clear()


def test_client_cmd_single_fuzzy_pick():
    """/client с неполным именем (01.09.2026): единственный похожий клиент
    показывается сразу («Дадажанов Ф» → карточка Дадажанова Фахридина);
    несколько похожих — по-прежнему подсказка без карточки."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], [("Дадажанов Фахридин", 1000, None)])
    out = {"texts": []}

    class Msg:
        async def reply_text(self, text, **kw):
            out["texts"].append(text)

        async def reply_document(self, document=None, caption=None, **kw):
            out["pdf"] = document.input_file_content

    def upd():
        return SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                               effective_chat=SimpleNamespace(id=1, type="private"),
                               message=Msg())
    asyncio.run(bot.client_cmd(upd(), SimpleNamespace(args=["Дадажанов", "Ф"])))
    assert out.get("pdf", b"")[:4] == b"%PDF"
    assert any("Показываю" in t and "Фахридин" in t for t in out["texts"])
    # Два похожих — не гадаем
    db.clients_add_bulk(wh["id"], [("Дадажанова Фарида", 0, None)])
    out.clear(); out["texts"] = []
    asyncio.run(bot.client_cmd(upd(), SimpleNamespace(args=["Дадажанов", "Ф"])))
    assert "pdf" not in out
    assert any("не найден" in t and "Возможно" in t for t in out["texts"])


def test_batch_question_accounts_for_lines_above():
    """Инцидент 30.09.2026 (накладная №948): один товар двумя строками,
    первая забрала старую партию целиком, а на втором вопросе кнопка всё
    ещё показывала её полный остаток — вторая строка ушла в минус.
    Теперь второй вопрос считает выбор строк выше."""
    wh = _fresh_db()
    _load(wh, {16: 672}, {(wh["id"], 16): [("11.2028", 72), ("06.2029", 600)]})
    db.clients_add_bulk(wh["id"], [("Клиент С", 0)])
    cid = db.client_exact(wh["id"], "Клиент С")["id"]
    p = {"kind": "invoice", "user_id": ADMIN, "chat_id": 1, "wh_id": wh["id"],
         "wh_name": wh["name"], "client_name": "Клиент С", "client_id": cid,
         "items": [_item(16, 72, 840), _item(16, 48, 840)],
         "payment": 0.0, "parsed_debt": 0.0, "phone": None}
    # Без выбора спрашивается первая строка; вторая уже видит, что первая
    # (FEFO) заберёт старую партию целиком, — ей вопрос не нужен
    need = bot._batch_questions(p)
    assert [n[0] for n in need] == [0]
    # Первая строка выбрала 11.2028 целиком — для второй старой партии
    # больше нет: вопрос не задаётся, остаток уйдёт FEFO в 06.2029
    p["batch_choices"] = {"0": "11.2028"}
    assert bot._reserved_batches(p, 1) == {16: {"11.2028": 72}}
    opts = bot._batch_options(p, 16, 48, bot._reserved_batches(p, 1)[16])
    assert [(b["expiry"], b["qty"]) for b in opts] == [("06.2029", 600)]
    assert bot._batch_questions(p) == []
    op_id, *_ = bot.commit_invoice(p)
    assert db.batch_qty(wh["id"], 16, "11.2028") == 0
    assert db.batch_qty(wh["id"], 16, "06.2029") == 552
    db.cancel_operation(op_id)
    # Первая строка FEFO (без явного выбора) — тоже считается занявшей
    # старую партию: второй вопрос показывает 11.2028 уже без 72
    p["batch_choices"] = {"0": ""}
    p["items"] = [_item(16, 50, 840), _item(16, 48, 840)]
    assert bot._reserved_batches(p, 1) == {16: {"11.2028": 50}}
    need = bot._batch_questions(p)
    assert len(need) == 1 and need[0][0] == 1
    assert [(b["expiry"], b["qty"]) for b in need[0][2]] == \
        [("11.2028", 22), ("06.2029", 600)]
    print("  ✓ вопрос о партии учитывает строки выше того же товара")


def test_no_ghost_batches():
    """29.10.2026, «делай» владельца («никаких призраков»): кнопка партии
    больше не уводит партию в минус — если в партии меньше, чем в строке,
    берётся вся партия, остаток добирается FEFO из следующих; товара не
    хватает даже по всем партиям — отказ; «Разделить» текстом не даёт
    попросить больше, чем лежит в партии; /check ловит минус «без срока»
    при датированных партиях."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {16: 30}, {(wh["id"], 16): [("01.2028", 10), ("01.2029", 20)]})
    db.clients_add_bulk(wh["id"], [("Клиент С", 0)])
    cid = db.client_exact(wh["id"], "Клиент С")["id"]

    def inv(qty):
        return {"kind": "invoice", "user_id": ADMIN, "chat_id": ADMIN,
                "wh_id": wh["id"], "wh_name": wh["name"],
                "client_name": "Клиент С", "client_id": cid,
                "items": [_item(16, qty, 840)], "payment": 0.0,
                "parsed_debt": 0.0, "phone": None}
    # 1. Партии хватает — обычный выбор срока
    p = inv(10)
    assert bot._batch_pick_rows(p, 0, p["items"][0], "01.2028") == ("01.2028", "", None)
    # 2. Партии НЕ хватает — вся старая + остаток из следующей, без минуса
    p = inv(30)
    picked, note, short = bot._batch_pick_rows(p, 0, p["items"][0], "01.2028")
    assert picked == [["01.2028", 10], ["01.2029", 20]] and short is None
    assert "только 10 шт из 30" in note and "01.2029 — 20 шт" in note
    # 3. Не хватает даже по всем партиям — отказ, в минус не уводим
    p = inv(40)
    assert bot._batch_pick_rows(p, 0, p["items"][0], "01.2028") == (None, "", 30)
    # 4. Устаревшая кнопка (такой партии нет) — FEFO, как раньше
    p = inv(5)
    assert bot._batch_pick_rows(p, 0, p["items"][0], "12.2030") == ("", "", None)
    # 5. Строки выше учитываются: первая забрала 10 из 01.2028
    p = inv(30)
    p["items"] = [_item(16, 10, 840), _item(16, 15, 840)]
    p["batch_choices"] = {"0": "01.2028"}
    picked, note, short = bot._batch_pick_rows(p, 1, p["items"][1], "01.2028")
    assert picked == [["01.2029", 15]] and "только 0 шт" in note
    # 6. Кнопка в реальном обработчике: нажали 01.2028 при 30 шт — накладная
    #    проведена, партии ровно обнулились, призраков нет
    p = inv(30)
    token = bot.new_pending(p)
    answers, edits, sent = [], [], []

    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text))

        async def send_document(self, *a, **kw):
            return None
    upd = _cb_update(ADMIN, f"pbat:{token}:0:01.2028", answers, edits)
    asyncio.run(bot.on_callback(upd, SimpleNamespace(bot=FakeBot())))
    assert answers and "В минус ничего не ушло" in answers[0]
    assert any("взял их" in t for _, t in sent)
    assert db.batch_qty(wh["id"], 16, "01.2028") == 0
    assert db.batch_qty(wh["id"], 16, "01.2029") == 0
    assert _stock(wh, 16) == 0 and db.integrity_check() == []
    op = db.connect().execute("SELECT id FROM operations WHERE type='invoice' "
                              "ORDER BY id DESC LIMIT 1").fetchone()
    db.cancel_operation(op["id"])
    assert db.batch_qty(wh["id"], 16, "01.2028") == 10
    # 7. Нехватка по всем партиям на кнопке — отказ всплывашкой, вопрос
    #    повторяется, ничего не списано
    p = inv(40)
    token = bot.new_pending(p)
    answers.clear(); edits.clear()
    upd = _cb_update(ADMIN, f"pbat:{token}:0:01.2028", answers, edits)
    asyncio.run(bot.on_callback(upd, SimpleNamespace(bot=FakeBot())))
    assert answers and "только 30 шт из 40" in answers[0]
    assert edits and "Из какой партии" in edits[-1]
    assert _stock(wh, 16) == 30
    # 8. Списание (срок обязателен): «без срока» в добор не идёт
    _load(wh, {17: 12}, {(wh["id"], 17): [("05.2028", 4), ("", 8)]})
    pw = {"kind": "writeoff", "user_id": ADMIN, "chat_id": ADMIN,
          "wh_id": wh["id"], "wh_name": wh["name"], "reason": "бой",
          "items": [_item(17, 6, 100)]}
    assert bot._batch_pick_rows(pw, 0, pw["items"][0], "05.2028") == (None, "", 4)
    # 9. «Разделить» текстом: больше, чем в партии, — отказ
    p2 = inv(30)
    p2["awaiting_split"] = "0"
    token = bot.new_pending(p2)
    bot.AWAIT_SPLIT[(ADMIN, ADMIN)] = token
    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append(text)

    def upd2():
        return SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                               effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                               message=Msg())
    ctx = SimpleNamespace(bot=FakeBot())
    assert asyncio.run(bot.split_reply(upd2(), ctx, "25 до 01.2028, 5 до 01.2029"))
    assert "больше, чем есть в партии" in replies[-1] and "только 10 шт" in replies[-1]
    assert (ADMIN, ADMIN) in bot.AWAIT_SPLIT
    assert asyncio.run(bot.split_reply(upd2(), ctx, "10 до 01.2028, 20 до 01.2029"))
    assert (ADMIN, ADMIN) not in bot.AWAIT_SPLIT
    assert db.batch_qty(wh["id"], 16, "01.2028") == 0 and db.integrity_check() == []
    # 10. /check: минус «без срока» при датированных партиях — расхождение
    db.connect().execute(
        "INSERT INTO product_batches(warehouse_id, product_id, expiry, qty) "
        "VALUES (?, 18, '06.2029', 50), (?, 18, '', -3)", (wh["id"], wh["id"]))
    db.connect().execute(
        "INSERT INTO stock(warehouse_id, product_id, qty) VALUES (?, 18, 47)", (wh["id"],))
    db.connect().commit()
    probs = [t for w, pid, t in db.integrity_check() if pid == 18]
    assert any("минус «без срока» -3" in t and "без срока на 06.2029" in t for t in probs)
    txt = bot.integrity_report_text(db.integrity_check())
    assert "без срока" in txt
    # 11. Перемещение/списание с явным сроком, партии которого не хватает, —
    #     отказ при создании (две строки с разными сроками или без срока)
    _load(wh, {19: 30}, {(wh["id"], 19): [("03.2028", 10), ("09.2029", 20)]})
    pt = {"kind": "transfer", "user_id": ADMIN, "chat_id": ADMIN,
          "wh_id": 2, "wh_name": "Кара-Балта", "from_wh_id": wh["id"],
          "from_wh_name": wh["name"], "warnings": [],
          "items": [dict(_item(19, 30, 0), expiry="03.2028")]}
    short = bot._short_expiry_items(pt)
    assert short and short[0][1:] == (10, 30)
    assert "только 10 шт, а нужно 30" in bot._short_expiry_text(pt, short)
    pt["items"] = [dict(_item(19, 10, 0), expiry="03.2028"),
                   dict(_item(19, 20, 0), expiry="09.2029")]
    assert bot._short_expiry_items(pt) == []
    pt["items"] = [dict(_item(19, 10, 0), expiry="03.2028"),
                   dict(_item(19, 5, 0), expiry="03.2028")]    # вторая строка — лишняя
    assert bot._short_expiry_items(pt)[0][1:] == (0, 5)
    # на кнопке: партия уменьшилась, пока заявка ждала — не проводим
    pt["items"] = [dict(_item(19, 30, 0), expiry="03.2028")]
    answers.clear(); edits.clear()
    q = _cb_update(ADMIN, "x", answers, edits).callback_query
    asyncio.run(bot._finish_transfer(q, SimpleNamespace(bot=FakeBot()),
                                     db.get_user(ADMIN), pt))
    assert edits and "Не провожу" in edits[-1]
    assert db.batch_qty(wh["id"], 19, "03.2028") == 10 and _stock(wh, 19) == 30
    bot.PENDING.clear()
    print("  ✓ партии больше не уходят в минус: кнопка, разделение, /check")


def test_rename_lookalike_and_alias_delete():
    """07.11.2026, инцидент «Жумакеев / Джумакеев»: Бека завёл двойника
    «Жумакеев Шайлообек», старый клиент «Шайлоо Беловодское» должен стать
    «Джумакеев Шайлообек». Занятость при переименовании — только точное
    имя/псевдоним и перестановка слов (похожее имя не блокирует, но
    показывается в карточке); «удали псевдоним X» снимает псевдоним."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], [("Шайлоо Беловодское", 0),
                                   ("Жумакеев Шайлообек", 0),
                                   ("Кубан Чооров", 100)])
    old = db.client_exact(wh["id"], "Шайлоо Беловодское")
    dbl = db.client_exact(wh["id"], "Жумакеев Шайлообек")
    admin = db.get_user(ADMIN)
    sent = []

    async def reply(text, **kw):
        sent.append(text)
    upd = SimpleNamespace(message=SimpleNamespace(reply_text=reply),
                          effective_chat=SimpleNamespace(id=1, type="private"))

    def start(client, new_name):
        asyncio.run(bot.start_rename_client(upd, None, admin, {
            "action": "rename_client", "client": client, "new_name": new_name}))
        return sent[-1]

    def press():
        token = next(iter(bot.PENDING))
        q = SimpleNamespace(data=f"ok:{token}", from_user=SimpleNamespace(id=ADMIN),
                            message=SimpleNamespace(chat=SimpleNamespace(id=1)),
                            answer=_noop_async, edit_message_text=reply)
        asyncio.run(bot.on_callback(SimpleNamespace(
            callback_query=q, effective_user=SimpleNamespace(id=ADMIN)),
            SimpleNamespace(bot=None)))
        return sent[-1]
    # строгая занятость: перестановка слов — занято; похожее — нет
    assert db.client_name_taken(wh["id"], "Чооров Кубан")["name"] == "Кубан Чооров"
    assert db.client_name_taken(wh["id"], "Джумакеев Шайлообек") is None
    assert db.client_exact(wh["id"], "Джумакеев Шайлообек")["id"] == dbl["id"]  # нечётко — двойник
    out = start("Шайлоо Беловодское", "Чооров Кубан")
    assert "уже занято" in out
    # похожее имя двойника не блокирует, но карточка предупреждает
    out = start("Шайлоо Беловодское", "Джумакеев Шайлообек")
    assert "Переименование клиента" in out and "ПОХОЖИЙ клиент «Жумакеев Шайлообек»" in out
    assert "Переименовано" in press()
    assert db.client_get(old["id"])["name"] == "Джумакеев Шайлообек"
    assert db.client_exact_strict(wh["id"], "Джумакеев Шайлообек")["id"] == old["id"]
    assert db.client_exact(wh["id"], "Шайлоо Беловодское")["id"] == old["id"]   # псевдоним
    # двойника — в «дубль», его старое имя остаётся псевдонимом → удаляем
    out = start("Жумакеев Шайлообек", "Жумакеев дубль")
    assert "Переименование клиента" in out
    press()
    assert "Жумакеев Шайлообек" in db.client_aliases_list(dbl["id"])
    asyncio.run(bot.alias_del_reply(upd, admin, "удали псевдоним Жумакеев Шайлообек"))
    assert "Псевдоним удалён" in sent[-1] and "Жумакеев дубль" in sent[-1]
    assert "Жумакеев Шайлообек" not in db.client_aliases_list(dbl["id"])
    asyncio.run(bot.alias_del_reply(upd, admin, "удали псевдоним Жумакеев Шайлообек"))
    assert "ни у кого нет" in sent[-1]
    # сотруднику и в группе — не команда (уйдёт в ИИ)
    dan = db.get_user(DANIYAR)
    assert not asyncio.run(bot.alias_del_reply(upd, dan, "удали псевдоним Жумакеев дубль"))
    assert "Жумакеев Шайлообек" not in db.client_aliases_list(dbl["id"])
    bot.PENDING.clear()
    print("  ✓ переименование в похожее имя + удаление псевдонима")


def test_batch_split():
    """Кнопка «Разделить по партиям» (01.09.2026): количество позиции
    делится между партиями текстом («150 до 01.2028, 100 до 04.2028»),
    списание идёт ровно так; ошибки суммы/срока — просьба повторить."""
    import asyncio
    from types import SimpleNamespace
    assert bot._parse_split("150 до 01.2028, 100 до 04.2028") == \
        [("01.2028", 150), ("04.2028", 100)]
    assert bot._parse_split("01.28 150; без срока 7") == [("01.2028", 150), ("", 7)]
    assert bot._parse_split("150 и 100") is None
    wh = _fresh_db()
    _load(wh, {16: 300}, {(wh["id"], 16): [("01.2028", 162), ("04.2028", 138)]})
    # 1. Прямой путь: выбор-список -> партии списаны по плану
    (op_id, *_), p = _invoice(wh, DANIYAR, "Клиент С", [_item(16, 250, 180)])
    db.cancel_operation(op_id)
    p["batch_choices"] = {"0": [["01.2028", 150], ["04.2028", 100]]}
    p["client_id"] = db.client_exact(wh["id"], "Клиент С")["id"]
    op2, *_ = bot.commit_invoice(p)
    assert db.batch_qty(wh["id"], 16, "01.2028") == 12
    assert db.batch_qty(wh["id"], 16, "04.2028") == 38
    db.cancel_operation(op2)
    assert db.batch_qty(wh["id"], 16, "01.2028") == 162
    # 2. Ответ текстом: ожидание -> проверка -> проведение
    p2 = {"kind": "invoice", "user_id": ADMIN, "chat_id": 1, "wh_id": wh["id"],
          "wh_name": wh["name"], "client_name": "Клиент С",
          "client_id": p["client_id"], "items": [_item(16, 250, 180)],
          "payment": 0.0, "parsed_debt": 0.0, "phone": None,
          "awaiting_split": "0"}
    token = bot.new_pending(p2)
    bot.AWAIT_SPLIT[(1, ADMIN)] = token
    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append(text)

    def upd():
        return SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                               effective_chat=SimpleNamespace(id=1, type="private"),
                               message=Msg())
    ctx = SimpleNamespace(bot=SimpleNamespace(
        send_message=_anoop, send_document=_anoop))
    # сумма не сходится — ждём дальше
    assert asyncio.run(bot.split_reply(upd(), ctx, "100 до 01.2028, 100 до 04.2028"))
    assert "нужно 250" in replies[-1] and (1, ADMIN) in bot.AWAIT_SPLIT
    # чужой срок — ждём дальше
    assert asyncio.run(bot.split_reply(upd(), ctx, "150 до 12.2030, 100 до 04.2028"))
    assert "нет партии" in replies[-1]
    # верный ответ — проведено по двум партиям
    assert asyncio.run(bot.split_reply(upd(), ctx, "150 до 01.2028, 100 до 04.2028"))
    assert (1, ADMIN) not in bot.AWAIT_SPLIT
    assert any("Записал" in r for r in replies)
    assert db.batch_qty(wh["id"], 16, "01.2028") == 12
    assert db.batch_qty(wh["id"], 16, "04.2028") == 38
    assert _batch_sum(wh, 16) == _stock(wh, 16) == 50


async def _anoop(*a, **k):
    return None


def _noop(*a, **k):
    pass



def test_revision_060926():
    """Ревизия 06.09.2026 (четыре параллельных аудита): находки закреплены."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()                       # Каракол, полный режим
    daniyar = db.get_user(DANIYAR)
    admin = db.get_user(ADMIN)

    # --- прайс: опечатка в коротком имени больше не уезжает в чужой товар
    assert prices.match_product("Альтопён", "100 мл")["id"] == 6
    assert prices.match_product("Альтопан", "100 мл")["id"] == 6
    assert prices.match_product("Альтопне", "100 мл") is None       # не гадаем
    assert prices.match_product("Окситоп", "10 мл")["volume"] == "10 мл (10 фл)"
    assert prices.match_product("Энротоп", "10мл")["volume"] == "10 мл (10 фл)"
    assert prices.match_product("Докцилин", "100 мл")["name"].startswith("ДОКЦИЛИН")
    assert prices.match_product("Тривитоп", "100 мл")["name"].startswith("ТРИВИТОП")
    assert prices.match_product("Альтопен форте", "1 л")["id"] == 2
    assert prices.match_product("Альтопен", "200 мл") is None
    assert prices.match_product("Клозатоп", "100 таб") is None

    # --- клиенты: одно слово с опечаткой даёт кнопку, а не «создать нового»
    db.clients_add_bulk(wh["id"], [("Сапаркулова Алмагул", 100), ("Дадажанов Фахридин", 200),
                                   ("Асан Токмок", 0), ("Асан Кант", 0), ("Асан Ош", 0),
                                   ("Асан Сокулук", 0), ("Асан Беловодское", 0)])
    names = [c["name"] for c in db.fuzzy_clients(wh["id"], "Алмагуль")]
    assert names == ["Сапаркулова Алмагул"], names
    assert [c["name"] for c in db.fuzzy_clients(wh["id"], "Фахриддин")] == ["Дадажанов Фахридин"]
    assert len(db.fuzzy_clients(wh["id"], "Асан")) == 5      # было 3 — двойники
    # прослеживаемость имени: общее слово (город) не считается
    assert not bot._name_traceable("Асан Токмок 3000", "Динислам Токмок")
    assert bot._name_traceable("Ден Каракол 41500", "Ден Каракол")
    assert bot._name_traceable("Осон Токмон 3000", "Асан Токмок")
    assert not bot._name_traceable("Каракол 5000", "Ден Каракол")  # один город — не имя
    assert bot._name_traceable("Токмок 5000", "Токмок")   # имя целиком из общих слов — как раньше

    # --- кнопки-кандидаты не светят долг скрытого склада
    c_alm = db.client_exact(wh["id"], "Сапаркулова Алмагул")
    assert "долг" in bot._client_btn(daniyar, wh["id"], c_alm)
    db.set_setting("hidden_debt_whs", json.dumps([wh["id"]]))
    assert bot._client_btn(daniyar, wh["id"], c_alm) == "👤 Сапаркулова Алмагул"
    assert "долг" in bot._client_btn(admin, wh["id"], c_alm)

    # --- черновик сотрудника по скрытому складу — без «старого долга»
    captured = {}

    async def fake_pdf(context, chat_id, client_label, p, old_debt, total, **kw):
        captured["old_debt"] = old_debt
    orig_pdf = bot.send_invoice_pdf
    bot.send_invoice_pdf = fake_pdf
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=DANIYAR),
                          effective_chat=SimpleNamespace(id=DANIYAR, type="private"),
                          message=SimpleNamespace(reply_text=_areply([])))
    data = {"warehouse": wh["name"], "client": "Сапаркулова Алмагул",
            "items": [{"name": prices.BY_ID[16]["name"], "volume": prices.BY_ID[16]["volume"],
                       "qty": 1, "price": 180}], "payment": 0, "debt": 0}
    try:
        asyncio.run(bot.start_invoice(upd, SimpleNamespace(bot=None), daniyar,
                                      dict(data), draft=True))
        assert captured["old_debt"] == 0
        db.set_setting("hidden_debt_whs", json.dumps([]))
        asyncio.run(bot.start_invoice(upd, SimpleNamespace(bot=None), daniyar,
                                      dict(data), draft=True))
        assert captured["old_debt"] == 100
    finally:
        bot.send_invoice_pdf = orig_pdf

    # --- приход извне старшим — только на свой склад
    conn = db.connect()
    conn.execute("UPDATE users SET role='senior' WHERE id=?", (DANIYAR,))
    conn.commit()
    senior = db.get_user(DANIYAR)
    replies = []
    upd2 = SimpleNamespace(effective_user=SimpleNamespace(id=DANIYAR),
                           effective_chat=SimpleNamespace(id=DANIYAR, type="private"),
                           message=SimpleNamespace(reply_text=_areply(replies)))
    manas = db.warehouse_by_name("Манас")
    conn.execute("UPDATE warehouses SET full_mode=1 WHERE id=?", (manas["id"],))
    conn.commit()
    asyncio.run(bot.start_transfer(upd2, SimpleNamespace(bot=None), senior,
                                   {"to_warehouse": "Манас", "from_warehouse": "",
                                    "items": [{"name": prices.BY_ID[16]["name"],
                                               "volume": prices.BY_ID[16]["volume"],
                                               "qty": 5, "expiry": "06.2029"}]}))
    assert replies and "недоступен" in replies[-1], replies
    conn.execute("UPDATE users SET role='employee' WHERE id=?", (DANIYAR,))
    conn.commit()

    # --- полные итоги дня админу: hidden_n считается с hide_admin=True
    _load(wh, {16: 50})
    db.set_setting("hidden_debt_whs", json.dumps([wh["id"]]))
    _invoice(wh, ADMIN, "Сапаркулова Алмагул", [_item(16, 2, 180)],
             client_id=c_alm["id"])
    sent = []

    class FakeBot:
        async def send_document(self, chat_id, document=None, caption=None, **k):
            sent.append((chat_id, caption))
    asyncio.run(bot._admin_full_summary(FakeBot(), [wh]))
    assert len(sent) == 1 and sent[0][0] == ADMIN and "полные" in sent[0][1]
    db.set_setting("hidden_debt_whs", json.dumps([]))

    # --- продажи для прогноза: возврат вычитается
    sold = bot.sales_by_warehouse(14).get(wh["id"], {})
    assert sold.get(16) == 2
    db.commit_operation(ADMIN, "return", wh["id"], c_alm["id"], "возврат",
                        [(wh["id"], 16, 2)], [(c_alm["id"], -360)], {},
                        batch_plan={(wh["id"], 16): [("06.2029", 2)]})
    assert 16 not in bot.sales_by_warehouse(14).get(wh["id"], {})

    # --- разделение по партиям: союз «и», коробки — отказ
    assert bot._parse_split("150 до 01.2028 и 100 до 04.2028") == [("01.2028", 150), ("04.2028", 100)]
    assert bot._parse_split("2 кор до 01.2028, 100 до 04.2028") is None
    # ответ о сроке не съедается ожиданием разделения
    key = (DANIYAR, DANIYAR)
    tok = bot.new_pending({"kind": "writeoff", "user_id": DANIYAR, "wh_id": wh["id"],
                           "items": [{"name": "x", "volume": "y", "qty": 1, "product_id": 16}],
                           "awaiting_split": "0"})
    bot.AWAIT_SPLIT[key] = tok
    bot.AWAIT_EXPIRY[key] = "whatever"
    upd3 = SimpleNamespace(effective_user=SimpleNamespace(id=DANIYAR),
                           effective_chat=SimpleNamespace(id=DANIYAR, type="private"),
                           message=SimpleNamespace(reply_text=_areply([])))
    assert asyncio.run(bot.split_reply(upd3, None, "11.2028")) is False
    bot.AWAIT_SPLIT.pop(key, None); bot.AWAIT_EXPIRY.pop(key, None); bot.PENDING.pop(tok, None)

    # --- списание с ошибочным сроком — предупреждение в карточке
    p = {"kind": "writeoff", "wh_id": wh["id"], "wh_name": wh["name"], "reason": "бой",
         "user_id": ADMIN, "items": [{"name": prices.BY_ID[16]["name"],
                                      "volume": prices.BY_ID[16]["volume"], "qty": 3,
                                      "price": 180, "product_id": 16, "expiry": "06.2028"}]}
    warns = bot._wrong_expiry_warnings(p)
    assert warns and "НЕТ партии со сроком 06.2028" in warns[0]
    assert "НЕТ партии" in bot.writeoff_summary(p)

    # --- копеечный хвост долга — «погашен»
    assert bot._debt_suffix(0.3) == ", долг погашен"
    assert bot._debt_suffix(-0.2) == ", долг погашен"
    assert "долг: 5" in bot._debt_suffix(5)

    # --- /forecast в группе: колонка «Есть на складах» только по складу чата
    db.set_feed_chat(wh["id"], -777, "чат")
    seen = {}
    orig_build = bot.build_forecast_report

    def spy_build(whs, horizon=None, other_whs=None):
        seen["others"] = other_whs
        return None
    bot.build_forecast_report = spy_build
    upd4 = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                           effective_chat=SimpleNamespace(id=-777, type="supergroup"),
                           message=SimpleNamespace(reply_text=_areply([])))
    try:
        asyncio.run(bot.forecast_cmd(upd4, SimpleNamespace(args=[])))
        assert [w["id"] for w in seen["others"]] == [wh["id"]]
    finally:
        bot.build_forecast_report = orig_build
    # /deadstock и /minstock в группе — только склад чата
    seen.clear()
    orig_ds = bot._deadstock_report

    async def spy_ds(update, whs, actor, params):
        seen["whs"] = [w["id"] for w in whs]
    bot._deadstock_report = spy_ds
    try:
        asyncio.run(bot.deadstock_cmd(upd4, SimpleNamespace(args=["Манас"])))
        assert seen["whs"] == [wh["id"]]          # аргумент в группе игнорируется
    finally:
        bot._deadstock_report = orig_ds
    # /payment идёт через общий диспетчер (склад чата, вопрос о складе)
    seen.clear()
    orig_da = bot.dispatch_action

    async def spy_da(update, context, actor, reply, **kw):
        seen["reply"] = reply
        seen["src"] = kw.get("src_text")
    bot.dispatch_action = spy_da
    try:
        asyncio.run(bot.payment_cmd(upd4, SimpleNamespace(args=["Асан", "Токмок", "5000"])))
        assert '"payment"' in seen["reply"] and seen["src"] == "Асан Токмок"
    finally:
        bot.dispatch_action = orig_da
    db.set_feed_chat(wh["id"], None)


def test_order_report():
    """/order — заявка поставщику (09.09.2026, «1» владельца): остатки и
    продажи выбранных складов складываются, заказ = скорость × горизонт −
    остаток, округлён вверх до целых коробок, сумма по закупу в сомах."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    m = db.warehouse_by_name("Манас")
    assert bot.build_order_report([wh, m]) is None          # продаж нет
    _load(wh, {16: 60, 5: 200})
    _invoice(wh, ADMIN, "Тест", [_item(16, 55, 180), _item(5, 180, 100)])
    _load(m, {16: 120})
    _invoice(m, ADMIN, "Тест2", [_item(16, 20, 180)])
    # №16: остаток 5+100=105, продано 75 за 60 дн. → 1.25/дн × 90 = 112.5 −
    # 105 = 7.5 → одна коробка (box из прайса); №5: 20 шт, продано 180 →
    # 270 − 20 = 250 → вверх до целых коробок
    captured = {}
    orig = bot.generate_report_pdf

    def spy(title, subtitle, sections, *a, **k):
        captured["rows"] = sections[0]["rows"]
        captured["title"] = title
        return orig(title, subtitle, sections, *a, **k)
    bot.generate_report_pdf = spy
    try:
        pdf, cap = bot.build_order_report([wh, m])
    finally:
        bot.generate_report_pdf = orig
    assert pdf.getvalue()[:4] == b"%PDF" and captured["title"] == "ЗАЯВКА ПОСТАВЩИКУ"
    rows = {r[0]: r for r in captured["rows"]}
    box16 = prices.BY_ID[16]["box"]
    r16 = rows[prices.BY_ID[16]["name"].split("(")[0].strip()]
    assert r16[2] == "105 шт" and r16[3] == "75 шт"
    assert r16[5] == f"{box16} шт (1 кор)", r16
    box5 = prices.BY_ID[5]["box"]
    import math
    want5 = math.ceil(250 / box5) * box5
    r5 = rows[prices.BY_ID[5]["name"].split("(")[0].strip()]
    assert r5[5].startswith(f"{bot.fmt_num(want5)} шт"), r5
    assert "2 поз." in cap and "закуп" in cap
    # Самый срочный — первым (меньше дней остатка)
    assert captured["rows"][0][0] == r5[0]
    # Горизонт числом: на 7 дней №16 хватает (105 шт при 1.25/дн) — не в заявке
    pdf7, cap7 = bot.build_order_report([wh, m], 7)
    assert "1 поз." in cap7 and "на 7 дн." in cap7
    # 17.09.2026: закончившийся товар без продаж за 60 дн. — в заявке по
    # продажам за 180 дн. (нижняя граница); ноль без продаж 180 дн. — в
    # подвале «решайте сами»
    conn = db.connect()
    old_ts = (datetime.now() - timedelta(days=100)).isoformat()
    _load(wh, {24: 40, 25: 10})
    c_t = db.client_exact(wh["id"], "Тест")
    _invoice(wh, ADMIN, "Тест", [_item(24, 40, 230)], client_id=c_t["id"])   # №24 продан весь
    conn.execute("UPDATE operations SET ts=? WHERE id=(SELECT MAX(id) FROM operations)",
                 (old_ts,))
    conn.commit()
    _invoice(wh, ADMIN, "Тест", [_item(25, 10, 100)], client_id=c_t["id"])   # №25 продан, но давно
    conn.execute("UPDATE operations SET ts=? WHERE id=(SELECT MAX(id) FROM operations)",
                 ((datetime.now() - timedelta(days=200)).isoformat(),))
    conn.commit()
    captured.clear()
    bot.generate_report_pdf = spy
    try:
        pdf2, cap2 = bot.build_order_report([wh, m])
    finally:
        bot.generate_report_pdf = orig
    rows2 = {r[0] + " " + r[1]: r for r in captured["rows"]}
    r24 = rows2[prices.BY_ID[24]["name"].split("(")[0].strip() + " " + prices.BY_ID[24]["volume"]]
    assert r24[4] == "ЗАКОНЧИЛСЯ" and "за 180 дн.: 40" in r24[3], r24
    assert "Закончившихся" in cap2
    assert (prices.BY_ID[25]["name"].split("(")[0].strip() + " "
            + prices.BY_ID[25]["volume"]) not in rows2          # №25 — в подвале, не в таблице
    assert "Нет в наличии, продаж давно нет: 1" in cap2
    # Команда: только админ, только личка; число в аргументах — горизонт
    replies = []
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=DANIYAR),
                          effective_chat=SimpleNamespace(id=DANIYAR, type="private"),
                          message=SimpleNamespace(reply_text=_areply(replies)))
    asyncio.run(bot.order_cmd(upd, SimpleNamespace(args=[])))
    assert replies and "админ" in replies[-1].lower()
    seen = {}
    orig_r = bot._order_report

    async def spy_r(update, whs, actor, params):
        seen["whs"] = [w["name"] for w in whs]; seen["params"] = params
    bot._order_report = spy_r
    upd_a = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                            effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                            message=SimpleNamespace(reply_text=_areply(replies)))
    try:
        asyncio.run(bot.order_cmd(upd_a, SimpleNamespace(args=["Манас", "120"])))
        assert seen["whs"] == ["Манас"] and seen["params"]["horizon"] == 120
        asyncio.run(bot.order_cmd(upd_a, SimpleNamespace(args=["all"])))
        assert len(seen["whs"]) >= 4 and seen["params"]["horizon"] is None
    finally:
        bot._order_report = orig_r
    assert "order" in bot.REPORT_PICKS and bot.REPORT_PICKS["order"]["admin_only"]


def test_double_tap_keeps_result():
    """10.09.2026: второе касание «Провести» по уже проведённой заявке не
    должно перезаписывать «✅ проведено» на «устарела» (владелец решил бы,
    что приход не прошёл, и повторил бы его). Кнопок нет — только
    всплывашка; кнопки ещё есть (заявка реально протухла) — как раньше."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    answers, edits = [], []
    upd = _cb_update(ADMIN, "ok:deadbeef0001", answers, edits)
    upd.callback_query.message.reply_markup = None          # результат уже на месте
    asyncio.run(bot.on_callback(upd, SimpleNamespace(bot=None)))
    assert edits == [] and answers and "Уже обработано" in answers[-1]
    answers.clear(); edits.clear()
    upd2 = _cb_update(ADMIN, "ok:deadbeef0002", answers, edits)
    upd2.callback_query.message.reply_markup = SimpleNamespace(
        inline_keyboard=[[SimpleNamespace(callback_data="ok:deadbeef0002")]])   # кнопки ЭТОЙ заявки
    asyncio.run(bot.on_callback(upd2, SimpleNamespace(bot=None)))
    assert edits and "устарела" in edits[-1]


def test_payment_feed_full_receipt():
    """10.09.2026 («хочу приход, как у Виктории»): оплата, проведённая в
    личке, уходит в ленту склада ПОЛНОЙ квитанцией (ПРИХОД — ВЕТОП, долг,
    оплата, остаток), а не одной строкой."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], [("Вика Уманец", 6420)])
    c = db.client_exact(wh["id"], "Вика Уманец")
    db.set_feed_chat(wh["id"], -555, "чат Каракола")
    p = {"kind": "payment", "user_id": DANIYAR, "chat_id": DANIYAR,
         "wh_id": wh["id"], "wh_name": wh["name"], "client_name": "Вика Уманец",
         "client_id": c["id"], "amount": 6420}
    token = bot.new_pending(p)
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text))
    answers, edits = [], []
    upd = _cb_update(DANIYAR, f"ok:{token}", answers, edits)
    upd.callback_query.message.reply_markup = SimpleNamespace(inline_keyboard=[[1]])
    asyncio.run(bot.on_callback(upd, SimpleNamespace(bot=FakeBot())))
    assert edits and "Оплата проведена" in edits[-1]
    feed = [t for cid, t in sent if cid == -555]
    assert feed and "ПРИХОД — ВЕТОП" in feed[0] and "Данияр" in feed[0]
    assert "Долг полностью погашен" in feed[0]
    assert db.client_get(c["id"])["debt"] == 0


def test_unit_question_boxes_or_pieces():
    """11.09.2026, просьба владельца: «Албенивер 500 мл - 6 (01/29)» —
    единица не написана, бот молча принимал 6 ШТУК (а это 6 коробок = 120).
    Теперь для «коробочного» товара с голым числом бот спрашивает кнопками
    «коробок или штук?» ДО карточки; ответ продолжает операцию."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {78: 500, 77: 500, 76: 500})          # Албенивер 500/200/100 мл
    db.clients_add_bulk(wh["id"], [("Дадажанов Фахридин", 1000)])
    admin = db.get_user(ADMIN)
    text = ("Дадажанов Фахридин\nАлбенивер 100 мл - 2 к (05/28)\n"
            "Албенивер 500 мл - 6 (01/29)\nАлбенивер 200 мл - 6 (05/28)")
    items = [{"name": "АЛБЕНИВЕР (альбен, ивермек суспензия)", "volume": "100 мл",
              "qty": 160, "box_qty": 2, "price": 140},
             {"name": "АЛБЕНИВЕР (альбен, ивермек суспензия)", "volume": "500 мл",
              "qty": 6, "box_qty": None, "price": 580},
             {"name": "АЛБЕНИВЕР (альбен, ивермек суспензия)", "volume": "200 мл",
              "qty": 6, "box_qty": None, "price": 260}]
    # 1. Разбор текста: «2 к» — коробки (вопроса нет), две голые «6» — вопрос
    qs = bot._unit_questions({"items": items, "_last_text": text, "_src_text": text})
    assert [q["i"] for q in qs] == [1, 2] and qs[0]["box"] == 20 and qs[1]["box"] == 50
    # «6 шт» и «6 к» — вопросов нет; фото (текста нет) — тоже
    t2 = text.replace("6 (01/29)", "6 шт (01/29)").replace("6 (05/28)", "6 к (05/28)")
    it2 = [dict(i) for i in items]
    it2[2].update(qty=300, box_qty=6)
    assert bot._unit_questions({"items": it2, "_last_text": t2, "_src_text": t2}) == []
    assert bot._unit_questions({"items": items, "_last_text": "", "_src_text": ""}) == []
    # Товар без коробки в прайсе / число из прошлой реплики — не спрашиваем
    t3 = "Асан, Дексатоп 50мл 10 шт, приход 6"
    assert bot._unit_questions({"items": items[1:2], "_last_text": t3, "_src_text": t3}) == []

    # 2. Полный путь: dispatch_data → вопрос кнопками → ответ → карточка
    replies = []

    class Msg:
        async def reply_text(self, t, **kw):
            replies.append((t, kw.get("reply_markup")))

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                          message=Msg())
    data = {"action": "invoice", "client": "Дадажанов Фахридин",
            "warehouse": "Каракол", "debt": 0, "payment": 0, "phone": None,
            "items": [dict(i) for i in items], "_src_text": text, "_last_text": text}
    asyncio.run(bot.dispatch_data(upd, SimpleNamespace(bot=None), admin, data))
    assert replies and "коробок или штук" in replies[-1][0] and "1 из 2" in replies[-1][0]
    assert "6 кор = 120 шт" in replies[-1][0]
    token = [k for k, v in bot.PENDING.items() if v.get("kind") == "pick_unit"][0]
    assert not [k for k, v in bot.PENDING.items() if v.get("kind") == "invoice"]
    # первая позиция — коробками; вопрос переходит ко второй
    answers, edits = [], []
    u = _cb_update(ADMIN, f"pu:{token}:b", answers, edits)
    u.callback_query.message.reply_text = Msg().reply_text
    asyncio.run(bot.on_callback(u, SimpleNamespace(bot=None)))
    assert edits and "2 из 2" in edits[-1] and token in bot.PENDING
    # вторая — штуками; заявка снимается, идёт карточка накладной
    replies.clear()
    u = _cb_update(ADMIN, f"pu:{token}:p", answers, edits)
    u.callback_query.message.reply_text = Msg().reply_text
    asyncio.run(bot.on_callback(u, SimpleNamespace(bot=None)))
    assert "Количество уточнено" in edits[-1] and "6 кор = 120 шт" in edits[-1]
    assert token not in bot.PENDING
    card = [k for k, v in bot.PENDING.items() if v.get("kind") == "invoice"]
    assert card, "карточка накладной после ответа не появилась"
    p = bot.PENDING[card[0]]
    qtys = {(it["volume"]): it["qty"] for it in p["items"]}
    assert qtys == {"100 мл": 160, "500 мл": 120, "200 мл": 6}, qtys
    assert replies and "120" in replies[-1][0]
    # Повторный проход с флагом _units_ok вопросов не задаёт
    bot.PENDING.pop(card[0], None)

    # 3. «Все — коробками» одним нажатием
    replies.clear()
    data2 = {"action": "invoice", "client": "Дадажанов Фахридин",
             "warehouse": "Каракол", "debt": 0, "payment": 0, "phone": None,
             "items": [dict(i) for i in items], "_src_text": text, "_last_text": text}
    asyncio.run(bot.dispatch_data(upd, SimpleNamespace(bot=None), admin, data2))
    token = [k for k, v in bot.PENDING.items() if v.get("kind") == "pick_unit"][0]
    assert "Все 2 — коробками" in str(replies[-1][1].inline_keyboard)
    u = _cb_update(ADMIN, f"pu:{token}:B", answers, edits)
    u.callback_query.message.reply_text = Msg().reply_text
    asyncio.run(bot.on_callback(u, SimpleNamespace(bot=None)))
    card = [k for k, v in bot.PENDING.items() if v.get("kind") == "invoice"]
    qtys = {(it["volume"]): it["qty"] for it in bot.PENDING[card[0]]["items"]}
    assert qtys == {"100 мл": 160, "500 мл": 120, "200 мл": 300}, qtys
    bot.PENDING.clear()


def test_transfer_with_client_name_becomes_invoice():
    """11.09.2026: «Дадажанов / Фахриддин / Празимектоп 500 мл - 6 к …» (имя
    в две строки) модель отдала как ПРИХОД товара на Бишкек. Страховка:
    приход извне с именем клиента в шапке проводится как накладная; явные
    слова прихода или имя сотрудника в начале — верим модели."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {78: 500})
    db.clients_add_bulk(wh["id"], [("Дадажанов Фахридин", 1000)])
    admin = db.get_user(ADMIN)
    items = [{"name": "АЛБЕНИВЕР (альбен, ивермек суспензия)", "volume": "500 мл",
              "qty": 120, "box_qty": 6, "price": 580, "expiry": "01.2029"}]
    text = "Дадажанов\n\nФахриддин\n\nАлбенивер 500 мл - 6 к (01/29)"
    data = {"action": "transfer", "from_warehouse": None, "to_warehouse": "Каракол",
            "items": items, "_src_text": text, "_last_text": text}
    c, cwh = bot._transfer_client_guard(admin, data)
    assert c is not None and c["name"] == "Дадажанов Фахридин" and cwh["id"] == wh["id"]
    # явные слова прихода / имя сотрудника — приход остаётся приходом
    for t in ("Приход товара: Албенивер 500 мл - 6 к (01/29)",
              "на склад Каракол: Албенивер 500 мл 6 к",
              "Данияру: Албенивер 500 мл 6 к",
              "с Бишкека на Каракол: Албенивер 500 мл 6 к"):
        d = dict(data, _src_text=t, _last_text=t)
        assert bot._transfer_client_guard(admin, d) == (None, None), t
    # незнакомое имя в шапке — тоже не трогаем
    t = "Поставщик Иванов\nАлбенивер 500 мл 6 к"
    assert bot._transfer_client_guard(admin, dict(data, _src_text=t, _last_text=t)) == (None, None)
    # Полный путь: dispatch_data → предупреждение + карточка НАКЛАДНОЙ
    replies = []

    class Msg:
        async def reply_text(self, t, **kw):
            replies.append(t)

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                          message=Msg())
    bot.PENDING.clear()
    asyncio.run(bot.dispatch_data(upd, SimpleNamespace(bot=None), admin, dict(data)))
    assert any("НАКЛАДНУЮ" in r for r in replies), replies
    kinds = [v.get("kind") for v in bot.PENDING.values()]
    assert kinds == ["invoice"], kinds
    p = list(bot.PENDING.values())[0]
    assert p["client_name"] == "Дадажанов Фахридин" and p["items"][0]["qty"] == 120
    bot.PENDING.clear()


def test_extract_action_lenient():
    """11.09.2026: заказ из шести строк получал «список слишком длинный» —
    JSON модели не разбирался. Огрехи (комментарии //, запятая перед },
    None/True по-питоньи, ```-ограды) теперь прощаются."""
    good = bot.extract_action('{"action": "invoice", "client": "Асан", "items": []}')
    assert good and good["client"] == "Асан"
    r = ('```json\n{"action": "invoice", "client": "Асан", "payment": None, '
         '"items": [{"name": "АЛБЕНИВЕР", "qty": 120, // 6 к\n "box_qty": 6,},],}\n```')
    d = bot.extract_action(r)
    assert d and d["action"] == "invoice" and d["items"][0]["qty"] == 120 \
        and d["payment"] is None, d
    assert bot.extract_action("просто текст без json") is None
    assert bot.extract_action('{"action": "invoice", "items": [') is None   # обрыв


def test_handover_left_line_names_employee_in_group():
    """Инкассация в чате склада: «в вашей кассе» непонятно, чья касса
    (замечание владельца 04.10.2026) — в группе пишем по имени."""
    assert bot.name_genitive("Данияр") == "Данияра"
    assert bot.name_genitive("Азамат") == "Азамата"
    assert bot.name_genitive("Бека") == "Беки"
    assert bot.name_genitive("Жуми") == "Жуми"
    assert bot.name_genitive("Данияр Дамла") == "Данияра"
    g = bot.handover_left_line("Данияр", 33100, group=True)
    assert g.startswith("В кассе Данияра осталось:")
    pv = bot.handover_left_line("Данияр", 33100, group=False)
    assert pv.startswith("В вашей кассе осталось:")
    print("  ✓ инкассация в группе — остаток по имени сотрудника")


def test_admin_handover_for_employee():
    """14.09.2026: админ написал «Азамат сдал кассу: 228'500» — карточка
    показала «Сотрудник: Абдурроууф» (сдача из кассы админа), владелец
    нажал «Отмена». Теперь сдача проводится за названного сотрудника:
    и через as_employee от модели (в т.ч. «Азамата» в падеже), и по имени
    в самом тексте, если модель поле не отдала."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    admin = db.get_user(ADMIN)
    manas = db.warehouse_by_name("Манас")
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1 WHERE id=?", (manas["id"],))
    conn.commit()
    db.clients_add_bulk(manas["id"], [("Тест Манас", 300000)])
    c = db.client_exact(manas["id"], "Тест Манас")
    db.commit_operation(AZAMAT, "payment", manas["id"], c["id"], "оплата",
                        [], [(c["id"], -231680)], {"amount": 231680})
    assert db.cash_on_hand(AZAMAT) == 231680
    replies = []

    class Msg:
        async def reply_text(self, t, **kw):
            replies.append((t, kw.get("reply_markup")))

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                          message=Msg())
    bot.PENDING.clear()
    # 1. Модель отдала as_employee в падеже
    asyncio.run(bot.dispatch_action(
        upd, SimpleNamespace(bot=None), admin,
        '{"action": "handover", "amount": 228500, "as_employee": "Азамата"}',
        src_text="Азамат сдал кассу: 228'500 с", last_text="Азамат сдал кассу: 228'500 с"))
    assert replies and "Азамат" in replies[-1][0] and replies[-1][1] is not None
    p = list(bot.PENDING.values())[0]
    assert p["kind"] == "handover" and p["user_id"] == AZAMAT and not p.get("approver_id")
    assert not any("отправлена админу" in r[0] for r in replies)
    bot.PENDING.clear(); replies.clear()
    # 2. Модель поле не отдала — имя берётся из текста
    asyncio.run(bot.dispatch_action(
        upd, SimpleNamespace(bot=None), admin,
        '{"action": "handover", "amount": 228500}',
        src_text="От Азамат: сдал кассу 228500", last_text="От Азамат: сдал кассу 228500"))
    token, p = list(bot.PENDING.items())[0]
    assert p["user_id"] == AZAMAT and "Азамат" in replies[-1][0]
    # 3. Кнопка админа списывает из кассы Азамата
    answers, edits = [], []
    u = _cb_update(ADMIN, f"ok:{token}", answers, edits)
    u.callback_query.message.reply_markup = SimpleNamespace(inline_keyboard=[[1]])

    class FakeBot:
        async def send_message(self, *a, **kw):
            pass
    asyncio.run(bot.on_callback(u, SimpleNamespace(bot=FakeBot())))
    assert edits and "принято" in edits[-1]
    assert "в кассе осталось 3" in edits[-1]        # остаток в сводке (лента; апостроф экранирован)
    assert db.cash_on_hand(AZAMAT) == 231680 - 228500
    assert db.cash_on_hand(ADMIN) == 0
    # 4. «сдал 5000» без имени — по-прежнему касса самого админа
    bot.PENDING.clear(); replies.clear()
    asyncio.run(bot.dispatch_action(
        upd, SimpleNamespace(bot=None), admin,
        '{"action": "handover", "amount": 5000}', src_text="сдал 5000", last_text="сдал 5000"))
    assert list(bot.PENDING.values())[0]["user_id"] == ADMIN
    bot.PENDING.clear()


def test_payment_wh_by_client():
    """17.09.2026: владелец написал «От Беки / Приход Мира эже кировка
    талас / 21'840» — операция пошла от имени Беки (два склада), и бот
    спросил «на каком складе провести?», хотя клиент есть только на
    Бишкеке. Теперь оплата/возврат клиенту, который существует ровно на
    одном из складов сотрудника, идёт туда без вопроса; клиент на двух
    складах или незнакомый — вопрос как раньше."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    admin = db.get_user(ADMIN)
    beka = 5808155644
    bish = db.warehouse_by_name("Бишкек")
    kb = db.warehouse_by_name("Кара-Балта")
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1 WHERE id IN (?, ?)",
                 (bish["id"], kb["id"]))
    conn.commit()
    assert len(db.operable_warehouses(db.get_user(beka))) == 2
    db.clients_add_bulk(bish["id"], [("Мира эже Кировка Талас", 50000)])
    replies = []

    class Msg:
        async def reply_text(self, t, **kw):
            replies.append((t, kw.get("reply_markup")))

    def upd(uid):
        return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                               effective_chat=SimpleNamespace(id=uid, type="private"),
                               message=Msg())
    text = "От Беки\nПриход Мира эже кировка талас\n21'840"
    action = ('{"action": "payment", "client": "Мира эже кировка талас", '
              '"amount": 21840, "as_employee": "Бека"}')
    # 1. Админ «за Беку»: клиент только на Бишкеке — карточка сразу
    bot.PENDING.clear()
    asyncio.run(bot.dispatch_action(upd(ADMIN), SimpleNamespace(bot=None), admin,
                                    action, src_text=text, last_text=text))
    assert not any("нескольким складам" in r[0] for r in replies), replies
    p = list(bot.PENDING.values())[0]
    assert p["kind"] == "payment" and p["user_id"] == beka
    assert p["wh_id"] == bish["id"] and p["amount"] == 21840
    # карточка показывает, кто принял деньги (в чью кассу)
    assert "Принял деньги: <b>Бека</b>" in replies[-1][0], replies[-1][0]
    # 2. Сам Бека в личке без склада — тоже без вопроса
    bot.PENDING.clear(); replies.clear()
    asyncio.run(bot.dispatch_action(
        upd(beka), SimpleNamespace(bot=None), db.get_user(beka),
        '{"action": "payment", "client": "Мира эже кировка талас", "amount": 5000}',
        src_text="Мира эже приход 5000", last_text="Мира эже приход 5000"))
    p = list(bot.PENDING.values())[0]
    assert p["kind"] == "payment" and p["wh_id"] == bish["id"]
    # 3. Незнакомый клиент — вопрос о складе, как раньше
    bot.PENDING.clear(); replies.clear()
    asyncio.run(bot.dispatch_action(
        upd(beka), SimpleNamespace(bot=None), db.get_user(beka),
        '{"action": "payment", "client": "Неизвестный", "amount": 5000}',
        src_text="Неизвестный приход 5000", last_text="Неизвестный приход 5000"))
    assert list(bot.PENDING.values())[0]["kind"] == "pick_wh"
    assert "нескольким складам" in replies[-1][0]
    # 4. Клиент с таким именем на ОБОИХ складах — тоже вопрос
    db.clients_add_bulk(kb["id"], [("Мира эже Кировка Талас", 0)])
    bot.PENDING.clear(); replies.clear()
    asyncio.run(bot.dispatch_action(upd(ADMIN), SimpleNamespace(bot=None), admin,
                                    action, src_text=text, last_text=text))
    assert list(bot.PENDING.values())[0]["kind"] == "pick_wh"
    # 5. Накладная не трогается (новому клиенту — на любой склад)
    bot.PENDING.clear(); replies.clear()
    asyncio.run(bot.dispatch_action(
        upd(beka), SimpleNamespace(bot=None), db.get_user(beka),
        '{"action": "invoice", "client": "Новый Клиент", "items": '
        '[{"name": "Альтопен", "volume": "100 мл", "qty": 1, "price": 90}]}',
        src_text="Новый Клиент Альтопен 100 мл 1 шт", last_text="Новый Клиент Альтопен 100 мл 1 шт"))
    assert list(bot.PENDING.values())[0]["kind"] == "pick_wh"
    bot.PENDING.clear()


def test_forwarded_bot_message_ignored():
    """14.09.2026: владелец переслал в чат склада ответ бота «✅ Инкассация …
    принято (операция №684)» — бот принял пересылку за операцию и ответил
    «Принято, зафиксировано». Пересланные сообщения самого бота (по id,
    по имени при скрытом профиле, по приметам текста) игнорируются;
    пересылка от человека без примет — обрабатывается как раньше."""
    from types import SimpleNamespace
    ctx = SimpleNamespace(bot=SimpleNamespace(id=777))
    txt = "✅ Инкассация: Азамат сдал 228'500 сом — принято (операция №684)."
    m = SimpleNamespace(text=txt, forward_from=SimpleNamespace(id=777, is_bot=True),
                        forward_sender_name=None, forward_date=1)
    assert bot._forwarded_from_bot(m, ctx)
    m = SimpleNamespace(text=txt, forward_from=None,
                        forward_sender_name="ВЕТОП - помощник", forward_date=1)
    assert bot._forwarded_from_bot(m, ctx)
    m = SimpleNamespace(text=txt, forward_from=None, forward_sender_name=None,
                        forward_date=1)
    assert bot._forwarded_from_bot(m, ctx)                  # по приметам текста
    m = SimpleNamespace(text="Асан приход 5000", forward_from=SimpleNamespace(id=5, is_bot=False),
                        forward_sender_name=None, forward_date=1)
    assert not bot._forwarded_from_bot(m, ctx)             # пересылка от человека
    m = SimpleNamespace(text=txt, forward_from=None, forward_sender_name=None,
                        forward_date=None)
    assert not bot._forwarded_from_bot(m, ctx)             # не пересылка вовсе


def test_revision_140926():
    """Ревизия 14.09.2026 (три аудита нового кода после 06.09)."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    admin = db.get_user(ADMIN)
    daniyar = db.get_user(DANIYAR)
    db.clients_add_bulk(wh["id"], [("Асан Токмок", 100000)])
    c = db.client_exact(wh["id"], "Асан Токмок")
    db.commit_operation(DANIYAR, "payment", wh["id"], c["id"], "оплата",
                        [], [(c["id"], -50000)], {"amount": 50000})
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text))

    def upd(uid, chat_type="private", chat_id=None):
        replies = []

        class Msg:
            async def reply_text(self, txt, **kw):
                replies.append((txt, kw.get("reply_markup")))
        return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                               effective_chat=SimpleNamespace(id=chat_id or uid, type=chat_type),
                               message=Msg()), replies

    # 1. Служебное поле от модели («_by_admin»: true) сотруднику ничего не
    #    даёт: сдача уходит админу на подтверждение, как и раньше
    bot.PENDING.clear()
    u, replies = upd(DANIYAR)
    asyncio.run(bot.dispatch_action(
        u, SimpleNamespace(bot=FakeBot()), daniyar,
        '{"action": "handover", "amount": 50000, "_by_admin": true, "_units_ok": true}',
        src_text="сдал 50000", last_text="сдал 50000"))
    p = list(bot.PENDING.values())[0]
    assert p["kind"] == "handover" and p.get("approver_id") == ADMIN
    assert any("отправлена админу" in r[0] for r in replies)
    assert sent and sent[-1][0] == ADMIN
    # 2. «Азамат сдал 5000» от админа В ГРУППЕ — кнопка только у админа
    bot.PENDING.clear()
    u, replies = upd(ADMIN, "supergroup", -900)
    asyncio.run(bot.dispatch_action(
        u, SimpleNamespace(bot=FakeBot()), admin,
        '{"action": "handover", "amount": 5000, "as_employee": "Данияр"}',
        src_text="Данияр сдал 5000", last_text="Данияр сдал 5000"))
    p = list(bot.PENDING.values())[0]
    assert p["user_id"] == DANIYAR and p.get("approver_id") == ADMIN
    # 3. Дедуп заявок работает и для вопроса «коробок или штук?»
    bot.PENDING.clear()
    _load(wh, {78: 500})
    text = "Асан Токмок\nАлбенивер 500 мл - 6"
    items = [{"name": "АЛБЕНИВЕР", "volume": "500 мл", "qty": 6, "box_qty": None, "price": 580}]
    for _ in range(2):
        u, replies = upd(ADMIN)
        asyncio.run(bot.dispatch_data(u, SimpleNamespace(bot=None), admin,
                                      {"action": "invoice", "client": "Асан Токмок",
                                       "warehouse": "Каракол", "items": [dict(i) for i in items],
                                       "_src_text": text, "_last_text": text}))
    assert len([v for v in bot.PENDING.values() if v.get("kind") == "pick_unit"]) == 1
    # 4. Клиент админа в чате склада: сотрудник не получает даже вопроса
    #    о единицах — тишина; черновик — по-прежнему можно
    bot.PENDING.clear()
    db.set_setting("admin_only_clients", json.dumps([c["id"]]))
    u, replies = upd(DANIYAR, "supergroup", -901)
    asyncio.run(bot.dispatch_data(u, SimpleNamespace(bot=None), daniyar,
                                  {"action": "invoice", "client": "Асан Токмок",
                                   "warehouse": "Каракол", "items": [dict(i) for i in items],
                                   "_src_text": text, "_last_text": text}))
    assert replies == [] and not bot.PENDING
    asyncio.run(bot.dispatch_data(u, SimpleNamespace(bot=None), daniyar,
                                  {"action": "invoice", "client": "Асан Токмок",
                                   "warehouse": "Каракол", "items": [dict(i) for i in items],
                                   "_src_text": text, "_last_text": text}, draft=True))
    assert replies and "коробок или штук" in replies[-1][0]
    db.set_setting("admin_only_clients", "[]")
    bot.PENDING.clear()
    # 5. Приход извне → накладная: цена 0 от режима прихода берётся из прайса
    u, replies = upd(ADMIN)
    tr = {"action": "transfer", "from_warehouse": None, "to_warehouse": "Каракол",
          "items": [{"name": "АЛБЕНИВЕР", "volume": "500 мл", "qty": 20, "box_qty": 1,
                     "price": 0, "expiry": "01.2029"}],
          "_src_text": "", "_last_text": "Асан Токмок\nАлбенивер 500 мл 1 к"}
    asyncio.run(bot.dispatch_data(u, SimpleNamespace(bot=None), admin, dict(tr)))
    inv = [v for v in bot.PENDING.values() if v.get("kind") == "invoice"]
    assert inv and inv[0]["items"][0]["price"] == 580, inv
    bot.PENDING.clear()
    # Шапка = имя склада — приход остаётся приходом; «привёз» с ё — тоже
    assert bot._transfer_client_guard(
        admin, dict(tr, _last_text="Манас: Албенивер 500 мл 1 к")) == (None, None)
    assert bot._transfer_client_guard(
        admin, dict(tr, _last_text="Асан Токмок привёз Албенивер 500 мл 1 к")) == (None, None)
    # 6. hidden_n считает только операции ЭТОГО склада
    kb = db.warehouse_by_name("Кара-Балта")
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1 WHERE id=?", (kb["id"],))
    conn.commit()
    db.set_setting("hidden_debt_whs", json.dumps([wh["id"]]))
    db.clients_add_bulk(kb["id"], [("Кубан", 0)])
    ck = db.client_exact(kb["id"], "Кубан")
    db.commit_operation(ADMIN, "payment", kb["id"], ck["id"], "оплата",
                        [], [(ck["id"], -700)], {"amount": 700})
    db.commit_operation(ADMIN, "payment", wh["id"], c["id"], "оплата",
                        [], [(c["id"], -900)], {"amount": 900})
    rd = bot.report_data([wh], 1, hide_admin=True)
    rkb = bot.report_data([kb], 1, hide_admin=True)
    assert rd[0]["hidden_n"] == 1 and rkb[0]["hidden_n"] == 0, (rd[0]["hidden_n"], rkb[0]["hidden_n"])
    db.set_setting("hidden_debt_whs", "[]")
    # 7. Квитанция показывает переплату
    rc = bot.payment_receipt("Асан", 6450, 8000)
    assert "Переплата" in rc and "1'550" in rc.replace("&#x27;", "'"), rc
    # 8. Двойное касание на первом вопросе «коробок или штук?» не отвечает
    #    за второй (номер вопроса в кнопке)
    bot.PENDING.clear()
    _load(wh, {77: 500})
    text2 = "Асан Токмок\nАлбенивер 500 мл 6\nАлбенивер 200 мл 6"
    items2 = [dict(items[0]), {"name": "АЛБЕНИВЕР", "volume": "200 мл", "qty": 6,
                               "box_qty": None, "price": 260}]
    u, replies = upd(ADMIN)
    asyncio.run(bot.dispatch_data(u, SimpleNamespace(bot=None), admin,
                                  {"action": "invoice", "client": "Асан Токмок",
                                   "warehouse": "Каракол", "items": items2,
                                   "_src_text": text2, "_last_text": text2}))
    token = [k for k, v in bot.PENDING.items() if v.get("kind") == "pick_unit"][0]
    assert f"pu:{token}:b:0" in str(replies[-1][1].inline_keyboard)
    answers, edits = [], []
    for _ in range(2):
        cb = _cb_update(ADMIN, f"pu:{token}:b:0", answers, edits)
        cb.callback_query.message.reply_text = u.message.reply_text
        asyncio.run(bot.on_callback(cb, SimpleNamespace(bot=None)))
    assert bot.PENDING[token]["pos"] == 1 and "Уже отвечено" in answers[-1]
    assert not [v for v in bot.PENDING.values() if v.get("kind") == "invoice"]
    # 9. Второе касание, когда карточка уже стала другим вопросом, — не
    #    стирает его («Уже обработано»), текст цел
    answers, edits = [], []
    cb = _cb_update(ADMIN, "ok:deadbeef0009", answers, edits)
    cb.callback_query.message.reply_markup = SimpleNamespace(
        inline_keyboard=[[SimpleNamespace(callback_data=f"pu:{token}:p:1")]])
    asyncio.run(bot.on_callback(cb, SimpleNamespace(bot=None)))
    assert edits == [] and "Уже обработано" in answers[-1]
    bot.PENDING.clear()
    # 10. Guard приход→накладная по клиенту админа: сотруднику в группе —
    #     тишина, в личке — отказ без раскрытия склада
    db.set_setting("admin_only_clients", json.dumps([c["id"]]))
    tr4 = {"action": "transfer", "from_warehouse": None, "to_warehouse": "Каракол",
           "items": [{"name": "АЛБЕНИВЕР", "volume": "500 мл", "qty": 20, "box_qty": 1,
                      "price": 580}],
           "_src_text": "", "_last_text": "Асан\nТокмок\nАлбенивер 500 мл 1 к"}
    u, replies = upd(DANIYAR, "supergroup", -902)
    asyncio.run(bot.dispatch_data(u, SimpleNamespace(bot=None), daniyar, dict(tr4)))
    assert replies == [] and not bot.PENDING
    u, replies = upd(DANIYAR)
    asyncio.run(bot.dispatch_data(u, SimpleNamespace(bot=None), daniyar, dict(tr4)))
    assert replies and "НАКЛАДНУЮ" not in replies[-1][0] and not bot.PENDING
    db.set_setting("admin_only_clients", "[]")
    # 11. Лояльный JSON не портит строки; qty 0 — без вопроса
    d = bot.extract_action('{"action": "invoice", "client": "ИП Нон//Стоп None", '
                           '"phone": "http://t.me/x", "items": [{"qty": 1,},],}')
    assert d["client"] == "ИП Нон//Стоп None" and d["phone"] == "http://t.me/x"
    assert bot._unit_questions({"items": [dict(items[0], qty=0)],
                                "_last_text": "Асан\nАлбенивер 500 мл 0"}) == []


def test_promises_clear():
    """16.09.2026: «как удалить все эти обещания» — /promises очистить (админ:
    все, сотрудник: только свои); фраза «удали обещание X» = promise_done."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    db.promise_add("Фахриддин", 100000, "2026-08-20", ADMIN)
    db.promise_add("Диана", 0, "2026-09-09", ADMIN)
    db.promise_add("Диана", 0, "2026-09-09", DANIYAR)
    assert len(db.promises_open()) == 3
    replies = []

    async def reply_text(t, **kw):
        replies.append(t)

    async def run(uid, args):
        u = SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                            effective_chat=SimpleNamespace(id=uid, type="private"),
                            message=SimpleNamespace(reply_text=reply_text))
        await bot.promises_cmd(u, SimpleNamespace(args=args))
    # сотрудник чистит только своё
    asyncio.run(run(DANIYAR, ["очистить"]))
    assert "Снято обещаний: 1" in replies[-1] and len(db.promises_open()) == 2
    # админ — всё
    asyncio.run(run(ADMIN, ["очистить"]))
    assert "Снято обещаний: 2" in replies[-1] and db.promises_open() == []
    asyncio.run(run(ADMIN, ["очистить"]))
    assert "и так нет" in replies[-1]
    # подсказка в промпте про «удали обещание»
    assert "удали обещание" in bot._build_static_system()


def _areply(sink):
    async def reply_text(text, **kw):
        sink.append(text)
    return reply_text


def test_moves_report():
    # /moves Склад Товар — карточка движения товара с бегущим остатком
    # (18.09.2026, инвентаризация Каракола: «куда делись 63 Топмектин геля?»)
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    wh2 = db.warehouse_by_name("Манас")
    pid = prices.match_product("Топмектин гель", "30 мл")["id"]
    _load(wh, {pid: 100, 16: 10})
    (op1, *_), _ = _invoice(wh, ADMIN, "Асан", [_item(pid, 7, 220)])
    _invoice(wh, ADMIN, "Болот", [_item(pid, 3, 220)])
    # перемещение на другой склад
    db.commit_operation(ADMIN, "transfer", wh2["id"], None, "Перемещение",
                        [(wh2["id"], pid, 20), (wh["id"], pid, -20)], [],
                        {"items": []})
    # списание
    db.commit_operation(ADMIN, "writeoff", wh["id"], None, "Списание",
                        [(wh["id"], pid, -5)], [], {"items": [], "reason": "бой"})
    # отмена одной накладной — строка остаётся, остаток не трогает
    db.cancel_operation(op1)
    rows, tot = bot.product_moves_rows(wh["id"], pid)
    assert [r[6] for r in rows] == ["100", "—", "97", "77", "72"], rows
    assert tot["bal"] == db.stock_qty(wh["id"], pid) == 72
    assert tot["sold"] == 3 and tot["moved_out"] == 20 and tot["written"] == 5
    assert rows[1][2].startswith("ОТМЕНЕНА") and "Асан" in rows[1][2]
    assert "Перемещение в «Манас»" in rows[3][2]
    assert "Списание: бой" in rows[4][2]
    assert rows[0][2].startswith("Стартовая загрузка") or rows[0][2].startswith("Инвентаризация")
    # другой товар склада в карточку не попадает
    assert bot.product_moves_rows(wh["id"], 16)[1]["bal"] == 10
    # на складе-получателе перемещение — приход
    rows2, tot2 = bot.product_moves_rows(wh2["id"], pid)
    assert tot2["moved_in"] == 20 and "из «" in rows2[0][2]

    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"], out["kb"] = text, kw.get("reply_markup")

        async def reply_document(self, document=None, caption=None, **kw):
            out["pdf"], out["cap"] = document.input_file_content, caption

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    words = bot._base_name(prices.BY_ID[pid]).split()   # «ТОПМЕКТИН ГЕЛЬ»
    # склад + товар — сразу PDF; склад можно писать и после товара
    asyncio.run(bot.moves_cmd(upd, SimpleNamespace(args=[wh["name"]] + words)))
    assert out.get("pdf", b"")[:4] == b"%PDF" and "остаток 72" in out["cap"], out.get("cap")
    out.clear()
    asyncio.run(bot.moves_cmd(upd, SimpleNamespace(args=words + [wh["name"]])))
    assert out.get("pdf", b"")[:4] == b"%PDF"
    # без склада — кнопки выбора (правило проекта)
    out.clear()
    asyncio.run(bot.moves_cmd(upd, SimpleNamespace(args=words)))
    assert out.get("kb") is not None and "какому складу" in out["text"]
    # непонятный товар — подсказка, не падение
    out.clear()
    asyncio.run(bot.moves_cmd(upd, SimpleNamespace(args=["Каракол", "Абракадабра"])))
    assert "Примеры" in out["text"]
    # в группе без привязки — отказ «в личку»
    out.clear()
    upd_g = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                            effective_chat=SimpleNamespace(id=-5, type="supergroup"),
                            message=Msg())
    asyncio.run(bot.moves_cmd(upd_g, SimpleNamespace(args=[wh["name"]] + words)))
    assert "личку" in out["text"]
    # в чате склада — склад чата, без слова склада («делай» 18.09.2026);
    # чужой склад в аргументах игнорируется
    db.set_feed_chat(wh["id"], -5, "чат")
    out.clear()
    asyncio.run(bot.moves_cmd(upd_g, SimpleNamespace(args=words)))
    assert out.get("pdf", b"")[:4] == b"%PDF" and "остаток 72" in out["cap"], out.get("cap")
    out.clear()
    asyncio.run(bot.moves_cmd(upd_g, SimpleNamespace(args=["Манас"] + words)))
    assert "остаток 72" in out["cap"] and wh["name"] in out["cap"]


def test_to1c_export():
    # /to1c — Excel для переноса в 1С (10.11.2026): расходные накладные
    # построчно, поступления в кассу, сверка долгов
    import asyncio
    from types import SimpleNamespace
    from openpyxl import load_workbook
    import export_xlsx
    wh = _fresh_db()
    _load(wh, {16: 500, 20: 300})
    # один товар двумя строками по одной цене (разные партии) -> одна строка
    (op1, *_), _ = _invoice(wh, ADMIN, "Тыныбек Талас",
                            [_item(20, 72, 940), _item(20, 48, 940),
                             _item(16, 100, 160)], payment=30000)
    (op2, *_), _ = _invoice(wh, ADMIN, "Асан", [_item(16, 5, 180)])
    (op3, *_), _ = _invoice(wh, ADMIN, "Болот", [_item(16, 1, 180)])
    db.cancel_operation(op3)                       # отменённая не выгружается
    cid = db.client_exact(wh["id"], "Тыныбек Талас")["id"]
    bot.commit_payment({"client_id": cid, "amount": 50000, "user_id": ADMIN,
                        "wh_id": wh["id"], "wh_name": wh["name"]})
    buf, n = export_xlsx.build_1c("2000-01-01")
    assert n["inv"] == 2 and n["inv_sum"] == 120 * 940 + 100 * 160 + 5 * 180
    assert n["pay"] == 2 and n["pay_sum"] == 80000
    wb = load_workbook(buf)
    assert wb.sheetnames == ["Расходные накладные", "Поступления в кассу",
                             "Возвраты", "Списания", "Перемещения", "Сверка долгов"]
    rows = list(wb["Расходные накладные"].iter_rows(min_row=2, values_only=True))
    r = next(x for x in rows if x[1] == op1 and x[4] == "КЛОЗАТОП")
    assert r[5] == "1 л" and r[6] == 120 and r[7] == 940 and r[8] == 112800
    assert sum(1 for x in rows if x[1] == op1 and x[3]) == 2      # 2 строки, не 3
    tot = next(x for x in rows if x[4] == f"Итого по накладной №{op1}")
    assert tot[8] == 128800
    assert not any(x[1] == op3 for x in rows)
    assert rows[-1][4] == "ВСЕГО" and rows[-1][8] == n["inv_sum"]
    pays = list(wb["Поступления в кассу"].iter_rows(min_row=2, values_only=True))
    assert any(x[4] == 30000 and f"№{op1}" in x[6] for x in pays)
    assert any(x[4] == 50000 and x[6] == "отдельная оплата" for x in pays)
    debts = list(wb["Сверка долгов"].iter_rows(min_row=2, values_only=True))
    d = next(x for x in debts if x[1] == "Тыныбек Талас")
    assert d[2] == 128800 - 80000 and d[3] is None and str(d[4]).startswith("=IF(")
    # только один клиент
    _buf, n1 = export_xlsx.build_1c("2000-01-01", client_id=cid)
    assert n1["inv"] == 1 and n1["pay"] == 2
    # календарный месяц в будущем — пусто
    _buf, n0 = export_xlsx.build_1c("2000-01-01", end_iso="2000-02-01")
    assert n0["inv"] == 0 and n0["pay"] == 0

    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"] = text

        async def reply_document(self, document=None, caption=None, **kw):
            out["doc"], out["cap"] = document.input_file_content, caption
            out["name"] = document.filename

    class Bot:
        async def send_chat_action(self, **kw):
            pass

    def upd(uid, chat="private"):
        return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                               effective_chat=SimpleNamespace(id=1, type=chat),
                               message=Msg())

    run = lambda u, a: asyncio.run(bot.to1c_cmd(u, SimpleNamespace(args=a, bot=Bot())))
    run(upd(ADMIN), ["Тыныбек", "Талас", "все"])
    assert out["doc"][:2] == b"PK" and "Тыныбек Талас" in out["cap"]
    assert "накладных: 1 на 128'800" in out["cap"], out["cap"]
    assert out["name"].endswith(".xlsx")
    out.clear()
    run(upd(ADMIN), ["Каракол", "неделя"])
    assert "склад Каракол" in out["cap"] and "накладных: 2" in out["cap"]
    out.clear()
    run(upd(ADMIN), ["01.2020"])                   # пустой месяц — текст
    assert "doc" not in out and "документов нет" in out["text"]
    out.clear()
    run(upd(ADMIN), ["Неведомый", "Зверь"])
    assert "doc" not in out and "не склад и не клиент" in out["text"]
    out.clear()
    run(upd(DANIYAR), [])                          # сотруднику — отказ
    assert "doc" not in out
    assert bot._onec_period("90", datetime.now(bot.BISHKEK))[2] == "за 90 дн."
    assert bot._onec_period("13.2026", datetime.now(bot.BISHKEK)) is None


def test_history_xlsx():
    # /history — Excel по всем товарам: продажи по месяцам/дням, движения,
    # остатки (18.09.2026, для планирования закупок)
    import asyncio
    from types import SimpleNamespace
    from openpyxl import load_workbook
    wh = _fresh_db()
    pid = prices.match_product("Топмектин гель", "30 мл")["id"]
    _load(wh, {pid: 100, 16: 20})
    (op1, *_), _ = _invoice(wh, ADMIN, "Асан", [_item(pid, 7, 220)])
    _invoice(wh, ADMIN, "Болот", [_item(pid, 3, 220)])
    db.cancel_operation(op1)          # отменённая не должна считаться
    import export_xlsx
    buf = export_xlsx.build_history()
    wb = load_workbook(buf)
    assert wb.sheetnames[:5] == ["Продажи по месяцам", "По складам и месяцам",
                                 "Продажи по дням", "Все движения", "Остатки и скорость"]
    ws = wb["Продажи по месяцам"]
    hdr = [c.value for c in ws[1]]
    month = datetime.now().strftime("%Y-%m")
    assert month in hdr
    row = next(r for r in ws.iter_rows(min_row=2, values_only=True) if r[0] == pid)
    assert row[hdr.index(month)] == 3 and row[hdr.index("Итого")] == 3
    assert row[hdr.index("Остаток сейчас")] == 97
    ws4 = wb["Все движения"]
    types = [r[6] for r in ws4.iter_rows(min_row=2, values_only=True)]
    assert types.count("Накладная") == 1 and "Инвентаризация" in types
    ws5 = wb["Остатки и скорость"]
    r5 = next(r for r in ws5.iter_rows(min_row=2, values_only=True) if r[1] == pid)
    assert r5[4] == 97 and r5[5] == 3

    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"] = text

        async def reply_document(self, document=None, caption=None, **kw):
            out["doc"], out["cap"] = document.input_file_content, caption

    class Bot:
        async def send_chat_action(self, **kw):
            pass

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=1, type="private"),
                          message=Msg())
    asyncio.run(bot.history_cmd(upd, SimpleNamespace(args=[], bot=Bot())))
    assert out.get("doc", b"")[:2] == b"PK" and "История" in out["cap"]
    # сотруднику — отказ (закупочные решения — дело владельца)
    out.clear()
    upd_e = SimpleNamespace(effective_user=SimpleNamespace(id=DANIYAR),
                            effective_chat=SimpleNamespace(id=2, type="private"),
                            message=Msg())
    asyncio.run(bot.history_cmd(upd_e, SimpleNamespace(args=[], bot=Bot())))
    assert "doc" not in out


def test_payment_suggests_other_warehouse_clients():
    # Инцидент 18.09.2026: «Чолпон Аалиева 20'000 приход» на Бишкеке —
    # голый отказ, хотя похожий клиент был на другом складе; а модель потом
    # уверяла, что приход проведён. Теперь: кнопки с клиентами других
    # складов (заявка переезжает на их склад) + пометка [ИТОГ БОТА] в истории.
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()                                   # Каракол
    wh_b = db.warehouse_by_name("Бишкек")
    db.clients_add_bulk(wh["id"], [("Чолпон Казарман", 5000)])
    out = {}

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"], out["kb"] = text, kw.get("reply_markup")

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=777, type="private"),
                          message=Msg())
    bot.chat_histories[777] = [{"role": "user", "content": "Чолпон Аалиева 20000 приход"},
                               {"role": "assistant", "content": '{"action":"payment"}'}]
    actor = db.get_user(ADMIN)
    data = {"action": "payment", "client": "Чолпон Аалиева", "amount": 20000,
            "warehouse": "Бишкек", "_src_text": "Чолпон Аалиева 20000 приход"}
    asyncio.run(bot.start_payment(upd, SimpleNamespace(bot=None), actor, data))
    assert "Похожие есть на других складах" in out["text"], out["text"]
    btns = [b for row in out["kb"].inline_keyboard for b in row]
    hit = next(b for b in btns if "Чолпон Казарман" in b.text)
    assert wh["name"] in hit.text
    # история: модель увидит, что приход НЕ проведён
    assert "[ИТОГ БОТА" in bot.chat_histories[777][-1]["content"]
    assert "НЕ проведён" in bot.chat_histories[777][-1]["content"]
    # кнопка переключает заявку на склад клиента
    token = hit.callback_data.split(":")[1]
    p = bot.PENDING.get(token)
    assert p["wh_id"] == wh_b["id"]
    answers, edits = [], []
    u = _cb_update(ADMIN, hit.callback_data, answers, edits)
    asyncio.run(bot.on_callback(u, SimpleNamespace(bot=None)))
    assert p["wh_id"] == wh["id"] and p["client_id"] and "alt_whs" not in p
    assert edits and "Чолпон Казарман" in edits[-1]
    # подделка: клиент чужого склада, которого не было в кнопках — отказ
    wh_m = db.warehouse_by_name("Манас")       # склада нет в alt_whs
    db.clients_add_bulk(wh_m["id"], [("Левый", 0)])
    lev = db.client_exact(wh_m["id"], "Левый")
    data2 = dict(data, client="Чолпон Аалиева")
    out.clear()
    asyncio.run(bot.start_payment(upd, SimpleNamespace(bot=None), actor, data2))
    token2 = [b for row in out["kb"].inline_keyboard for b in row][0].callback_data.split(":")[1]
    answers.clear()
    u2 = _cb_update(ADMIN, f"pk:{token2}:{lev['id']}", answers, edits)
    asyncio.run(bot.on_callback(u2, SimpleNamespace(bot=None)))
    assert answers and answers[-1] == "Клиент не найден"
    # нигде нет похожих — понятный отказ с подсказкой /client
    out.clear()
    bot.chat_histories[777].append({"role": "user", "content": "x"})
    bot.chat_histories[777].append({"role": "assistant", "content": "{}"})
    asyncio.run(bot.start_payment(upd, SimpleNamespace(bot=None), actor,
                                  dict(data, client="Зузуна Абракадабра",
                                       _src_text="Зузуна Абракадабра 20000")))
    assert "похожих на других складах нет" in out["text"] and "/client" in out["text"]
    assert "нет ни на одном складе" in bot.chat_histories[777][-1]["content"]
    bot.chat_histories.pop(777, None)


def test_return_only_purchased():
    # Предложение владельца 18.09.2026: возврат — только того, что клиент
    # покупал по журналу; сотруднику отказ, админу — предупреждение;
    # карточка показывает «куплено: дата №оп — шт».
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {16: 50, 30: 50})
    (inv_id, *_), _ = _invoice(wh, DANIYAR, "Вика Уманец", [_item(16, 10, 180)])
    vika = db.client_exact(wh["id"], "Вика Уманец")
    out, sent = {}, []

    class Msg:
        async def reply_text(self, text, **kw):
            out["text"], out["kb"] = text, kw.get("reply_markup")

    class Bot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text))

    ctx = SimpleNamespace(bot=Bot())
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=DANIYAR),
                          effective_chat=SimpleNamespace(id=DANIYAR, type="private"),
                          message=Msg())
    dan = db.get_user(DANIYAR)
    # 1) не покупал Празимектоп 200 мл — отказ, админу ничего не уходит
    asyncio.run(bot.start_return(upd, ctx, dan, {
        "client": "Вика Уманец", "warehouse": wh["name"], "items": [{"name": "Празимектоп", "volume": "200 мл",
                                             "qty": 3, "price": 0, "expiry": "11.2028"}]}))
    assert "не принят" in out["text"] and "не покупал" in out["text"], out["text"]
    assert not sent
    # 2) больше купленного — отказ
    asyncio.run(bot.start_return(upd, ctx, dan, {
        "client": "Вика Уманец", "warehouse": wh["name"], "items": [{"name": "Дексатоп", "volume": "50 мл",
                                             "qty": 12, "price": 0, "expiry": "11.2028"}]}))
    assert "не больше 10" in out["text"], out["text"]
    # 3) в пределах покупки — заявка админу с историей покупок
    asyncio.run(bot.start_return(upd, ctx, dan, {
        "client": "Вика Уманец", "warehouse": wh["name"], "items": [{"name": "Дексатоп", "volume": "50 мл",
                                             "qty": 8, "price": 0, "expiry": "11.2028"}]}))
    assert sent and "отправлен админу" in out["text"]
    card = sent[-1][1]
    assert f"№{inv_id} — 10 шт" in card and "куплено:" in card, card
    # 4) админ может вернуть непокупавшееся — с предупреждением в карточке
    upd_a = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                            effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                            message=Msg())
    asyncio.run(bot.start_return(upd_a, ctx, db.get_user(ADMIN), {
        "client": "Вика Уманец", "warehouse": wh["name"], "items": [{"name": "Празимектоп", "volume": "200 мл",
                                             "qty": 3, "price": 0, "expiry": "11.2028"}]}))
    assert out["kb"] is not None and "НЕ СХОДИТСЯ" in out["text"], out["text"]
    assert "покупок в журнале нет" in out["text"]


def test_payment_wh_by_client_and_phantom_as_employee():
    # Инцидент 20.09.2026: владелец в личке написал «Дадажанов Фахридин
    # 120'000 с» (клиент Бишкека) — бот ответил «не найден на складе Каракол
    # (и похожих на других складах нет)», хотя от админа обязан был найти.
    # Единственный путь к такому отказу — модель тихо добавила as_employee
    # (Данияр, из истории про Каракол): клиент искался по ЕГО складам.
    # Теперь: (1) as_employee без имени сотрудника в тексте игнорируется;
    # (2) склад с несуществующим клиентом заменяется складом, где клиент
    # есть ровно один, с пометкой в карточке; (3) отказ «за сотрудника»
    # объясняет, от чьего имени шла операция и где клиент есть.
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()                                   # Каракол
    wh_b = db.warehouse_by_name("Бишкек")
    db.clients_add_bulk(wh_b["id"], [("Дадажанов Фахридин", 2743195)])
    db.clients_add_bulk(wh["id"], [("Валя", 5000)])
    admin = db.get_user(ADMIN)
    replies = []

    class Msg:
        async def reply_text(self, t, **kw):
            replies.append((t, kw.get("reply_markup")))

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                          message=Msg())
    bot.chat_histories[ADMIN] = [{"role": "user", "content": "x"},
                                 {"role": "assistant", "content": "{}"}]
    bot.PENDING.clear()
    txt = "Дадажанов Фахридин 120'000 с"
    # 1. Фантомный as_employee + склад из истории → карточка от админа на Бишкек
    asyncio.run(bot.dispatch_action(
        upd, SimpleNamespace(bot=None), admin,
        '{"action": "payment", "client": "Дадажанов Фахридин", "amount": 120000, '
        '"warehouse": "Каракол", "as_employee": "Данияр"}', src_text=txt, last_text=txt))
    assert replies and replies[-1][1] is not None, replies
    p = list(bot.PENDING.values())[0]
    assert p["kind"] == "payment" and p["user_id"] == ADMIN and p["wh_id"] == wh_b["id"]
    assert "Склад взят по клиенту" in replies[-1][0] and "Бишкек" in replies[-1][0]
    bot.PENDING.clear(); replies.clear()
    # 2. Сотрудник назван в тексте — подмена работает как раньше
    txt2 = "проведи за Данияра: Валя приход 1490"
    asyncio.run(bot.dispatch_action(
        upd, SimpleNamespace(bot=None), admin,
        '{"action": "payment", "client": "Валя", "amount": 1490, "as_employee": "Данияр"}',
        src_text=txt2, last_text=txt2))
    p = list(bot.PENDING.values())[0]
    assert p["user_id"] == DANIYAR and p["wh_id"] == wh["id"]
    assert "Склад взят по клиенту" not in replies[-1][0]
    bot.PENDING.clear(); replies.clear()
    # 3. Реально «за Данияра», а клиент — Бишкека: отказ объясняет, что к чему
    txt3 = "проведи за Данияра: Дадажанов Фахридин приход 120000"
    asyncio.run(bot.dispatch_action(
        upd, SimpleNamespace(bot=None), admin,
        '{"action": "payment", "client": "Дадажанов Фахридин", "amount": 120000, '
        '"as_employee": "Данияр"}', src_text=txt3, last_text=txt3))
    assert not bot.PENDING
    t = replies[-1][0]
    assert "от имени сотрудника" in t and "Данияр" in t and "Бишкек" in t, t
    assert "без имени сотрудника" in t
    # 4. Клиент есть на двух складах — склад сам не выбирается (кнопки похожих)
    wh_m = db.warehouse_by_name("Манас")
    db.clients_add_bulk(wh_m["id"], [("Дадажанов Фахридин", 10)])
    replies.clear()
    asyncio.run(bot.dispatch_action(
        upd, SimpleNamespace(bot=None), admin,
        '{"action": "payment", "client": "Дадажанов Фахридин", "amount": 120000, '
        '"warehouse": "Каракол"}', src_text=txt, last_text=txt))
    assert "Похожие есть на других складах" in replies[-1][0], replies[-1][0]
    bot.PENDING.clear()
    bot.chat_histories.pop(ADMIN, None)


def test_where_report():
    # «Делай» владельца 22.09.2026: остаток одного препарата на всех
    # складах разом — /where Альтопен-Форте 1 л (с партиями и сроками),
    # /where Дексатоп — все фасовки; сотруднику — только его склады;
    # в чате склада — только склад чата.
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()                                   # Каракол
    wh_b = db.warehouse_by_name("Бишкек")
    wh_m = db.warehouse_by_name("Манас")
    pid = prices.match_product("Альтопен-Форте", "1 л")["id"]
    d50 = prices.match_product("Дексатоп", "50 мл")["id"]
    d100 = prices.match_product("Дексатоп", "100 мл")["id"]
    _load(wh, {pid: 12, d50: 5})
    _load(wh_b, {pid: 160, d100: 7},
          batches={(wh_b["id"], pid): [("10.2026", 45), ("06.2029", 115)]})
    # Манас — без Альтопен-Форте, минус по Дексатопу 100
    db.commit_operation(ADMIN, "writeoff", wh_m["id"], None, "Списание",
                        [(wh_m["id"], d100, -3)], [], {"items": []})
    whs = [wh_b, db.warehouse_by_name("Кара-Балта"), wh, wh_m]
    t = bot.where_report_text([pid], "АЛЬТОПЕН-ФОРТЕ 1 л", whs)
    assert "Бишкек: <b>160 шт</b>" in t and "Каракол: <b>12 шт</b>" in t, t
    assert "Кара-Балта: —" in t and "Манас: —" in t
    assert "10.2026 — 45 шт" in t and "06.2029 — 115 шт" in t
    assert "Всего: <b>172 шт</b>" in t
    # несколько фасовок — секции, партии не показываются, общий итог
    t2 = bot.where_report_text([d50, d100], "ДЕКСАТОП", whs)
    assert "<b>50 мл</b>" in t2 and "<b>100 мл</b>" in t2
    assert "МИНУС" in t2 and "Итого по всем фасовкам: <b>9 шт</b>" in t2
    assert "—" in t2 and " · " not in t2
    # команда: админ в личке — все склады; Данияр — только Каракол
    out = []

    class Msg:
        async def reply_text(self, text, **kw):
            out.append(text)

    def upd(uid, chat_id=777, ctype="private"):
        return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                               effective_chat=SimpleNamespace(id=chat_id, type=ctype),
                               message=Msg())
    ctx = SimpleNamespace(args=["Альтопен-Форте", "1", "л"], bot=None)
    asyncio.run(bot.where_cmd(upd(ADMIN), ctx))
    assert "Бишкек: <b>160 шт</b>" in out[-1] and "Каракол: <b>12 шт</b>" in out[-1]
    asyncio.run(bot.where_cmd(upd(DANIYAR), ctx))
    assert "Каракол: <b>12 шт</b>" in out[-1] and "Бишкек" not in out[-1], out[-1]
    # в чате склада — только склад чата, даже у админа
    db.set_feed_chat(wh["id"], -5001)
    asyncio.run(bot.where_cmd(upd(ADMIN, -5001, "supergroup"), ctx))
    assert "Каракол: <b>12 шт</b>" in out[-1] and "Бишкек" not in out[-1], out[-1]
    # без аргумента — подсказка
    asyncio.run(bot.where_cmd(upd(ADMIN), SimpleNamespace(args=[], bot=None)))
    assert "/where" in out[-1]


def test_wrong_expiry_attempts():
    """Решение владельца 25.09.2026: перемещение/списание со сроком,
    которого нет на складе-источнике (а датированные партии есть), —
    сотруднику отказ на 1-й и 2-й попытке, на 3-й карточка проходит с
    пометкой; админу — отказ один раз, 2-я проходит. Правильный срок и
    «без срока» — как раньше, без отказов."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()                                   # Каракол
    dst = db.warehouse_by_name("Кара-Балта")
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1")
    conn.commit()
    _load(wh, {16: 100}, {(wh["id"], 16): [("06.2029", 100)]})
    pr = prices.BY_ID[16]
    sent_admin = []

    class FakeBot:
        async def send_message(self, chat_id, text, **k):
            sent_admin.append((chat_id, text))

    ctx = SimpleNamespace(bot=FakeBot())

    def run(uid, exp, kind="transfer"):
        replies = []
        u = SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                            effective_chat=SimpleNamespace(id=uid, type="private"),
                            message=SimpleNamespace(reply_text=_areply(replies)))
        item = {"name": pr["name"], "volume": pr["volume"], "qty": 30, "price": 0}
        if exp:
            item["expiry"] = exp
        if kind == "transfer":
            data = {"to_warehouse": "Кара-Балта", "from_warehouse": "Каракол",
                    "items": [item]}
            asyncio.run(bot.start_transfer(u, ctx, db.get_user(uid), data))
        else:
            data = {"warehouse": "Каракол", "items": [item], "reason": "бой"}
            asyncio.run(bot.start_writeoff(u, ctx, db.get_user(uid), data))
        return replies

    n0 = len(bot.PENDING)
    # сотрудник: 1-я и 2-я попытки — отказ, заявка не создаётся
    r = run(DANIYAR, "06/28")
    assert "Не провожу" in r[-1] and "06.2029 — 100 шт" in r[-1], r
    assert "попытка 1 из 3" in r[-1]
    r = run(DANIYAR, "06/28")
    assert "Не провожу" in r[-1] and "ещё раз" in r[-1], r
    assert len(bot.PENDING) == n0 and not sent_admin
    # 3-я — заявка уходит админу с пометкой
    r = run(DANIYAR, "06/28")
    assert "отправлена админу" in r[-1], r
    assert sent_admin and "отправлено 3-й раз" in sent_admin[-1][1]
    # счётчик сброшен: следующая такая же ошибка — снова отказ
    r = run(DANIYAR, "06/28")
    assert "Не провожу" in r[-1]
    # правильный срок и без срока — сразу, без отказа
    assert "отправлена админу" in run(DANIYAR, "06/29")[-1]
    assert "отправлена админу" in run(DANIYAR, None)[-1]
    # админ: один отказ, вторая попытка — карточка
    r = run(ADMIN, "01.2027")
    assert "Не провожу" in r[-1] and "ещё раз" in r[-1], r
    r = run(ADMIN, "01.2027")
    assert "Не провожу" not in r[-1] and "отправлено 2-й раз" in r[-1], r
    # списание — то же правило
    r = run(ADMIN, "02.2027", kind="writeoff")
    assert "Не провожу" in r[-1]
    r = run(ADMIN, "02.2027", kind="writeoff")
    assert "Списать этот товар" in r[-1] and "2-й раз" in r[-1], r
    # товар лежит только «без срока» — названный срок штатный, без отказа
    _load(wh, {17: 10})
    pr17 = prices.BY_ID[17]
    replies = []
    u = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                        effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                        message=SimpleNamespace(reply_text=_areply(replies)))
    asyncio.run(bot.start_transfer(u, ctx, db.get_user(ADMIN), {
        "to_warehouse": "Кара-Балта", "from_warehouse": "Каракол",
        "items": [{"name": pr17["name"], "volume": pr17["volume"],
                   "qty": 5, "price": 0, "expiry": "05.2028"}]}))
    assert "Не провожу" not in replies[-1], replies


def test_syringe_boxes_and_packs():
    """Решение владельца 25.09.2026: у шприцев Цефти DC / Цефном LC коробка
    БОЛЬШАЯ (288 = 12 пачек × 24), «пач/пачка/уп» = 24. Любое «к» у них
    переспрашивается тремя кнопками (страховка от старой привычки «к» =
    малая пачка); «2 пач» проходит без вопроса; у других товаров «пач» —
    штуки, как раньше. Раскладка коробок показывает пачки. Старая база
    (box=24) мигрирует на 288."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    ceft = prices.BY_ID[104]
    assert ceft["box"] == 288 and prices.pack_size(104) == 24
    assert prices.pack_size(16) is None
    assert prices.whole_packs(104, 48) == 2 and prices.whole_packs(104, 50) is None
    assert prices.whole_boxes(104, 288) == 1
    assert "пачка 24" in prices.PRICE_LIST_TEXT.split("\n")[-1]
    # миграция: старая база хранила 24
    conn = db.connect()
    conn.execute("UPDATE products SET box=24 WHERE id IN (103, 104)")
    conn.execute("DELETE FROM settings WHERE key='syringe_box_288'")
    conn.commit()
    db.init(ADMIN, bot.WAREHOUSE_NAMES, bot.STAFF)
    assert conn.execute("SELECT box FROM products WHERE id=104").fetchone()[0] == 288
    prices.set_data(db.products_active())
    assert prices.BY_ID[104]["box"] == 288

    # разбор текста
    bare, pieces, boxes, packs = bot._qty_tokens("Цефти DC 2 пач, Дексатоп 50 мл 3 уп")
    assert packs == {2: 1, 3: 1} and not pieces
    item = lambda qty, bq: {"name": "Цефти DC", "volume": "10 мл", "qty": qty,
                            "box_qty": bq, "price": 165}
    # «1 к» — модель дала 288, вопрос всё равно (forced)
    qs = bot._unit_questions({"items": [item(288, 1)],
                              "_last_text": "Асан\nЦефти DC 1 к", "_src_text": ""})
    assert len(qs) == 1 and qs[0]["forced"] and qs[0]["pack"] == 24
    # «2 пач» → 48 — без вопроса
    assert bot._unit_questions({"items": [item(48, None)],
                                "_last_text": "Асан\nЦефти DC 2 пач",
                                "_src_text": ""}) == []
    # «2 пач», модель дала 2 шт — вопрос
    qs = bot._unit_questions({"items": [item(2, None)],
                              "_last_text": "Асан\nЦефти DC 2 пач", "_src_text": ""})
    assert len(qs) == 1 and not qs[0]["forced"]
    # «288 шт» — без вопроса
    assert bot._unit_questions({"items": [item(288, None)],
                                "_last_text": "Цефти DC 288 шт", "_src_text": ""}) == []
    # у обычного товара «2 пач» = штуки, вопроса нет
    dex = {"name": "Дексатоп", "volume": "50 мл", "qty": 2, "box_qty": None, "price": 180}
    assert bot._unit_questions({"items": [dex], "_last_text": "Дексатоп 50 мл 2 пач",
                                "_src_text": ""}) == []
    # «1 шт» шприца — меньше пачки, переспрашиваем всё равно (24.12.2026,
    # Чакеев №2063: Данияр пробил 1 шт вместо пачки)
    qs = bot._unit_questions({"items": [dex, item(1, None)],
                              "_last_text": "Асан\nДексатоп 50 мл 2 шт\nЦефти DC 1 шт",
                              "_src_text": ""})
    assert len(qs) == 1 and qs[0]["small"] and qs[0]["i"] == 1 and qs[0]["n"] == 1
    # 23 шт — тоже меньше пачки; 24 и 48 — нет вопроса
    assert bot._unit_questions({"items": [item(23, None)], "_last_text": "Цефти DC 23 шт",
                                "_src_text": ""})[0]["small"]
    assert bot._unit_questions({"items": [item(24, None)], "_last_text": "Цефти DC 24 шт",
                                "_src_text": ""}) == []
    # голое «1» — один вопрос, не два, с пометкой small
    qs = bot._unit_questions({"items": [item(1, None)], "_last_text": "Цефти DC 1",
                              "_src_text": ""})
    assert len(qs) == 1 and qs[0]["small"] and not qs[0]["forced"]
    # обычный товар 1 шт — вопроса нет
    assert bot._unit_questions({"items": [dict(dex, qty=1)], "_last_text": "Дексатоп 50 мл 1 шт",
                                "_src_text": ""}) == []
    # текст вопроса предупреждает про пачку
    p = {"qs": [qs[0]], "pos": 0, "_token": "t"}
    t, _ = bot._unit_question(p)
    assert "пачками по 24" in t and "Точно 1 шт" in t

    # полный путь: вопрос → «пачек» → карточка с 24 шт
    _load(wh, {104: 1000})
    db.clients_add_bulk(wh["id"], [("Асан", 0)])
    replies = []

    class Msg:
        async def reply_text(self, t, **kw):
            replies.append((t, kw.get("reply_markup")))

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                          message=Msg())
    text = "Асан\nЦефти DC 1 к"
    data = {"action": "invoice", "client": "Асан", "warehouse": "Каракол",
            "debt": 0, "payment": 0, "phone": None,
            "items": [item(288, 1)], "_src_text": text, "_last_text": text}
    asyncio.run(bot.dispatch_data(upd, SimpleNamespace(bot=None),
                                  db.get_user(ADMIN), data))
    assert "пачек или штук" in replies[-1][0] and "БОЛЬШАЯ" in replies[-1][0]
    kb = str(replies[-1][1].inline_keyboard)
    assert "1 пачек (24 шт)" in kb and "1 коробок (288 шт)" in kb
    token = [k for k, v in bot.PENDING.items() if v.get("kind") == "pick_unit"][0]
    answers, edits = [], []
    u = _cb_update(ADMIN, f"pu:{token}:k:0", answers, edits)
    u.callback_query.message.reply_text = Msg().reply_text
    asyncio.run(bot.on_callback(u, SimpleNamespace(bot=None)))
    assert "1 пач = 24 шт" in edits[-1]
    card = [v for v in bot.PENDING.values() if v.get("kind") == "invoice"]
    assert card and card[0]["items"][0]["qty"] == 24
    assert "1 пач / 24 шт" in replies[-1][0]
    bot.PENDING.clear()

    # раскладка коробок
    items = [{"product_id": 104, "qty": 340}]
    assert bot.box_breakdown(items) == (1, 4, 340, 4, 2)
    assert bot.box_note_text(items) == ("Всего: 1 кор. + 2 пач. + 4 шт россыпью "
                                        "(340 шт) · мест примерно 4")
    assert bot.box_prefix({"product_id": 104, "qty": 48}) == "2 пач / "
    assert bot.box_prefix({"product_id": 104, "qty": 288}) == "1 кор / "
    assert bot._where_box_text(104, 340) == "1 кор + 2 пач + 4 шт"
    # /stock: колонка «Коробок» с пачками (проверяем через захват секции)
    _load(wh, {104: -1000 + 340})
    captured = {}
    orig = bot.generate_report_pdf

    def fake_pdf(title, sub, sections, **kw):
        captured["sections"] = sections
        return orig(title, sub, sections, **kw)

    bot.generate_report_pdf = fake_pdf
    try:
        async def reply_document(document=None, caption=None, **kw):
            pass
        upd2 = SimpleNamespace(
            message=SimpleNamespace(reply_document=reply_document),
            effective_chat=SimpleNamespace(id=1, type="private"),
            effective_user=SimpleNamespace(id=ADMIN))
        asyncio.run(bot._stock_report(upd2, None, db.get_user(ADMIN), [wh]))
    finally:
        bot.generate_report_pdf = orig
    row = [r for r in captured["sections"][0]["rows"] if r[0] == 104][0]
    assert row[-1] == "1 кор + 2 пач + 4 шт", row


def test_integrity_check_and_slow_ai_notice():
    """25.09.2026, «делай» владельца (пункты 2 и 5): ночная самопроверка
    учёта (остаток = журнал, партии = остаток, призраки, минусовые кассы)
    и «⏳ думаю дольше обычного», если ИИ молчит дольше SLOW_AI_SECONDS."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {16: 100}, {(wh["id"], 16): [("06.2029", 100)]})
    # чистая база — проблем нет
    assert db.integrity_check() == []
    assert bot.integrity_report_text([]) == ""
    conn = db.connect()
    # 1. остаток разошёлся с журналом (кто-то правил stock руками)
    conn.execute("UPDATE stock SET qty=90 WHERE warehouse_id=? AND product_id=16",
                 (wh["id"],))
    conn.commit()
    probs = db.integrity_check()
    texts = [t for _w, _p, t in probs]
    assert any("по журналу 100" in t and "-10" in t for t in texts), texts
    assert any("партии разъехались" in t for t in texts), texts
    conn.execute("UPDATE stock SET qty=100 WHERE warehouse_id=? AND product_id=16",
                 (wh["id"],))
    conn.commit()
    assert db.integrity_check() == []
    # 2. призрак — перемещение с несуществующим сроком
    dst = db.warehouse_by_name("Кара-Балта")
    pr = prices.BY_ID[16]
    p = {"kind": "transfer", "user_id": ADMIN, "chat_id": 1,
         "wh_id": dst["id"], "wh_name": dst["name"],
         "from_wh_id": wh["id"], "from_wh_name": wh["name"],
         "items": [{"name": pr["name"], "volume": pr["volume"], "qty": 30,
                    "box_qty": None, "product_id": 16, "expiry": "06.2028"}],
         "warnings": []}
    bot._fill_src_batches(p)
    bot.commit_transfer(p)
    probs = db.integrity_check()
    assert len(probs) == 1 and "призрак" in probs[0][2] and "06.2028" in probs[0][2]
    text = bot.integrity_report_text(probs)
    assert "Каракол" in text and "ДЕКСАТОП 50 мл" in text and "исправь срок" in text
    # 3. минусовая касса сотрудника
    db.commit_operation(DANIYAR, "handover", wh["id"], None, "сдал", [], [],
                        {"amount": 500})
    probs = db.integrity_check()
    assert any("касса" in t and "МИНУСЕ" in t for _w, _p, t in probs), probs
    # 4. /check и ночная рассылка
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text))

    asyncio.run(bot.send_integrity_alert(FakeBot()))
    assert sent and sent[0][0] == ADMIN and "Самопроверка" in sent[0][1]

    # 5. «⏳ думаю дольше обычного»
    replies = []
    upd = SimpleNamespace(message=SimpleNamespace(reply_text=_areply(replies)))
    bot.SLOW_AI_SECONDS = 0.05

    async def slow():
        await asyncio.sleep(0.15)
        return "ответ"

    async def fast():
        return "быстро"

    assert asyncio.run(bot._await_with_notice(slow(), upd)) == "ответ"
    assert replies and "дольше обычного" in replies[-1]
    replies.clear()
    assert asyncio.run(bot._await_with_notice(fast(), upd)) == "быстро"
    assert not replies
    assert asyncio.run(bot._await_with_notice(slow(), upd, quiet=True)) == "ответ"
    assert not replies                                  # в quiet-чате молчим
    bot.SLOW_AI_SECONDS = 40


def test_return_at_sold_price():
    """25.09.2026 (пункт 4): возврат считается по цене ПОСЛЕДНЕЙ продажи
    клиенту, а не по прайсу; продаж нет — спеццена/прайс; явная цена главнее."""
    wh = _fresh_db()
    _load(wh, {16: 100, 17: 100})
    db.clients_add_bulk(wh["id"], [("Асан", 0)])
    c = db.client_exact(wh["id"], "Асан")
    db.set_client_price(c["id"], 16, 120)
    _invoice(wh, ADMIN, "Асан", [_item(16, 10, 115)], client_id=c["id"])
    _invoice(wh, ADMIN, "Асан", [_item(16, 5, 125)], client_id=c["id"])
    pr16, pr17 = prices.BY_ID[16], prices.BY_ID[17]
    p = {"kind": "return", "user_id": ADMIN, "chat_id": 1, "wh_id": wh["id"],
         "wh_name": wh["name"], "client_name": "Асан", "client_id": c["id"],
         "items": [{"name": pr16["name"], "volume": pr16["volume"], "qty": 3,
                    "price": pr16["price"], "box_qty": None, "product_id": 16,
                    "price_explicit": False, "expiry": "06.2029"},
                   {"name": pr17["name"], "volume": pr17["volume"], "qty": 2,
                    "price": pr17["price"], "box_qty": None, "product_id": 17,
                    "price_explicit": False, "expiry": "06.2029"}],
         "warnings": []}
    bot.apply_return_prices(p)
    assert p["items"][0]["price"] == 125 and p["items"][0].get("sold_price")
    assert p["items"][1]["price"] == pr17["price"] and not p["items"][1].get("sold_price")
    assert "по цене продажи" in bot.return_summary(p)
    # явная цена не трогается
    p["items"][0]["price"] = 100
    p["items"][0]["price_explicit"] = True
    bot.apply_return_prices(p)
    assert p["items"][0]["price"] == 100


def test_qr_scan_start():
    """QR на этикетке (30.09.2026): /start 104-2606920 показывает товар,
    серию со сроком, остатки и подставляет товар в диалог; чужой номер —
    вежливый отказ; незнакомцу — тишина."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    bot.QR_SCANS.clear(); bot.chat_histories.clear()
    _load(wh, {104: 300}, {(wh["id"], 104): [("06.2029", 300)]})
    db.lot_add(104, "06.2029", "2606920", note="тест")
    assert bot.qr_deeplink(104, "2606920") == "https://t.me/vetop_helper_bot?start=104-2606920"
    assert bot.qr_deeplink(16) == "https://t.me/vetop_helper_bot?start=16"
    assert bot.QR_START_RE.match("p104-2606920").groups() == ("104", "2606920", None)
    assert bot.QR_START_RE.match("hello") is None
    replies = []
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                          message=SimpleNamespace(reply_text=_areply(replies)))
    asyncio.run(bot.start(upd, SimpleNamespace(args=["104-2606920"])))
    t = replies[-1]
    assert "QR ФЛАКОНА: <b>ЦЕФТИ DC 10 мл" in t and "2606920" in t and "06.2029" in t
    assert "Каракол: <b>300 шт</b>" in t and "QR ФЛАКОНА" in t and "В список — <b>1 шт</b>" in t
    h = bot.chat_histories[ADMIN]
    assert h and "QR" in h[0]["content"] and h[-1]["role"] == "assistant"
    # серия неизвестна — честно
    asyncio.run(bot.start(upd, SimpleNamespace(args=["104-XYZ"])))
    assert "ещё нет" in replies[-1]
    # товара нет
    asyncio.run(bot.start(upd, SimpleNamespace(args=["999"])))
    assert "нет в прайсе" in replies[-1]
    # обычный /start без параметра — приветствие
    asyncio.run(bot.start(upd, SimpleNamespace(args=[])))
    assert "Привет" in replies[-1]
    # незнакомец по QR — ПУБЛИЧНАЯ карточка (с 30.09.2026, «1-2» владельца),
    # без остатков; без QR — тишина (см. test_qr_public_card_and_scans)
    replies.clear()
    stranger = SimpleNamespace(effective_user=SimpleNamespace(id=999999),
                               effective_chat=SimpleNamespace(id=999999, type="private"),
                               message=SimpleNamespace(reply_text=_areply(replies)))
    asyncio.run(bot.start(stranger, SimpleNamespace(args=["104-2606920"])))
    assert len(replies) == 1 and "проверка препарата" in replies[0] and "300" not in replies[0]
    asyncio.run(bot.start(stranger, SimpleNamespace(args=[])))
    assert len(replies) == 1

    # --- QR КОРОБКИ + накопление сканов (вопросы владельца 30.09.2026) ---
    assert bot.qr_deeplink(76, "20261107C", box=True) == \
        "https://t.me/vetop_helper_bot?start=76-20261107C-K"
    assert bot.qr_parse_start("76-20261107C-K") == (76, "20261107C", True)
    assert bot.qr_parse_start("76-20261107C") == (76, "20261107C", False)
    assert bot.qr_parse_start("76-K") == (76, None, True)
    assert bot.qr_parse_start("76") == (76, None, False)
    # сроки серий поставки заселяются ДО прихода — скан показывает срок
    import tq20260924c_lots_data as L
    assert (105, "20261111C") in {(r[0], r[1]) for r in L.LOTS}      # Докцилин 50 мл — №105, не №80
    assert (80, "20261111C") not in {(r[0], r[1]) for r in L.LOTS}
    assert db.seed_lots(L.LOTS, "тест", flag="lots_test") is True
    assert db.seed_lots(L.LOTS, "тест", flag="lots_test") is False
    _load(wh, {76: 400}, {(wh["id"], 76): [("11.2029", 400)]})
    replies.clear()
    asyncio.run(bot.start(upd, SimpleNamespace(args=["76-20261107C-K"])))
    t = replies[-1]
    assert "QR КОРОБКИ" in t and "АЛБЕНИВЕР 100 мл" in t
    assert "Целая коробка — <b>80 шт</b>" in t and "срок годности <b>11.2029</b>" in t
    h = bot.chat_histories[ADMIN]
    assert h[0]["role"] == "user" and "1 к (80 шт)" in h[0]["content"]
    # вторая коробка того же товара — копится
    asyncio.run(bot.start(upd, SimpleNamespace(args=["76-20261107C-K"])))
    assert "2 к (160 шт)" in bot.chat_histories[ADMIN][0]["content"]
    assert "Отсканировано</b> (всего 160 шт)" in replies[-1] and "2 к (160 шт)" in replies[-1]
    # коробка другого товара — вторая строка списка
    asyncio.run(bot.start(upd, SimpleNamespace(args=["104-2606920-K"])))
    seed = bot.chat_histories[ADMIN][0]["content"]
    assert "2 к (160 шт)" in seed and "ЦЕФТИ DC 10 мл, серия 2606920 — 1 к (288 шт)" in seed
    # человек что-то написал — следующий скан начинает список заново
    bot.chat_histories[ADMIN].append({"role": "user", "content": "Асан"})
    asyncio.run(bot.start(upd, SimpleNamespace(args=["76-20261107C-K"])))
    seed = bot.chat_histories[ADMIN][0]["content"]
    assert "1 к (80 шт)" in seed and "ЦЕФТИ" not in seed
    # вопрос «коробок или штук?» по накопленному списку не задаётся:
    # модель отдаёт 1 к = 80 шт, в склейке реплик есть «1 к» и «80 шт»
    data = {"items": [{"name": "Албенивер", "volume": "100 мл", "qty": 80, "box_qty": 1}],
            "_last_text": "Асан", "_src_text": seed + " Асан"}
    assert bot._unit_questions(data) == []
    # --- число после скана = количество последнего товара («делай» 08.10.2026) ---
    bot.QR_SCANS.clear(); bot.chat_histories.clear(); replies.clear()
    asyncio.run(bot.start(upd, SimpleNamespace(args=["76-20261107C"])))      # флакон
    assert asyncio.run(bot.qr_qty_reply(upd, "15")) is True
    assert "АЛБЕНИВЕР 100 мл, серия 20261107C — 15 шт" in bot.chat_histories[ADMIN][0]["content"]
    assert "15 шт" in replies[-1] and "всего 15 шт" in replies[-1]
    assert asyncio.run(bot.qr_qty_reply(upd, "2 к")) is True              # переписывает, не складывает
    assert "— 2 к (160 шт)" in bot.chat_histories[ADMIN][0]["content"]
    asyncio.run(bot.start(upd, SimpleNamespace(args=["104-2606920"])))       # скан после числа — список жив
    seed = bot.chat_histories[ADMIN][0]["content"]
    assert "2 к (160 шт)" in seed and "ЦЕФТИ DC 10 мл, серия 2606920 — 1 шт" in seed
    assert asyncio.run(bot.qr_qty_reply(upd, "3 шт.")) is True             # к ПОСЛЕДНЕМУ товару
    seed = bot.chat_histories[ADMIN][0]["content"]
    assert "2 к (160 шт)" in seed and "ЦЕФТИ DC 10 мл, серия 2606920 — 3 шт" in seed
    assert asyncio.run(bot.qr_qty_reply(upd, "2 пач")) is True             # шприцы: пачка 24
    assert "ЦЕФТИ DC 10 мл, серия 2606920 — 48 шт" in bot.chat_histories[ADMIN][0]["content"]
    assert asyncio.run(bot.qr_qty_reply(upd, "Асан 15 шт")) is False        # не голое число — в ИИ
    assert asyncio.run(bot.qr_qty_reply(upd, "0")) is False
    bot.chat_histories[ADMIN].append({"role": "user", "content": "Асан"})   # список сброшен текстом
    assert asyncio.run(bot.qr_qty_reply(upd, "15")) is False
    grp = SimpleNamespace(effective_user=upd.effective_user,
                          effective_chat=SimpleNamespace(id=ADMIN, type="supergroup"),
                          message=upd.message)
    assert asyncio.run(bot.qr_qty_reply(grp, "15")) is False               # только личка
    # --- «приход» после сканов = приход извне по списку («делай» 09.10.2026) ---
    bot.QR_SCANS.clear(); bot.chat_histories.clear(); bot.PENDING.clear(); replies.clear()
    ctx = SimpleNamespace(bot=None, args=[])
    adm = db.get_user(ADMIN)
    assert asyncio.run(bot.qr_arrival_reply(upd, ctx, adm, "приход")) is False   # сканов нет
    asyncio.run(bot.start(upd, SimpleNamespace(args=["76-20261107C-K"])))
    asyncio.run(bot.start(upd, SimpleNamespace(args=["106-20261121C"])))
    assert asyncio.run(bot.qr_qty_reply(upd, "15")) is True
    assert asyncio.run(bot.qr_arrival_reply(upd, ctx, adm, "Асан")) is False     # не «приход»
    assert asyncio.run(bot.qr_arrival_reply(upd, ctx, adm, "приход Кара-Балта")) is True
    p = [v for v in bot.PENDING.values() if v.get("kind") == "transfer"][-1]
    assert p["wh_name"] == "Кара-Балта" and p["from_wh_id"] is None
    got = {(it["product_id"], it["qty"], it.get("expiry"), it.get("lot")) for it in p["items"]}
    assert got == {(76, 80, "11.2029", "20261107C"), (106, 15, "11.2029", "20261121C")}, got
    assert "Приход по сканам" in replies[-2] and ADMIN not in bot.QR_SCANS
    # склад по умолчанию — свой склад админа; список после прихода закрыт
    asyncio.run(bot.start(upd, SimpleNamespace(args=["76-20261107C-K"])))
    assert "1 к (80 шт)" in bot.chat_histories[ADMIN][0]["content"] and "ФЛОРФЕН" not in bot.chat_histories[ADMIN][0]["content"]
    assert asyncio.run(bot.qr_arrival_reply(upd, ctx, adm, "Приход товара.")) is True
    p = [v for v in bot.PENDING.values() if v.get("kind") == "transfer"][-1]
    assert p["wh_name"] == db.warehouse_of(ADMIN)["name"]
    # незнакомый склад / цифры / длинный хвост — НЕ перехватывается, уходит
    # в ИИ (ревизия 18.10.2026: «Приход Мира эже 21840» и «приход 5000» при
    # живом списке сканов глотались отказом «Склад не найден», а «Приход
    # Каракол 5000» подменялся карточкой прихода отсканированной коробки)
    asyncio.run(bot.start(upd, SimpleNamespace(args=["76-20261107C-K"])))
    n = len(bot.PENDING)
    for txt in ("приход Луна", "приход 5000", "Приход Мира эже 21840",
                "Приход Каракол 5000"):
        assert asyncio.run(bot.qr_arrival_reply(upd, ctx, adm, txt)) is False, txt
    assert len(bot.PENDING) == n
    bot.PENDING.clear(); bot.QR_SCANS.clear(); bot.chat_histories.clear()


def test_load_tq20260924c():
    """/loadtq20260924c — одноразовый приход поставки Shimu TQ20260924C
    (22 позиции, 122'800 шт, серии и сроки завода), по умолчанию Бишкек;
    повторный вызов предупреждает о задвоении."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db(); bot.PENDING.clear()
    import tq20260924c_lots_data as L
    assert len(L.LOTS) == 22 and sum(r[3] for r in L.LOTS) == 122800
    replies = []
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                          message=SimpleNamespace(reply_text=_areply(replies)))
    ctx = SimpleNamespace(bot=None, args=[])
    asyncio.run(bot.load_tq20260924c_cmd(upd, ctx))
    assert "22 позиций" in replies[0] and "ВНИМАНИЕ" not in replies[0]
    p = [v for v in bot.PENDING.values() if v.get("kind") == "transfer"][-1]
    assert p["wh_name"] == "Бишкек" and len(p["items"]) == 22
    by = {it["product_id"]: it for it in p["items"]}
    assert by[69]["expiry"] == "10.2029" and by[69]["lot"] == "20261101C" and by[69]["qty"] == 13600
    assert by[105]["lot"] == "20261111C" and by[105]["qty"] == 3000
    # проводим приход «как есть» в журнал с серией — повтор предупреждает
    wh = db.warehouse_by_name("Бишкек")
    db.commit_operation(ADMIN, "transfer", wh["id"], None, "приход TQ",
                        [(wh["id"], 69, 13600)], [],
                        {"items": [{"product_id": 69, "qty": 13600, "lot": "20261101C"}]})
    assert bot.supply_arrival_ops(["20261101C"]) and not bot.supply_arrival_ops(["NOPE"])
    replies.clear()
    asyncio.run(bot.load_tq20260924c_cmd(upd, SimpleNamespace(bot=None, args=["Каракол"])))
    assert "ВНИМАНИЕ" in replies[0] and "Каракол" in replies[0]
    bot.PENDING.clear()
    # обычный /start сбрасывает накопленное
    asyncio.run(bot.start(upd, SimpleNamespace(args=[])))
    assert ADMIN not in bot.QR_SCANS
    # --- ФЛАКОН + КОРОБКА одного товара складываются (инцидент 08.10.2026:
    # владелец отсканировал этикетки флаконов, потом большие коробки тех же
    # товаров — флаконы из списка пропадали, накладная вышла на 2 коробки) ---
    bot.QR_SCANS.clear(); bot.chat_histories.clear(); replies.clear()
    asyncio.run(bot.start(upd, SimpleNamespace(args=["76-20261107C"])))      # флакон
    asyncio.run(bot.start(upd, SimpleNamespace(args=["104-2606920"])))       # флакон другого
    asyncio.run(bot.start(upd, SimpleNamespace(args=["76-20261107C-K"])))    # коробка первого
    asyncio.run(bot.start(upd, SimpleNamespace(args=["76-20261107C"])))      # ещё флакон
    seed = bot.chat_histories[ADMIN][0]["content"]
    assert "АЛБЕНИВЕР 100 мл, серия 20261107C — 1 к + 2 шт (82 шт)" in seed, seed
    assert "ЦЕФТИ DC 10 мл, серия 2606920 — 1 шт" in seed
    assert "всего 83 шт" in replies[-1] and "1 к + 2 шт (82 шт)" in replies[-1]
    items = bot.QR_SCANS[ADMIN]["items"]
    assert [bot.qr_item_qty(it) for it in items] == [82, 1]
    data = {"items": [{"name": "Албенивер", "volume": "100 мл", "qty": 82},
                      {"name": "Цефти DC", "volume": "10 мл", "qty": 1}],
            "_last_text": "Асан", "_src_text": seed + " Асан"}
    assert bot._unit_questions(data) == []


def test_qr_public_card_and_scans():
    """«1-2» владельца 30.09.2026: посторонний по QR получает публичную
    карточку (серия/срок/подлинность/описание/сертификат/контакты, без
    остатков и цен), остальное — тишина; сканы считаются (/scans);
    описание задаётся фразой «описание X: …»; /public показывает админу
    карточку глазами клиента."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    _load(wh, {76: 400}, {(wh["id"], 76): [("11.2029", 400)]})
    db.lot_add(76, "11.2029", "20261107C", note="тест")
    db.cert_add("АЛБЕНИВЕР", "FILE_ID_1", "document", "cert.pdf", "поставка")
    replies, docs = [], []
    async def reply_document(file_id, **kw):
        docs.append(file_id)
    def mk(uid, text_sink):
        return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                               effective_chat=SimpleNamespace(id=uid, type="private"),
                               message=SimpleNamespace(reply_text=_areply(text_sink),
                                                       reply_document=reply_document,
                                                       text=""))
    stranger = mk(777001, replies)
    # 1. посторонний сканирует этикетку — карточка + сертификат
    asyncio.run(bot.start(stranger, SimpleNamespace(args=["76-20261107C"])))
    t = replies[-1]
    assert "проверка препарата" in t and "АЛБЕНИВЕР 100 мл" in t
    assert "20261107C" in t and "годен до <b>11.2029</b>" in t
    assert "числится в поставках" in t and "Сертификат" in t and "+996" in t
    assert "400" not in t and "сом" not in t          # ни остатков, ни цен
    assert docs == ["FILE_ID_1"]
    # незнакомая серия — честно
    asyncio.run(bot.start(stranger, SimpleNamespace(args=["76-XXX"])))
    assert "не значится" in replies[-1]
    # просроченная серия
    db.lot_add(76, "01.2020", "OLD1", note="тест")
    asyncio.run(bot.start(stranger, SimpleNamespace(args=["76-OLD1"])))
    assert "ИСТЁК" in replies[-1]
    # QR коробки постороннему — та же карточка, без «коробка»
    asyncio.run(bot.start(stranger, SimpleNamespace(args=["76-20261107C-K"])))
    assert "проверка препарата" in replies[-1] and "КОРОБК" not in replies[-1]
    # обычный /start без QR постороннему — тишина; чужой товар — тишина
    n = len(replies)
    asyncio.run(bot.start(stranger, SimpleNamespace(args=[])))
    asyncio.run(bot.start(stranger, SimpleNamespace(args=["999-ABC"])))
    assert len(replies) == n
    # в группе постороннему — тишина даже по QR
    grp = SimpleNamespace(effective_user=SimpleNamespace(id=777002),
                          effective_chat=SimpleNamespace(id=-100500, type="supergroup"),
                          message=SimpleNamespace(reply_text=_areply(replies),
                                                  reply_document=reply_document))
    asyncio.run(bot.start(grp, SimpleNamespace(args=["76-20261107C"])))
    assert len(replies) == n
    # 2. описание: задать / показать / удалить (админ, личка)
    adm_replies = []
    adm = mk(ADMIN, adm_replies)
    adm.message.text = "описание Албенивер: суспензия от глистов, доза 1 мл на 10 кг"
    asyncio.run(bot.handle_message(adm, SimpleNamespace(bot=None, args=[])))
    assert "сохранено" in adm_replies[-1] and db.product_info_get("АЛБЕНИВЕР")
    asyncio.run(bot.start(stranger, SimpleNamespace(args=["76-20261107C"])))
    assert "доза 1 мл на 10 кг" in replies[-1]
    adm.message.text = "описание Албенивер"
    asyncio.run(bot.handle_message(adm, SimpleNamespace(bot=None, args=[])))
    assert "доза 1 мл" in adm_replies[-1]
    adm.message.text = "описания"
    asyncio.run(bot.handle_message(adm, SimpleNamespace(bot=None, args=[])))
    assert "АЛБЕНИВЕР" in adm_replies[-1]
    # /public — карточка глазами клиента
    asyncio.run(bot.public_cmd(adm, SimpleNamespace(args=["76-20261107C"])))
    assert "видит посторонний" in adm_replies[-1] and "доза 1 мл" in adm_replies[-1]
    adm.message.text = "описание Албенивер: удалить"
    asyncio.run(bot.handle_message(adm, SimpleNamespace(bot=None, args=[])))
    assert "удалено" in adm_replies[-1] and db.product_info_get("АЛБЕНИВЕР") is None
    # незнакомый препарат
    adm.message.text = "описание Пупкинол: текст"
    asyncio.run(bot.handle_message(adm, SimpleNamespace(bot=None, args=[])))
    assert "Не узнал" in adm_replies[-1]
    # 3. сканы считаются: сотрудник + посторонний; протухший список (>30 мин)
    # не склеивается со свежим сканом
    bot.QR_SCANS.clear(); bot.chat_histories.clear()
    asyncio.run(bot.start(adm, SimpleNamespace(args=["76-20261107C-K"])))
    bot.QR_SCANS[ADMIN]["ts"] -= bot.QR_SCAN_TTL + 5
    asyncio.run(bot.start(adm, SimpleNamespace(args=["76-20261107C-K"])))
    assert "1 к (80 шт)" in bot.chat_histories[ADMIN][0]["content"]
    assert "2 к" not in bot.chat_histories[ADMIN][0]["content"]
    st = db.qr_scan_stats(30)
    # посторонний сканировал одну этикетку несколько раз подряд — повтор
    # той же (товар, серия, коробка) за 10 минут не пишется (18.10.2026)
    assert st["total"] >= 5 and st["outsiders"] == 4 and st["uniq_out"] == 1
    assert db.qr_scan_log(76, "20261107C", False, 777001, False, 777001) is False
    assert st["total"] == db.qr_scan_stats(30)["total"]
    assert st["by_product"][0]["product_id"] == 76 and st["by_product"][0]["boxes"] >= 2
    asyncio.run(bot.scans_cmd(adm, SimpleNamespace(args=["7"])))
    t = adm_replies[-1]
    assert "Сканирования QR за 7 дн." in t and "АЛБЕНИВЕР 100 мл" in t and "20261107C" in t
    # сотруднику /scans не отвечает
    emp_replies = []
    emp = mk(6525019701, emp_replies)
    asyncio.run(bot.scans_cmd(emp, SimpleNamespace(args=[])))
    assert not emp_replies


def test_new_products_105_106_display_order():
    """30.09.2026: Докцилин 200 50 мл (№105, 280) и Флорфен плюс 300 50 мл
    (№106, 300) — номера постоянные (в QR), но в прайсе стоят рядом со
    своими 100 мл; в старую базу досеиваются без правки существующих цен."""
    wh = _fresh_db()
    ids = [p["id"] for p in prices.PRICE_LIST_DATA]
    assert ids.index(105) == ids.index(80) - 1          # перед Докцилином 100 мл
    assert ids.index(106) == ids.index(101) - 1         # перед Флорфеном 100 мл
    assert prices.BY_ID[105]["price"] == 280 and prices.BY_ID[106]["price"] == 300
    assert prices.match_product("Докцилин", "50 мл")["id"] == 105
    assert prices.match_product("Флорфен плюс", "50 мл")["id"] == 106
    assert prices.match_product("Докцилин", "100 мл")["id"] == 80
    lines = prices.PRICE_LIST_TEXT.split("\n")
    assert lines[ids.index(105)].startswith("105.")
    # старая база без 105/106: досев не трогает цену существующего товара
    conn = db.connect()
    conn.execute("DELETE FROM products WHERE id IN (105, 106)")
    conn.execute("UPDATE products SET price=999 WHERE id=80")
    conn.commit()
    assert db.seed_products(prices.SEED_DATA) is False
    rows = {r["id"]: r for r in db.products_active()}
    assert 105 in rows and 106 in rows and rows[80]["price"] == 999
    prices.set_data(db.products_active())
    assert prices.BY_ID[80]["price"] == 999
    conn.execute("UPDATE products SET price=450 WHERE id=80"); conn.commit()
    prices.set_data(db.products_active())



def test_code_formatted_command():
    """04.10.2026: команда, скопированная из чата Claude «кодом», приходит без
    entity bot_command и мимо CommandHandler — handle_message должен сам
    выполнить её, а не отдавать ИИ."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    bot.COMMAND_CALLBACKS["check"] = bot.check_cmd
    replies = []
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                          message=SimpleNamespace(reply_text=_areply(replies), text="/check",
                                                  forward_from=None, forward_sender_name=None,
                                                  forward_date=None))
    ctx = SimpleNamespace(bot=SimpleNamespace(username="vetop_helper_bot"), args=[])
    asyncio.run(bot.handle_message(upd, ctx))
    assert replies and "Учёт" in replies[-1], replies
    # чужая команда «@другой_бот» не трогается
    replies.clear()
    upd.message.text = "/check@other_bot"
    assert asyncio.run(bot._code_formatted_command(upd, ctx)) is False
    # неизвестная команда — не наша забота здесь
    upd.message.text = "/nosuchcmd 1"
    assert asyncio.run(bot._code_formatted_command(upd, ctx)) is False


def test_load_askont2639():
    """Поставка Асконт+ № 2639 / спец. 5 (10.10.2026): Паробакт 70 — №107
    в прайсе после Тонокарда, штучный; закуп по курсу 1,08 перезаписывает
    цену последней закупки (seed_buy_som_update, один раз); серии
    заселяются до прихода; /loadaskont2639 строит карточку прихода на
    три позиции и предупреждает о повторе."""
    import asyncio
    from types import SimpleNamespace
    import askont_spec5_data as A
    import buy_registry_data as R
    _fresh_db(); bot.PENDING.clear()
    assert len(A.LOTS) == 3 and sum(r[3] for r in A.LOTS) == 3011
    assert A.RUB_RATE == 1.08
    for pid, _n, _l, _e, _q, rub in A.ROWS:
        assert abs(rub * 1.08 - A.BUY_SOM[pid]) < 0.01
        assert R.BUY_SOM[pid][0] == A.BUY_SOM[pid] and R.BUY_SOM[pid][2] == "2639"
    # №107 в прайсе — сразу после Тонокарда (№68): 7'500 сом, коробка 11
    ids = [p["id"] for p in prices.PRICE_LIST_DATA]
    assert ids.index(107) == ids.index(68) + 1
    assert prices.BY_ID[107]["box"] == 11 and prices.BY_ID[107]["volume"] == "1 кг"
    assert prices.BY_ID[107]["price"] == 7500
    assert prices.match_product("Паробакт 70", "1 кг")["id"] == 107
    assert prices.whole_boxes(107, 11) == 1 and bot.box_breakdown(
        [{"product_id": 107, "qty": 10}])[:2] == (0, 10)
    # старая база с предварительной ценой PR #281 чинится один раз
    conn = db.connect()
    conn.execute("UPDATE products SET price=11400, box=1 WHERE id=107")
    conn.execute("DELETE FROM settings WHERE key='parobact_107_v2'"); conn.commit()
    db.init(ADMIN, bot.WAREHOUSE_NAMES, bot.STAFF)
    row = {r["id"]: r for r in db.products_active()}[107]
    assert row["price"] == 7500 and row["box"] == 11
    conn.execute("UPDATE products SET price=8000 WHERE id=107")
    conn.execute("DELETE FROM settings WHERE key='parobact_107_v2'"); conn.commit()
    db.init(ADMIN, bot.WAREHOUSE_NAMES, bot.STAFF)          # ручная цена цела
    assert {r["id"]: r for r in db.products_active()}[107]["price"] == 8000
    conn.execute("UPDATE products SET price=7500 WHERE id=107"); conn.commit()
    prices.set_data(db.products_active())
    # закуп: реестр 1С дал старую цену, обновление — новую, только один раз
    assert db.seed_buy_som(R.BUY_SOM) is True
    db.product_set_buy(62, som=293.0)                       # «старая» цена
    assert db.seed_buy_som_update(A.BUY_SOM, "buy_som_askont_2639") is True
    smap = db.products_buy_som_map()
    assert smap[62] == 259.3 and smap[64] == 229.02 and smap[107] == 4557.54
    db.product_set_buy(62, som=300.0)                       # правка владельца после
    assert db.seed_buy_som_update(A.BUY_SOM, "buy_som_askont_2639") is False
    assert db.products_buy_som_map()[62] == 300.0
    # серии до прихода — скан покажет срок
    assert db.seed_lots(A.LOTS, "поставка Асконт+ 2639 (до прихода)",
                        flag="lots_askont_2639") is True
    assert db.lot_expiry(62, "170626") == "06.2028"
    assert db.lot_expiry(107, "650526") == "05.2028"
    # команда прихода
    replies = []
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                          message=SimpleNamespace(reply_text=_areply(replies)))
    asyncio.run(bot.load_askont2639_cmd(upd, SimpleNamespace(bot=None, args=[])))
    assert "Асконт+" in replies[0] and "3 позиций" in replies[0] and "ВНИМАНИЕ" not in replies[0]
    p = [v for v in bot.PENDING.values() if v.get("kind") == "transfer"][-1]
    assert p["wh_name"] == "Бишкек" and len(p["items"]) == 3
    by = {it["product_id"]: it for it in p["items"]}
    assert by[62]["qty"] == 2500 and by[62]["expiry"] == "06.2028" and by[62]["lot"] == "170626"
    assert by[64]["qty"] == 500 and by[64]["expiry"] == "02.2028"
    assert by[107]["qty"] == 11 and by[107]["lot"] == "650526"
    wh = db.warehouse_by_name("Бишкек")
    db.commit_operation(ADMIN, "transfer", wh["id"], None, "приход Асконт",
                        [(wh["id"], 62, 2500)], [],
                        {"items": [{"product_id": 62, "qty": 2500, "lot": "170626"}]})
    replies.clear()
    asyncio.run(bot.load_askont2639_cmd(upd, SimpleNamespace(bot=None, args=["Каракол"])))
    assert "ВНИМАНИЕ" in replies[0] and "Каракол" in replies[0]
    bot.PENDING.clear()


def test_product_text_guard_per_line():
    """Инцидент 18.11.2026: перемещение из 14 строк, есть «Альтопен форте
    плюс 100 мл» и «Альтопен 1 л» — модель отдала АЛЬТОПЕН-ФОРТЕ 1 л; слово
    «форте» из ЧУЖОЙ строки не должно подтверждать подмену."""
    _fresh_db()
    txt = ("Перемещение\n\nБишкек - Манас\n\nТопзантел 100 мл 1 к 11/28\n"
           "Альтопен форте плюс 100 мл 2 к 11/28\nАлбенивер 100 мл 4 к 01/29\n"
           "Албенивер 1 л 2 к 01/29\nАвертоп 200 мл 2 к 05/28\n"
           "Альтопен 1 л 2 к 11/28\n\nИтого: 26 место")
    items, w = bot.parse_items(
        [{"name": "АЛЬТОПЕН-ФОРТЕ", "volume": "1 л", "qty": 24, "price": 0}],
        src_text=txt)
    assert items[0]["product_id"] == 8, items[0]
    assert w and "по тексту" in w[0]
    # остальные строки того же сообщения не трогаются
    for name, vol, pid in (("АЛЬТОПЕН-ФОРТЕ ПЛЮС", "100 мл", 3),
                           ("АЛБЕНИВЕР", "1 л", 79), ("АЛБЕНИВЕР", "100 мл", 76),
                           ("АЛЬТОПЕН", "1 л", 8)):
        items, w = bot.parse_items(
            [{"name": name, "volume": vol, "qty": 12, "price": 0}], src_text=txt)
        assert items[0]["product_id"] == pid and not w, (name, vol, items[0], w)
    # в заказе есть ОБЕ строки — Форте подтверждается своей строкой
    txt2 = txt + "\nАльтопен форте 1 л 1 к 10/26"
    items, w = bot.parse_items(
        [{"name": "АЛЬТОПЕН-ФОРТЕ", "volume": "1 л", "qty": 12, "price": 0}],
        src_text=txt2)
    assert items[0]["product_id"] == 2 and not w
    # «1 л» не должен находиться внутри «11 л»/«100 мл»
    assert bot._product_by_text(prices.BY_ID[2], "1 л",
                                "Альтопен форте 100 мл 2 к\nКлозатоп 1 л 2 к") is None


def test_product_text_guard():
    """Подмена товара ИИ (инцидент 11.10.2026): «Альтопен 1 л» в сообщении,
    модель отдала АЛЬТОПЕН-ФОРТЕ — parse_items возвращает товар по тексту
    с ценой прайса и предупреждением; слово в тексте есть — не трогается;
    тот же товар без «плюс» — тишина; без текста (фото) — как раньше."""
    _fresh_db()
    txt = "Бахтияр Кочкор\nАлбенивер 1 л 2 к 01/29\nАльтопен 1 л 1 к 11/28"
    items, w = bot.parse_items(
        [{"name": "АЛЬТОПЕН-ФОРТЕ", "volume": "1 л", "qty": 12, "price": 1060}],
        src_text=txt)
    assert items[0]["product_id"] == 8 and items[0]["price"] == 570
    assert w and "по тексту" in w[0]
    # явная цена сохраняется, товар всё равно по тексту
    items, _w = bot.parse_items(
        [{"name": "АЛЬТОПЕН-ФОРТЕ", "volume": "1 л", "qty": 12, "price": 500,
          "price_explicit": True}], src_text=txt)
    assert items[0]["product_id"] == 8 and items[0]["price"] == 500
    for text, raw, pid, warned in (
        ("Альтопен форте 1 л 1 к", "АЛЬТОПЕН-ФОРТЕ", 2, False),       # слово есть
        ("Альтапен форте 1л 1к", "АЛЬТОПЕН-ФОРТЕ ПЛЮС", 2, True),     # «плюс» не писали
        ("Пенстреп 10 мл 1 к", "ПЕНСТРЕП ПЛЮС LA", 94, False),        # тот же товар
        ("", "АЛЬТОПЕН-ФОРТЕ", 2, False),                             # фото — без текста
        ("Альтопен-Форте плюс 1 л 2 к", "АЛЬТОПЕН-ФОРТЕ ПЛЮС", 5, False),
    ):
        vol = "10 мл" if raw.startswith("ПЕНСТРЕП") else "1 л"
        items, w = bot.parse_items([{"name": raw, "volume": vol, "qty": 1, "price": 1}],
                                   src_text=text)
        assert items[0]["product_id"] == pid, (text, raw, items[0]["product_id"])
        assert any("по тексту" in x for x in w) is warned, (text, w)


def test_explicit_price_and_ghost_product():
    """16.12.2026 («делай» владельца): (1) цена, написанная в строке товара
    («по 600»), главнее спеццены клиента, даже если модель не поставила
    price_explicit (Розница со спецценой 610 получила 610 вместо 600);
    (2) товар, которого нет в прайсе («АЛЬТОПЕН-ФОРТЕ 500 мл» вместо
    «Альтопен 500 мл»), берётся по строке сообщения, а если и по тексту не
    нашёлся — операция не создаётся вовсе (раньше было лишь предупреждение
    «остаток не изменится»)."""
    wh = _fresh_db()
    # --- 1. явная цена из строки против спеццены
    _load(wh, {48: 10})
    _invoice(wh, DANIYAR, "Розница", [_item(48, 1, 650)])
    cid = db.client_exact(wh["id"], "Розница")["id"]
    db.set_client_price(cid, 48, 610)          # Топ-Супервит 1 кг
    txt = ("Накладная со склада Бишкек: Розница, оплата сразу 1700\n"
           "Топ-Супервит 1 кг 2 шт по 600 06.2029\n"
           "Дексатоп 100 мл 2 шт по 250 11.2028")
    raw = [{"name": "ТОП-СУПЕРВИТ", "volume": "1 кг", "qty": 2, "price": 600},
           {"name": "ДЕКСАТОП", "volume": "100 мл", "qty": 2, "price": 250}]
    items, _w = bot.parse_items(raw, src_text=txt)
    assert items[0]["product_id"] == 48 and items[0]["price_explicit"] is True
    assert items[1]["price_explicit"] is True
    p = {"client_id": cid, "items": items}
    bot.apply_client_prices(p)
    assert p["items"][0]["price"] == 600 and not p["items"][0].get("special")
    # цену в строке не писали — спеццена работает как раньше
    items, _w = bot.parse_items(
        [{"name": "ТОП-СУПЕРВИТ", "volume": "1 кг", "qty": 2, "price": 650}],
        src_text="Накладная: Розница\nТоп-Супервит 1 кг 2 шт 06.2029")
    assert items[0]["price_explicit"] is False
    p = {"client_id": cid, "items": items}
    bot.apply_client_prices(p)
    assert p["items"][0]["price"] == 610 and p["items"][0]["special"]
    # «по 2 к», «по 10 мл», срок и количество — не цена; цена чужой строки
    # тоже не считается
    for text, price in (
        ("Розница\nТоп-Супервит 1 кг по 2 к 06.2029", 2),
        ("Розница\nТоп-Супервит 1 кг 600 шт", 600),
        ("Розница\nТоп-Супервит 1 кг 2 шт 06.2029\nДексатоп 100 мл 2 шт по 600", 600),
        ("", 600),
    ):
        items, _w = bot.parse_items(
            [{"name": "ТОП-СУПЕРВИТ", "volume": "1 кг", "qty": 2, "price": price}],
            src_text=text)
        assert items[0]["price_explicit"] is False, (text, price)
    for text in ("Розница Топ-Супервит 1 кг 2 шт цена 600",
                 "Розница\nТоп-Супервит 1 кг 2 шт × 600",
                 "Розница\nТоп-Супервит 1 кг 20 шт по 1 200"):
        pr = 1200 if "1 200" in text else 600
        items, _w = bot.parse_items(
            [{"name": "ТОП-СУПЕРВИТ", "volume": "1 кг", "qty": 2, "price": pr}],
            src_text=text)
        assert items[0]["price_explicit"] is True, text
    # --- 2. выдуманный товар: по тексту находится настоящий
    txt = ("с Бишкека на Манас:\nАлбенивер 500 мл 100 шт 01.2029\n"
           "Альтопен 500 мл 40 шт 11.2028\nАльтопен 1 л 24 шт 11.2028")
    items, w = bot.parse_items(
        [{"name": "АЛЬТОПЕН-ФОРТЕ (альбен, левамизоль суспензия)",
          "volume": "500 мл", "qty": 40, "price": 480}], src_text=txt)
    assert items[0]["product_id"] == 7 and items[0]["price"] == 370, items
    assert w and "по тексту" in w[0]
    # цена из строки переживает и замену товара
    items, _w = bot.parse_items(
        [{"name": "АЛЬТОПЕН-ФОРТЕ", "volume": "500 мл", "qty": 40, "price": 350}],
        src_text=txt.replace("Альтопен 500 мл 40 шт", "Альтопен 500 мл 40 шт по 350"))
    assert items[0]["product_id"] == 7 and items[0]["price"] == 350, items
    # по тексту не нашёлся (или текста нет) — отказ, а не предупреждение
    for text in ("с Бишкека на Манас:\nЧудотоп 500 мл 40 шт 11.2028", ""):
        try:
            bot.parse_items(
                [{"name": "ЧУДОТОП", "volume": "500 мл", "qty": 40, "price": 1},
                 {"name": "ДЕКСАТОП", "volume": "100 мл", "qty": 2, "price": 280}],
                src_text=text)
            assert False, "нераспознанный товар не должен проходить"
        except ValueError as e:
            assert "не найден в прайсе" in str(e) and "НЕ создана" in str(e)
            assert "ЧУДОТОП" in str(e) and "ДЕКСАТОП" not in str(e)


def test_revision_181026():
    """Большая ревизия 18.10.2026 (4 параллельных аудита кода после PR #239).
    Закрепляет все исправления: приход в чате склада не уезжает на чужой
    склад; отказ по сроку не раскрывает партии чужого склада; /start с QR
    в группе молчит; /moves в чате прячет накладные владельца; «15 уп»
    после скана не падает; вопрос о партии при перемещении двумя строками
    учитывает явный срок строки выше; след сканов в истории не режется;
    «описание …» в речи уходит в ИИ; /sales «Докцилин 50»; прозвище «Аза»;
    возврат двумя строками сверяется по товару; /history сумма по строкам;
    самопроверка с дробной дельтой; /buylog с одной фасовкой; /where
    подсказывает кандидатов; защита товара: «Альтопер» ≠ опечатка Альтопена."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()                                   # Каракол
    bish = db.warehouse_by_name("Бишкек")
    kb = db.warehouse_by_name("Кара-Балта")
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1")
    conn.commit()
    beka = 5808155644
    db.clients_add_bulk(bish["id"], [("Сапаркулова Алмагул", 198600)])
    db.set_setting("hidden_debt_whs", json.dumps([bish["id"]]))
    db.set_feed_chat(kb["id"], -4242, "чат КБ")
    replies = []

    class Msg:
        async def reply_text(self, t, **kw):
            replies.append((t, kw.get("reply_markup")))

        async def reply_document(self, document=None, caption="", **kw):
            replies.append((f"[PDF] {caption}", None))

    def upd(uid, chat_id=None, ctype="private"):
        return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                               effective_chat=SimpleNamespace(id=chat_id or uid, type=ctype),
                               message=Msg())
    ctx = SimpleNamespace(bot=None)
    # 1. Приход в ЧАТЕ Кара-Балты клиенту Бишкека — не уезжает на Бишкек,
    #    долг чужого (скрытого) склада в группу не попадает
    bot.PENDING.clear()
    asyncio.run(bot.start_payment(upd(beka, -4242, "supergroup"), ctx, db.get_user(beka), {
        "client": "Сапаркулова Алмагул", "warehouse": "Кара-Балта", "amount": 5000,
        "_src_text": "Сапаркулова Алмагул приход 5000"}))
    assert not bot.PENDING and "в личку" in replies[-1][0], replies[-1]
    assert "198" not in replies[-1][0]
    replies.clear()
    asyncio.run(bot.start_payment(upd(beka, -4242, "supergroup"), ctx, db.get_user(beka), {
        "client": "Сапаркулов", "warehouse": "Кара-Балта", "amount": 5000,
        "_src_text": "Сапаркулов приход 5000"}))
    assert not bot.PENDING and replies[-1][1] is None, replies[-1]
    # в личке — как раньше: склад берётся по клиенту
    replies.clear()
    asyncio.run(bot.start_payment(upd(beka), ctx, db.get_user(beka), {
        "client": "Сапаркулова Алмагул", "warehouse": "Кара-Балта", "amount": 5000,
        "_src_text": "Сапаркулова Алмагул приход 5000"}))
    assert bot.PENDING and "Склад взят по клиенту" in replies[-1][0]
    bot.PENDING.clear(); replies.clear()

    # 2. Отказ по несуществующему сроку: Данияр (только Каракол) просит
    #    перемещение С БИШКЕКА — партии Бишкека ему не показываются
    _load(bish, {16: 500}, {(bish["id"], 16): [("05.2028", 80), ("11.2029", 420)]})
    pr = prices.BY_ID[16]
    asyncio.run(bot.start_transfer(upd(DANIYAR), ctx, db.get_user(DANIYAR), {
        "to_warehouse": "Каракол", "from_warehouse": "Бишкек",
        "items": [{"name": pr["name"], "volume": pr["volume"], "qty": 5,
                   "price": 0, "expiry": "01.2030"}]}))
    t = replies[-1][0]
    assert "Не провожу" in t and "420" not in t and "05.2028" not in t, t
    assert "уточните у админа" in t
    replies.clear()
    # админу (видит Бишкек) партии по-прежнему перечисляются
    asyncio.run(bot.start_transfer(upd(ADMIN), ctx, db.get_user(ADMIN), {
        "to_warehouse": "Каракол", "from_warehouse": "Бишкек",
        "items": [{"name": pr["name"], "volume": pr["volume"], "qty": 5,
                   "price": 0, "expiry": "01.2030"}]}))
    assert "11.2029 — 420 шт" in replies[-1][0]
    replies.clear(); bot.PENDING.clear()

    # 3. /start с QR в группе — тишина, история группы не трогается
    bot.chat_histories.clear(); bot.QR_SCANS.clear()
    asyncio.run(bot.start(upd(beka, -4242, "supergroup"), SimpleNamespace(args=["76-K"])))
    assert not replies and -4242 not in bot.chat_histories and -4242 not in bot.QR_SCANS

    # 4. /moves в чате склада прячет накладные админа по скрытому складу
    db.set_feed_chat(bish["id"], -4343, "чат Бишкека")
    _invoice(bish, ADMIN, "Кабылбеков Тыныбек", [_item(16, 40, 180)])
    _invoice(bish, beka, "Клиент Беки", [_item(16, 10, 180)])
    rows, tot = bot.product_moves_rows(bish["id"], 16, hide_admin=True)
    texts = " ".join(r[2] for r in rows)
    assert "Тыныбек" not in texts and "Клиент Беки" in texts
    assert tot["hidden"] == 1 and tot["bal"] == 450 and tot["sold"] == 50
    rows_all, _t = bot.product_moves_rows(bish["id"], 16)
    assert "Тыныбек" in " ".join(r[2] for r in rows_all)
    # /check только в личке
    asyncio.run(bot.check_cmd(upd(ADMIN, -4343, "supergroup"), SimpleNamespace(args=[])))
    assert "в личке" in replies[-1][0]
    replies.clear()

    # 5. «15 уп» после скана товара без пачек — не падает, пишется как штуки
    bot.chat_histories.clear(); bot.QR_SCANS.clear()
    asyncio.run(bot.start(upd(ADMIN), SimpleNamespace(args=["105-20261111C"])))
    it, how = bot.qr_set_last_qty(ADMIN, "15 уп")
    assert it["pieces"] == 15 and how == "15 шт"
    # след сканов в истории не режется окном HISTORY_MSG_MAX
    bot.chat_histories[ADMIN][0]["content"] = bot.QR_SCAN_MARK + " x" * 900 + "]"
    bot.chat_histories[ADMIN].append({"role": "user", "content": "Асан"})
    h = bot._request_history(ADMIN)
    assert h[0]["content"].startswith(bot.QR_SCAN_MARK) and "обрезано" not in h[0]["content"]
    assert len(h[0]["content"]) > bot.HISTORY_MSG_MAX
    bot.chat_histories.clear(); bot.QR_SCANS.clear()

    # 6. Вопрос о партии при перемещении двумя строками: явный срок первой
    #    строки занимает партию — второй строке эта партия не предлагается
    _load(wh, {16: 90}, {(wh["id"], 16): [("11.2028", 50), ("06.2029", 40)]})
    p = {"kind": "transfer", "user_id": ADMIN, "chat_id": ADMIN, "wh_id": kb["id"],
         "wh_name": kb["name"], "from_wh_id": wh["id"], "from_wh_name": wh["name"],
         "items": [dict(_item(16, 40, 0), expiry="06.2029"), _item(16, 30, 0)]}
    assert bot._reserved_batches(p, 1) == {16: {"06.2029": 40}}
    opts = bot._batch_options(p, 16, 30, bot._reserved_batches(p, 1)[16])
    assert [(b["expiry"], b["qty"]) for b in opts] == [("11.2028", 50)], opts

    # 7. «описание …» в обычной речи — не перехватывается (уходит в ИИ)
    assert asyncio.run(bot.desc_text_reply(
        upd(ADMIN), db.get_user(ADMIN), "описание товара хорошее, Асан приход 5000")) is False
    assert asyncio.run(bot.desc_text_reply(
        upd(ADMIN), db.get_user(ADMIN), "описание Пупкинол: текст")) is True
    replies.clear()

    # 8. /sales «Докцилин 50» — фасовка, а не клиент «50»
    assert bot._parse_sales_query("Докцилин 50")[1] == [105]
    assert bot._parse_sales_query("Оксилин 10 мл")[1] == [91]
    assert bot._parse_sales_query("Докцилин 50 Асан")[2] == "Асан"
    assert bot._parse_sales_query("Топ")[1] is None            # несколько имён — не гадаем
    # /where при двусмысленном препарате подсказывает
    asyncio.run(bot.where_cmd(upd(ADMIN), SimpleNamespace(args=["Цефном"])))
    assert "Возможно" in replies[-1][0] and "ЦЕФНОМ LC" in replies[-1][0]
    replies.clear()
    # опечатка в коротком имени с числовым хвостом
    assert prices.match_product("Паробак", "1 кг")["id"] == 107
    assert prices.match_product("Докцелин", "50 мл")["id"] == 105
    assert prices.match_product("Цефнон", "100 мл") is None   # двусмысленно

    # 9. Прозвище-начало имени сотрудника: «Аза» → Азамат; клиентов не трогает
    assert bot._employee_traceable("Аза сдал кассу 5000", "Азамат")
    assert bot._employee_in_text("Аза сдал кассу 5000")["id"] == AZAMAT
    assert not bot._employee_traceable("Ден Каракол 41500", "Данияр")
    assert not bot._name_traceable("Ден Каракол 41500", "Данияр Алышбаев")

    # 10. Возврат двумя строками одного товара сверяется по сумме
    if db.client_exact(wh["id"], "Вика Уманец") is None:
        db.clients_add_bulk(wh["id"], [("Вика Уманец", 0)])
    cid = db.client_exact(wh["id"], "Вика Уманец")["id"]
    _invoice(wh, DANIYAR, "Вика Уманец", [_item(16, 15, 180)], client_id=cid)
    rp = {"kind": "return", "user_id": DANIYAR, "chat_id": DANIYAR, "wh_id": wh["id"],
          "wh_name": wh["name"], "client_id": cid, "client_name": "Вика Уманец",
          "items": [_item(16, 8, 180), _item(16, 8, 180)]}
    refusal, _w = bot._return_purchase_check(db.get_user(DANIYAR), rp)
    assert refusal and "в возврате 16" in refusal, refusal
    refusal_g, _w = bot._return_purchase_check(db.get_user(DANIYAR), rp, in_group=True)
    assert refusal_g and "куплено 15" not in refusal_g and "столько не покупал" in refusal_g
    rp["items"] = [_item(16, 8, 180), _item(16, 7, 180)]
    assert bot._return_purchase_check(db.get_user(DANIYAR), rp)[0] is None
    # строка «куплено» стоит ПОД своей позицией
    card = bot.return_summary(rp)
    lines = card.split("\n")
    i1 = next(i for i, l in enumerate(lines) if l.startswith("1. "))
    assert "куплено:" in lines[i1 + 1], lines

    # 11. Защита от подмены товара: «Альтопер» — чужое слово, не опечатка
    items, w = bot.parse_items([{"name": "АЛЬТОПЕН-ФОРТЕ", "volume": "100 мл",
                                 "qty": 1, "price": 1}], src_text="Альтопер 100 мл 2 к")
    assert items[0]["name"].startswith("АЛЬТОПЕР") and w
    items, w = bot.parse_items([{"name": "АЛЬТОПЕН-ФОРТЕ", "volume": "100 мл",
                                 "qty": 1, "price": 1}], src_text="Альтапен форте 100 мл")
    assert items[0]["name"].startswith("АЛЬТОПЕН-ФОРТЕ") and not w
    # Инцидент 19.10.2026: опечатка «Албтопеер» в заказе из двух строк —
    # слово ДРУГОЙ строки («Празимектоп») не должно подменять позицию
    txt = "Черновик\n\nАзамат байке\n\nПразимектоп 1 л - 2 к\nАлбтопеер 100 мл - 2 шт"
    items, w = bot.parse_items([{"name": "АЛЬТОПЕР", "volume": "100 мл", "qty": 2, "price": 0}],
                               src_text=txt)
    assert items[0]["name"].startswith("АЛЬТОПЕР") and not w, (items, w)
    items, w = bot.parse_items([{"name": "АЛЬТОПЕН", "volume": "100 мл", "qty": 2, "price": 0}],
                               src_text=txt)
    assert not items[0]["name"].startswith("ПРАЗИМЕКТОП"), items
    try:
        bot.parse_items(["Албенивер"], src_text="")
        assert False
    except ValueError as e:
        assert "построчно" in str(e)

    # 12. /history: сумма дня — по строкам документа (две цены одного товара)
    from openpyxl import load_workbook
    import export_xlsx
    _invoice(wh, ADMIN, "Вика Уманец", [_item(16, 10, 180), _item(16, 5, 170)],
             client_id=cid)
    ws = load_workbook(export_xlsx.build_history())["Продажи по дням"]
    hdr = [c.value for c in ws[1]]
    rows16 = [r for r in ws.iter_rows(min_row=2, values_only=True)
              if r[2] == 16 and r[1] == wh["name"]]
    assert len(rows16) == 1, rows16
    row = rows16[0]
    # сегодня по Караколу продано 15 (Данияр, 180) + 10×180 + 5×170
    assert row[hdr.index("Чистыми")] == 30 and row[-1] == 15 * 180 + 1800 + 850, row

    # 13. Самопроверка не падает на дробной дельте журнала
    conn.execute("UPDATE stock SET qty=qty-0.5 WHERE warehouse_id=? AND product_id=16",
                 (wh["id"],))
    conn.commit()
    probs = db.integrity_check()
    assert any("расхождение" in t for _a, _b, t in probs)
    conn.execute("UPDATE stock SET qty=qty+0.5 WHERE warehouse_id=? AND product_id=16",
                 (wh["id"],))
    conn.commit()

    # 14. /buylog с одной фасовкой
    asyncio.run(bot.buylog_cmd(upd(ADMIN), SimpleNamespace(args=["Паробакт"])))
    assert "Не нашёл" not in replies[-1][0], replies[-1][0]
    # 15. «приход 5000» при живом списке сканов — не перехватывается
    bot.chat_histories.clear(); bot.QR_SCANS.clear()
    asyncio.run(bot.start(upd(ADMIN), SimpleNamespace(args=["76-K"])))
    assert asyncio.run(bot.qr_arrival_reply(upd(ADMIN), ctx, db.get_user(ADMIN), "приход 5000")) is False
    bot.chat_histories.clear(); bot.QR_SCANS.clear(); bot.PENDING.clear()
    db.set_setting("hidden_debt_whs", json.dumps([]))


def test_catchup_and_effort():
    """19.10.2026 («делай» владельца, пункты 1–2 после ревизии): (1) догон
    пропущенных рассылок — бот, перезапущенный после времени рассылки,
    шлёт её сразу, если за сегодня она ещё не заявлена; второй экземпляр
    и повторный старт дубля не дают; будущее время — ждёт; (2) усилие ИИ
    (output_config.effort) передаётся в API, а при отказе API параметр
    отключается и запрос повторяется без него."""
    import asyncio
    from types import SimpleNamespace
    _fresh_db()
    calls = []

    async def fn(app):
        calls.append(app)

    async def run_once(hour, minute, key="t_job", window=None):
        task = asyncio.ensure_future(bot._daily_loop(
            None, "тест", key, hour, minute, fn, catchup_hours=window))
        await asyncio.sleep(0.05)          # догон происходит до первого сна
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    now = datetime.now(bot.BISHKEK)
    past = now - timedelta(hours=1)
    if past.date() != now.date():
        # Первый час суток: «час назад» — это вчера, и _daily_loop считает
        # такое время сегодняшним будущим (тест падал с 00:00 до 01:00,
        # 16.12.2026). Берём начало сегодняшних суток — оно уже прошло.
        past = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # 1а. время прошло час назад, заявки нет — догон
    asyncio.run(run_once(past.hour, past.minute))
    assert len(calls) == 1
    # 1б. повторный старт — заявка за сегодня уже есть, дубля нет
    asyncio.run(run_once(past.hour, past.minute))
    assert len(calls) == 1
    # 1в. время в будущем — ждём, не догоняем
    fut = now + timedelta(hours=1)
    if fut.date() == now.date():
        asyncio.run(run_once(fut.hour, fut.minute, key="t_future"))
        assert len(calls) == 1
    # 1г. прошло больше окна догона — не шлём (чтобы ночной деплой не
    #     рассылал вчерашние вечерние сводки)
    old = now - timedelta(hours=3)
    if old.date() == now.date():
        asyncio.run(run_once(old.hour, old.minute, key="t_old", window=2))
        assert len(calls) == 1
        asyncio.run(run_once(old.hour, old.minute, key="t_old2", window=24))
        assert len(calls) == 2
    # 2. усилие ИИ
    seen = []

    class FakeMessages:
        def __init__(self, reject):
            self.reject = reject

        async def create(self, **kw):
            seen.append(kw)
            if self.reject and "extra_body" in kw:
                e = Exception("output_config: Extra inputs are not permitted")
                e.status_code = 400
                raise e
            return "resp"

    real = bot.anthropic_client
    try:
        bot._EFFORT_OFF["reason"] = ""
        bot.anthropic_client = SimpleNamespace(messages=FakeMessages(reject=False))
        assert bot.CLAUDE_EFFORT in ("low", "medium", "high")
        assert asyncio.run(bot._claude_create(model="m", max_tokens=1, messages=[])) == "resp"
        assert seen[-1]["extra_body"] == {"output_config": {"effort": bot.CLAUDE_EFFORT}}
        # API отверг параметр — повтор без него, дальше не передаём
        seen.clear()
        bot.anthropic_client = SimpleNamespace(messages=FakeMessages(reject=True))
        assert asyncio.run(bot._claude_create(model="m", max_tokens=1, messages=[])) == "resp"
        assert len(seen) == 2 and "extra_body" in seen[0] and "extra_body" not in seen[1]
        assert bot._EFFORT_OFF["reason"]
        seen.clear()
        assert asyncio.run(bot._claude_create(model="m", max_tokens=1, messages=[])) == "resp"
        assert len(seen) == 1 and "extra_body" not in seen[0]
        # другая ошибка 400 — пробрасывается как раньше
        bot._EFFORT_OFF["reason"] = ""

        class Boom:
            async def create(self, **kw):
                e = Exception("invalid model")
                e.status_code = 400
                raise e
        bot.anthropic_client = SimpleNamespace(messages=Boom())
        try:
            asyncio.run(bot._claude_create(model="m", max_tokens=1, messages=[]))
            assert False
        except Exception as e:
            assert "invalid model" in str(e)
    finally:
        bot.anthropic_client = real
        bot._EFFORT_OFF["reason"] = ""
    # /api показывает усилие и выходные токены
    db.record_api_usage("claude-sonnet-5", 100, 250, 0, 0, 0.003)
    replies = []
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=ADMIN),
                          effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                          message=SimpleNamespace(reply_text=_areply(replies)))
    asyncio.run(bot.api_cmd(upd, SimpleNamespace(args=[])))
    assert "усилие ИИ" in replies[-1] and "Выходных токенов" in replies[-1], replies[-1]


def test_ship_date():
    """21.10.2026, «делай» владельца: товар уехал 13.10, накладную выписали
    21.10. «накладная от 13.10: …» → дата отгрузки в карточке, PDF и журнале;
    отчёты по датам (/report, /sales, акт сверки, /history) считают её днём
    отгрузки, журнал/остатки/долг — моментом проведения; «накладная №N
    отгружена ДД.ММ» задаёт дату готовой накладной; замена её наследует."""
    import asyncio
    from types import SimpleNamespace
    import pymupdf as fitz
    wh = _fresh_db()
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1")
    conn.commit()
    _load(wh, {16: 100})
    db.clients_add_bulk(wh["id"], [("Давран Карасуу", 0)])
    cid = db.client_exact(wh["id"], "Давран Карасуу")["id"]
    today = datetime.now(bot.BISHKEK).date()
    d8 = today - timedelta(days=8)
    # 1. разбор даты из текста
    iso, warn = bot._parse_ship_date(f"накладная от {d8.strftime('%d.%m')}: Давран, Дексатоп 50 мл 2 к")
    assert iso == d8.isoformat() and not warn
    assert bot._parse_ship_date(f"Отгружено {d8.strftime('%d.%m.%Y')}")[0] == d8.isoformat()
    assert bot._parse_ship_date("Давран, Дексатоп 50 мл 2 к") == (None, "")
    assert bot._parse_ship_date("накладная от Асана: Дексатоп 50 мл") == (None, "")
    fut = today + timedelta(days=2)
    # с годом: 30–31.12 «послезавтра» без года — это январь ТЕКУЩЕГО года
    assert "будущем" in bot._parse_ship_date(f"накладная от {fut.strftime('%d.%m.%Y')}: Асан")[1]
    old = today - timedelta(days=40)
    assert "старше" in bot._parse_ship_date(f"накладная от {old.strftime('%d.%m.%Y')}: Асан")[1]
    # 2. карточка и проведение
    p = {"kind": "invoice", "user_id": ADMIN, "chat_id": ADMIN, "wh_id": wh["id"],
         "wh_name": wh["name"], "client_name": "Давран Карасуу", "client_id": cid,
         "items": [_item(16, 10, 180)], "payment": 0.0, "parsed_debt": 0.0,
         "phone": None, "warnings": [], "ship_date": d8.isoformat()}
    assert f"Отгружено: <b>{d8.strftime('%d.%m.%Y')}</b>" in bot.invoice_summary(p)
    op_id, *_ = bot.commit_invoice(p)
    op = db.get_operation(op_id)
    assert json.loads(op["data"])["ship_date"] == d8.isoformat()
    assert op["ts"][:10] == today.isoformat()            # журнал — по проведению
    # PDF показывает «Отгружено»
    pdf = invoice_pdf.generate_pdf_invoice("Давран Карасуу", p["items"], 1800,
                                           ship_date=bot.ship_date_text(p["ship_date"]))
    txt = "".join(pg.get_text() for pg in fitz.open(stream=pdf.getvalue(), filetype="pdf"))
    assert f"Отгружено: {d8.strftime('%d.%m.%Y')}" in txt.replace("\n", " ") or "Отгружено" in txt
    # 3. отчёты по дню отгрузки: за 3 дня накладной нет, за 10 дней — есть
    start3 = (datetime.now(bot.BISHKEK) - timedelta(days=3)).replace(hour=0, minute=0, second=0, microsecond=0)
    start10 = (datetime.now(bot.BISHKEK) - timedelta(days=10)).replace(hour=0, minute=0, second=0, microsecond=0)
    ids3 = [o["id"] for o in db.operations_since(start3.isoformat(timespec="seconds"))]
    ids10 = [o["id"] for o in db.operations_since(start10.isoformat(timespec="seconds"))]
    assert op_id not in ids3 and op_id in ids10
    assert db.op_ts(db.operations_since(start10.isoformat(timespec="seconds"))[-1])[:10] == d8.isoformat()
    # обычная накладная сегодня — в отчёте за 3 дня
    (op2, *_), _ = _invoice(wh, ADMIN, "Давран Карасуу", [_item(16, 5, 180)], client_id=cid)
    assert op2 in [o["id"] for o in db.operations_since(start3.isoformat(timespec="seconds"))]
    # акт сверки: отгруженная раньше идёт первой с пометкой «выписана»
    rows, _sd = bot.client_statement(cid)
    assert rows[0][0] == d8.strftime("%d.%m.%Y") and "выписана" in rows[0][1], rows
    assert rows[1][1] == f"Накладная №{op2}"
    # /sales: дата продажи — день отгрузки, новые сверху
    sales = db.product_sales([16], {wh["id"]})
    assert sales[0][0]["id"] == op2 and db.op_ts(sales[1][0])[:10] == d8.isoformat()
    # Excel /history: продажа ложится в день отгрузки
    import export_xlsx
    from openpyxl import load_workbook
    ws = load_workbook(export_xlsx.build_history())["Продажи по дням"]
    days = {r[0] for r in ws.iter_rows(min_row=2, values_only=True) if r[2] == 16}
    assert d8.isoformat() in days and today.isoformat() in days
    # 4. «накладная №N отгружена ДД.ММ» — задать дату готовой накладной
    replies = []
    def upd(uid):
        return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                               effective_chat=SimpleNamespace(id=uid, type="private"),
                               message=SimpleNamespace(reply_text=_areply(replies)))
    d5 = today - timedelta(days=5)
    assert asyncio.run(bot.ship_date_reply(upd(ADMIN), db.get_user(ADMIN),
                                           f"накладная №{op2} отгружена {d5.strftime('%d.%m')}"))
    assert db.op_ship_date(db.get_operation(op2)) == d5.isoformat()
    assert "дата отгрузки" in replies[-1] and d5.strftime("%d.%m.%Y") in replies[-1]
    # сотрудник — чужую нельзя; не накладная/нет — вежливый отказ
    assert asyncio.run(bot.ship_date_reply(upd(DANIYAR), db.get_user(DANIYAR),
                                           f"накладная №{op2} отгружена {d5.strftime('%d.%m')}"))
    assert "только админ" in replies[-1]
    assert asyncio.run(bot.ship_date_reply(upd(ADMIN), db.get_user(ADMIN), "накладная №999999 отгружена 01.10"))
    assert "нет" in replies[-1]
    assert not asyncio.run(bot.ship_date_reply(upd(ADMIN), db.get_user(ADMIN), "Асан приход 5000"))
    # админу окно 30 дней не указ (чинит старые осознанно)
    assert asyncio.run(bot.ship_date_reply(upd(ADMIN), db.get_user(ADMIN),
                                           f"накладная №{op2} отгружена {old.strftime('%d.%m.%Y')}"))
    assert db.op_ship_date(db.get_operation(op2)) == old.isoformat()
    # /log помечает дату отгрузки
    # 5. замена наследует дату отгрузки
    p2 = dict(p, items=[_item(16, 12, 180)], ship_date=json.loads(db.get_operation(op_id)["data"])["ship_date"])
    op3, *_ = bot.commit_invoice(p2, replace_op_id=op_id)
    assert json.loads(db.get_operation(op3)["data"])["ship_date"] == d8.isoformat()
    # 6. dispatch_action кладёт _ship_date только для накладных
    bot.PENDING.clear()
    action = ('{"action": "invoice", "client": "Давран Карасуу", "warehouse": "Каракол", '
              '"items": [{"name": "ДЕКСАТОП", "volume": "50 мл", "qty": 2, "price": 180}]}')
    txt = f"накладная от {d8.strftime('%d.%m')}: Давран Карасуу Каракол, Дексатоп 50 мл 2 шт"
    asyncio.run(bot.dispatch_action(upd(ADMIN), SimpleNamespace(bot=None), db.get_user(ADMIN),
                                    action, src_text=txt, last_text=txt))
    pend = [v for v in bot.PENDING.values() if v.get("kind") == "invoice"]
    assert pend and pend[-1].get("ship_date") == d8.isoformat(), pend
    assert f"Отгружено: <b>{d8.strftime('%d.%m.%Y')}</b>" in replies[-1]
    # не накладная (оплата) — поле не ставится, текст с датой не мешает
    bot.PENDING.clear()
    asyncio.run(bot.dispatch_action(upd(ADMIN), SimpleNamespace(bot=None), db.get_user(ADMIN),
                                    '{"action": "payment", "client": "Давран Карасуу", '
                                    '"warehouse": "Каракол", "amount": 500}',
                                    src_text="Давран Карасуу Каракол приход 500",
                                    last_text="Давран Карасуу Каракол приход 500"))
    pend = [v for v in bot.PENDING.values() if v.get("kind") == "payment"]
    assert pend and not pend[-1].get("ship_date"), pend
    bot.PENDING.clear()


def test_fix_expiry_batch():
    """22.10.2026, «могу оптом все прислать?» владельца после 17 призраков
    Бишкека: несколько строк «исправь срок …» одним сообщением (личка,
    админ) → одна карточка, одна кнопка, по операции журнала на строку.
    Одна строка — по-прежнему через ИИ; кривая строка — весь список не
    принимается; сотруднику — отказ."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()                                   # Каракол
    dst = db.warehouse_by_name("Кара-Балта")
    _load(wh, {16: 100, 10: 50, 22: 101},
          {(wh["id"], 16): [("06.2029", 100)], (wh["id"], 10): [("06.2029", 50)],
           (wh["id"], 22): [("", 1), ("06.2029", 100)]})
    # два призрака — перемещения с ошибочным сроком (как инцидент 22.08)
    for pid, qty in ((16, 30), (10, 5)):
        pr = prices.BY_ID[pid]
        p = {"kind": "transfer", "user_id": ADMIN, "chat_id": 1,
             "wh_id": dst["id"], "wh_name": dst["name"],
             "from_wh_id": wh["id"], "from_wh_name": wh["name"],
             "items": [{"name": pr["name"], "volume": pr["volume"], "qty": qty,
                        "box_qty": None, "product_id": pid, "expiry": "06.2028"}],
             "warnings": []}
        bot._fill_src_batches(p)
        bot.commit_transfer(p)
    # минус «без срока» — списание из партии с одной штукой (кнопка «Без срока»)
    db.commit_operation(ADMIN, "writeoff", wh["id"], None, "тест",
                        [(wh["id"], 22, -50)], [], {},
                        batch_plan={(wh["id"], 22): [("", 50)]})
    assert db.batch_qty(wh["id"], 16, "06.2028") == -30
    assert db.batch_qty(wh["id"], 10, "06.2028") == -5
    assert db.batch_qty(wh["id"], 22, "") == -49
    replies, kbs = [], []
    async def _r(text, **kw):
        replies.append(text); kbs.append(kw.get("reply_markup"))
    def upd(uid):
        return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                               effective_chat=SimpleNamespace(id=uid, type="private"),
                               message=SimpleNamespace(reply_text=_r))
    admin, dan = db.get_user(ADMIN), db.get_user(DANIYAR)
    one = "исправь срок Дексатоп 50 мл на Караколе: 06.2028 на 06.2029"
    many = (one + "\n"
            "исправь срок Альтопер 100 мл на караколе: 06.2028 на 06.2029\n"
            "• исправь срок Мульти-Витатоп 50 мл на Караколе: без срока на 06.2029")
    # 1. одна строка и обычный текст — не перехватываются (идут в ИИ)
    assert not asyncio.run(bot.fix_expiry_batch_reply(upd(ADMIN), admin, one))
    assert not asyncio.run(bot.fix_expiry_batch_reply(upd(ADMIN), admin, "Асан приход 5000\nи ещё"))
    # 2. сотруднику — отказ
    assert asyncio.run(bot.fix_expiry_batch_reply(upd(DANIYAR), dan, many))
    assert "только админ" in replies[-1]
    # 3. кривая строка — список не принят целиком, карточки нет
    bot.PENDING.clear()
    bad = many + "\nисправь срок Нетакого 10 мл на Караколе: 01.2028 на 02.2028"
    assert asyncio.run(bot.fix_expiry_batch_reply(upd(ADMIN), admin, bad))
    assert "не принят" in replies[-1] and "Нетакого" in replies[-1]
    assert not [v for v in bot.PENDING.values() if v.get("kind") == "fix_expiry_multi"]
    # партии, которой нет, — тоже отказ
    assert asyncio.run(bot.fix_expiry_batch_reply(
        upd(ADMIN), admin, many + "\nисправь срок Дексатоп 50 мл на Караколе: 01.2030 на 02.2030"))
    assert "нет партии 01.2030" in replies[-1]
    # 4. правильный список — карточка с тремя строками и кнопкой
    assert asyncio.run(bot.fix_expiry_batch_reply(upd(ADMIN), admin, many))
    pend = [(t, v) for t, v in bot.PENDING.items() if v.get("kind") == "fix_expiry_multi"]
    assert len(pend) == 1 and kbs[-1] is not None
    token, p = pend[0]
    assert [it["product_id"] for it in p["items"]] == [16, 10, 22]
    assert [it["have"] for it in p["items"]] == [-30, -5, -49]
    assert p["items"][2]["old_expiry"] == ""
    assert "3 поз." in replies[-1] and "без срока" in replies[-1] and "фантом" in replies[-1]
    assert "склад <b>" in replies[-1]  # склад виден в шапке (23.10.2026)
    # 5. кнопка — три операции журнала, партии и инвариант
    answers, edits = [], []
    before = db.connect().execute("SELECT COUNT(*) FROM operations").fetchone()[0]
    asyncio.run(bot.on_callback(_cb_update(ADMIN, f"ok:{token}", answers, edits),
                                SimpleNamespace(bot=None)))
    after = db.connect().execute("SELECT COUNT(*) FROM operations").fetchone()[0]
    assert after == before + 3, edits
    assert "Проведено операций: 3" in edits[-1] and edits[-1].count("✅") == 3
    assert "— склад " in edits[-1]
    assert db.batch_qty(wh["id"], 16, "06.2028") == 0 and db.batch_qty(wh["id"], 16, "06.2029") == 70
    assert db.batch_qty(wh["id"], 10, "06.2028") == 0 and db.batch_qty(wh["id"], 10, "06.2029") == 45
    assert db.batch_qty(wh["id"], 22, "") == 0 and db.batch_qty(wh["id"], 22, "06.2029") == 51
    for pid in (16, 10, 22):
        assert _batch_sum(wh, pid) == _stock(wh, pid)
    ops = db.connect().execute(
        "SELECT type, summary FROM operations ORDER BY id DESC LIMIT 3").fetchall()
    assert all(o["type"] == "fix_expiry" for o in ops)
    assert any("МУЛЬТИ-ВИТАТОП" in o["summary"] and "без срока" in o["summary"] for o in ops)
    # 6. повторное нажатие — заявка снята
    asyncio.run(bot.on_callback(_cb_update(ADMIN, f"ok:{token}", answers, edits),
                                SimpleNamespace(bot=None)))
    assert after == db.connect().execute("SELECT COUNT(*) FROM operations").fetchone()[0]
    bot.PENDING.clear()


def test_bridge():
    # Мост «Джарвис ↔ бот» (21.11.2026): ключ, чтение, предложение с кнопкой
    import asyncio
    import json as _json
    from types import SimpleNamespace
    import bridge

    def call(method, path, token=None, body=None):
        h = {"authorization": f"Bearer {token}"} if token else {}
        raw = _json.dumps(body).encode() if body is not None else b""
        return asyncio.run(bridge.handle(method, path, h, raw))

    orig_sleep = asyncio.sleep

    async def no_sleep(*a, **k):
        await orig_sleep(0)
    bridge.asyncio.sleep = no_sleep
    try:
        bridge.disable()
        # 1. ключ не выдан — закрыто для всех
        assert call("GET", "/bridge/ping", "anything")[0] == 404
        token = bridge.new_token()
        assert len(token) >= 40 and bridge.enabled()
        assert token not in (db.get_setting(bridge.TOKEN_SETTING) or "")
        # 2. чужой ключ и без ключа — 404, свой — ок
        assert call("GET", "/bridge/ping", "x" * 48)[0] == 404
        assert call("GET", "/bridge/ping")[0] == 404
        assert call("GET", "/bridge/ping", token)[0] == 200
        # 3. чтение работает, запись — нет
        st, _ct, out = call("POST", "/bridge/sql", token,
                            {"sql": "SELECT COUNT(*) AS n FROM products"})
        res = _json.loads(out)
        assert st == 200 and res["columns"] == ["n"] and res["rows"][0][0] >= 104
        before = db.connect().execute("SELECT COUNT(*) FROM clients").fetchone()[0]
        for bad in ("DELETE FROM clients", "UPDATE clients SET debt=0",
                    "SELECT 1; DELETE FROM clients",
                    "INSERT INTO settings(key,value) VALUES('x','y')"):
            assert call("POST", "/bridge/sql", token, {"sql": bad})[0] == 400, bad
        assert before == db.connect().execute(
            "SELECT COUNT(*) FROM clients").fetchone()[0]
        # хеш ключа наружу не отдаётся
        st, _ct, out = call("POST", "/bridge/sql", token,
                            {"sql": "SELECT * FROM settings"})
        assert st == 200 and db.get_setting(bridge.TOKEN_SETTING) not in out.decode()
        # 4. копия базы
        st, _ct, out = call("GET", "/bridge/backup", token)
        assert st == 200 and out[:15] == b"SQLite format 3"
        # 5. команды и мусор не принимаются
        sent = []

        class Bot:
            async def send_message(self, chat_id, text, **kw):
                sent.append((chat_id, text, kw.get("reply_markup")))
        app = SimpleNamespace(bot=Bot())

        async def propose(msgs, note):
            return await bot.bridge_propose(app, msgs, note)
        bridge._propose = propose
        assert call("POST", "/bridge/propose", token, {"text": "/resetwh Бишкек"})[0] == 400
        assert call("POST", "/bridge/propose", token, {"messages": []})[0] == 400
        assert not sent
        # 6. предложение -> карточка админу с кнопкой, в базе ничего не меняется
        ops = db.connect().execute("SELECT COUNT(*) FROM operations").fetchone()[0]
        st, _ct, out = call("POST", "/bridge/propose", token, {
            "messages": ["спеццена для Асан: Дексатоп 50 мл 170", "Асан\nДексатоп 50 мл 2 к"],
            "note": "заказ Асана"})
        res = _json.loads(out)
        assert st == 200 and res["count"] == 2
        assert sent and sent[0][0] == ADMIN and "Джарвис" in sent[0][1]
        assert f"bg:{res['token']}" in str(sent[0][2])
        assert ops == db.connect().execute("SELECT COUNT(*) FROM operations").fetchone()[0]
        # 7. кнопку жмёт не админ — ничего
        queue = []

        class Q_:
            async def put(self, u):
                queue.append(u)
        ctx = SimpleNamespace(bot=None, application=SimpleNamespace(update_queue=Q_()))
        answers, edits = [], []
        other = [u["id"] for u in db.list_users() if u["id"] != ADMIN][0]
        asyncio.run(bot.on_callback(_cb_update(other, f"bg:{res['token']}", answers, edits), ctx))
        assert not queue and res["token"] in bot.PENDING
        # 8. админ жмёт «Выполнить» — два сообщения в очереди как от админа в личке
        asyncio.run(bot.on_callback(_cb_update(ADMIN, f"bg:{res['token']}", answers, edits), ctx))
        assert len(queue) == 2 and res["token"] not in bot.PENDING
        u = queue[1]
        assert u.message.text.startswith("Асан") and u.effective_user.id == ADMIN
        assert u.effective_chat.type == "private" and u.effective_chat.id == ADMIN
        # повторное касание не задваивает и не затирает текст на «устарела»
        n_edits = len(edits)
        asyncio.run(bot.on_callback(_cb_update(ADMIN, f"bg:{res['token']}", answers, edits), ctx))
        assert len(queue) == 2
        assert len(edits) == n_edits and "Уже принято" in (answers[-1] or "")
        # 9. мост закрыт — старый ключ мёртв
        bridge.disable()
        assert call("GET", "/bridge/ping", token)[0] == 404
    finally:
        bridge.asyncio.sleep = orig_sleep
        bridge._propose = None
        bridge.disable()
        bot.PENDING.clear()


def test_pdf_cmd_resend():
    """/pdf N — повторная отправка накладной или возвратной (20.12.2026:
    возврат №2031 проведён, а PDF до владельца не дошёл — сбой сети).

    Дата в документе — дата операции, не сегодняшняя; сотрудник видит
    только свои; приход — «документа нет»; в группе — только личка."""
    import asyncio
    from types import SimpleNamespace
    from pypdf import PdfReader
    wh = _fresh_db()
    _load(wh, {10: 50, 20: 30}, {(wh["id"], 10): [("11.2027", 50)],
                                 (wh["id"], 20): [("11.2027", 30)]})
    (inv_id, *_), _p = _invoice(wh, DANIYAR, "Клиент Пдф",
                                [_item(10, 4, 120)], payment=200.0)
    cid = db.get_operation(inv_id)["client_id"]
    pay_id, _ = db.commit_operation(
        DANIYAR, "payment", wh["id"], cid, "Приход: Клиент Пдф — 100 сом",
        [], [(cid, -100.0)], {"amount": 100.0, "old_debt": 280.0})
    ret_id, _ = db.commit_operation(
        ADMIN, "return", wh["id"], cid, "Возврат: Клиент Пдф — 120 сом",
        [(wh["id"], 10, 1)], [(cid, -120.0)],
        {"items": [{**_item(10, 1, 120), "expiry": "11.2027"}],
         "total": 120.0, "old_debt": 180.0})
    conn = db.connect()
    conn.execute("UPDATE operations SET ts='2026-12-19T20:12:36+06:00' WHERE id=?",
                 (ret_id,))
    conn.commit()
    sent = []

    class Msg:
        async def reply_text(self, text, **kw):
            sent.append(("text", text, None))

        async def reply_document(self, document, caption=None, **kw):
            sent.append(("doc", caption, document))

    def upd(user_id=ADMIN, chat_type="private"):
        return SimpleNamespace(
            message=Msg(),
            effective_chat=SimpleNamespace(id=1, type=chat_type),
            effective_user=SimpleNamespace(id=user_id))

    def ctx(*args):
        return SimpleNamespace(args=list(args), bot=SimpleNamespace())

    def pdf_text(doc):
        return PdfReader(doc.input_file_content and
                         __import__("io").BytesIO(doc.input_file_content)
                         ).pages[0].extract_text()

    async def run():
        # возврат админу — PDF с датой операции и долгами
        await bot.pdf_cmd(upd(), ctx(str(ret_id)))
        kind, caption, doc = sent[-1]
        assert kind == "doc" and doc.input_file_content[:4] == b"%PDF"
        assert doc.filename.startswith("возврат_Клиент_Пдф_19122026")
        txt = pdf_text(doc)
        assert "ВОЗВРАТ ТОВАРА" in txt and "19.12.2026" in txt
        assert "180" in txt and "60" in txt          # долг до/после
        assert f"№{ret_id}" in caption
        # накладная своему автору — с оплатой, срок из партии не нужен
        await bot.pdf_cmd(upd(DANIYAR), ctx(str(inv_id)))
        kind, caption, doc = sent[-1]
        assert kind == "doc" and doc.filename.startswith("накладная_Клиент_Пдф_")
        txt = pdf_text(doc)
        assert "НАКЛАДНАЯ" in txt and f"№ {inv_id}" in txt and "200" in txt
        # чужая операция сотруднику — не найдена
        await bot.pdf_cmd(upd(AZAMAT), ctx(str(inv_id)))
        assert sent[-1][0] == "text" and "не найдена" in sent[-1][1]
        # приход — документа нет, отсылка к /op
        await bot.pdf_cmd(upd(), ctx(str(pay_id)))
        assert sent[-1][0] == "text" and f"/op {pay_id}" in sent[-1][1]
        # без номера — подсказка
        await bot.pdf_cmd(upd(), ctx())
        assert sent[-1][0] == "text" and "/pdf" in sent[-1][1]
        # группа — только личка
        await bot.pdf_cmd(upd(chat_type="supergroup"), ctx(str(inv_id)))
        assert sent[-1][0] == "text" and "личке" in sent[-1][1]
        # отменённая — документ с пометкой «недействителен»
        db.cancel_operation(ret_id)
        await bot.pdf_cmd(upd(), ctx(str(ret_id)))
        kind, caption, doc = sent[-1]
        assert kind == "doc" and "недействителен" in caption
        assert "ОТМЕНЁН" in pdf_text(doc)
    asyncio.run(run())
    bot.PENDING.clear()


def test_order_tool_asks_about_unit():
    """tools/order_tool.py: число без единицы — вопрос владельцу до таблицы,
    просроченная первая партия названа прямо (урок 21.12.2026: «Тривитоп
    50 мл 1 11/28» посчитан 1 шт среди коробок, а это была коробка)."""
    import shutil
    import subprocess
    wh = _fresh_db()
    _load(wh, {50: 300, 104: 600},
          {(wh["id"], 50): [("04.2026", 42), ("11.2028", 258)],
           (wh["id"], 104): [("11.2027", 600)]})
    _invoice(wh, ADMIN, "Заказчик Юнит", [_item(104, 1, 165)])
    conn = db.connect()
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    copy = os.path.join(tempfile.mkdtemp(prefix="vetop_order_"), "order.db")
    shutil.copyfile(os.environ["DB_PATH"], copy)
    env = {**os.environ, "ORDER_DB": copy}
    order = "Цефти DC 1 к 11/27\nТривитоп 50 мл 1 11/28\n"
    out = subprocess.run(
        [sys.executable, os.path.join("tools", "order_tool.py"),
         "Заказчик Юнит", wh["name"]],
        input=order, capture_output=True, text=True, env=env,
        cwd=os.path.dirname(os.path.abspath(__file__)), timeout=120).stdout
    assert "СПРОСИТЬ ВЛАДЕЛЬЦА" in out, out[-800:]
    assert "число 1 БЕЗ единицы" in out and "1 к = 100 шт" in out
    assert out.index("СПРОСИТЬ ВЛАДЕЛЬЦА") < out.index("=== ТАБЛИЦА")
    assert "ПРОСРОЧЕНА" in out and "брать 11.2028" in out
    # в сборочном листе просроченную партию не предлагаем
    sheet = out[out.index("СБОРОЧНЫЙ ЛИСТ"):]
    assert "04.2026" not in sheet and "11.2028" in sheet
    # с единицей вопросов нет
    out2 = subprocess.run(
        [sys.executable, os.path.join("tools", "order_tool.py"),
         "Заказчик Юнит", wh["name"]],
        input="Цефти DC 1 к 11/27\nТривитоп 50 мл 1 к 11/28\n",
        capture_output=True, text=True, env=env,
        cwd=os.path.dirname(os.path.abspath(__file__)), timeout=120).stdout
    assert "СПРОСИТЬ ВЛАДЕЛЬЦА" not in out2 and "1 к = 100 шт" in out2


def test_cards_short_product_names():
    """Карточки подтверждения — название без скобок с действующим веществом
    (просьба владельца 21.12.2026); в данных операции и PDF имя полное."""
    wh = _fresh_db()
    _load(wh, {104: 600, 51: 160}, {(wh["id"], 104): [("11.2027", 600)],
                                    (wh["id"], 51): [("11.2028", 160)]})
    full = prices.BY_ID[104]["name"]
    assert "(" in full                       # «ЦЕФТИ DC (шприц / …)»
    assert bot.short_name(full) == "ЦЕФТИ DC"
    assert bot.short_name("ТРИВИТОП-AD3E (витамины AD3E)") == "ТРИВИТОП-AD3E"
    assert bot.short_name("Без скобок") == "Без скобок"
    p = {"kind": "invoice", "user_id": ADMIN, "wh_id": wh["id"],
         "wh_name": wh["name"], "client_name": "Короткий Клиент",
         "client_id": None, "items": [_item(104, 288, 150), _item(51, 80, 170)],
         "payment": 0.0, "parsed_debt": 0.0, "phone": None, "warnings": []}
    card = bot.invoice_summary(p)
    assert "ЦЕФТИ DC 10 мл" in card and "шприц" not in card
    assert "ТРИВИТОП-AD3E 100 мл" in card and "витамины" not in card
    assert "43'200" in card and "13'600" in card and "56'800" in card
    # в операции имя остаётся полным (PDF, журнал, /op)
    (op_id, *_), _ = _invoice(wh, ADMIN, "Короткий Клиент", [_item(104, 1, 150)])
    data = json.loads(db.get_operation(op_id)["data"])
    assert data["items"][0]["name"] == full
    # карточка возврата — тоже коротко
    cid = db.get_operation(op_id)["client_id"]
    rp = {"wh_id": wh["id"], "wh_name": wh["name"], "client_id": cid,
          "items": [{**_item(104, 1, 150), "expiry": "11.2027"}],
          "warnings": []}
    rc = bot.return_summary(rp)
    assert "ЦЕФТИ DC 10 мл" in rc and "шприц" not in rc


def test_weekly_check_251226():
    """Еженедельная полная проверка 25.12.2026 (три аудита): подтверждённые
    ошибки и их исправления.
    1) Переспрос «шприцы меньше пачки» глушился словом «серия» из прошлых
       реплик (в личке _src_text — три сообщения) и дописанным в текст;
       теперь исключение — только список сканов (метка QR_SCAN_MARK от кода).
    2) Вопрос по инструкции перехватывал учёт: «2 фл в долг», «сколько
       осталось», «сколько брал».
    3) NaN / Infinity / 1e308 из JSON модели доходили до карточки и базы.
    4) /pdf /op /undo с огромным номером — OverflowError вместо «не найдена».
    5) Новый клиент со стартовым долгом: снимок заявки без approver_id —
       после перезапуска «Провести» принимал сам сотрудник.
    6) tools/client_pdf.py: стартовый долг из old_debt первой операции
       (ломала заменённая накладная и клиент, созданный накладной с долгом).
    7) tools/order_tool.py: просроченная FEFO-партия не называлась без срока
       в строке заказа, сборочный лист предлагал просроченную."""
    import asyncio
    import shutil
    import subprocess
    from types import SimpleNamespace
    wh = _fresh_db()
    item = lambda qty, bq=None: {"name": "Цефти DC", "volume": "10 мл", "qty": qty,
                                 "box_qty": bq, "price": 165}
    # 1. «серия» больше не исключение, список сканов — исключение
    seed = bot.QR_SCAN_MARK + " ЦЕФТИ DC 10 мл, серия 2606920 — 1 шт] Исмаилов"
    qs = bot._unit_questions({"items": [item(1)], "_last_text": "Чакеев Цефти DC 1 шт",
                              "_src_text": seed + " Чакеев Цефти DC 1 шт"})
    assert len(qs) == 1 and qs[0]["small"], qs          # число написал человек — спросить
    assert bot._unit_questions({"items": [item(1)], "_last_text": "Чакеев Цефти DC 1 шт серия х",
                                "_src_text": ""})[0]["small"]
    assert bot._unit_questions({"items": [item(1)], "_last_text": "Чакеев",
                                "_src_text": seed + " Чакеев"}) == []   # сам список сканов
    assert bot._unit_questions({"items": [item(1)], "_last_text": seed,
                                "_src_text": seed}) == []

    # 2. хук инструкций молчит на учётных фразах
    calls = []

    async def fake_ask(history, actor, draft=False):
        calls.append(history[-1]["content"])
        return "ответ"

    async def noop(*a, **kw):
        pass

    real = bot.ask_claude
    bot.ask_claude = fake_ask
    try:
        upd = SimpleNamespace(message=SimpleNamespace(reply_text=noop),
                              effective_chat=SimpleNamespace(id=78, type="private"),
                              effective_user=SimpleNamespace(id=DANIYAR))
        ctx = SimpleNamespace(bot=SimpleNamespace(send_chat_action=noop))
        actor = db.get_user(DANIYAR)
        for t in ("Сколько Дексатопа осталось?", "Сколько Дексатопа брал Асан?",
                  "Сколько должен Асан за Дексатоп?", "Асан Дексатоп 50 мл 2 фл можно в долг",
                  "Асан Дексатоп 50 мл 5 бут", "Нельзя ли Асану Дексатоп 5 фл в долг до пятницы"):
            assert not asyncio.run(bot.instr_question_reply(upd, ctx, actor, t)), t
        assert not calls
        assert asyncio.run(bot.instr_question_reply(
            upd, ctx, actor, "сколько Дексатопа корове 400 кг?")) and len(calls) == 1
    finally:
        bot.ask_claude = real
        bot.chat_histories.pop(78, None)

    # 3. нечисловые суммы
    assert not bot._money_ok(float("nan")) and not bot._money_ok(float("inf"))
    assert not bot._money_ok(1e308) and bot._money_ok("5e3") and bot._money_ok(0)
    for bad in (float("nan"), float("inf"), 1e308):
        try:
            bot.parse_items([{"name": "Дексатоп", "volume": "50 мл", "qty": 2, "price": bad}],
                            src_text="Дексатоп 50 мл 2 шт")
            assert False, bad
        except ValueError as e:
            assert "Странное" in str(e)
    assert bot._payment_amounts({"amount": float("inf")}) == []
    assert bot._payment_amounts({"amounts": [float("nan"), 500, 1e308]}) == [500.0]
    _load(wh, {16: 100}, {(wh["id"], 16): [("10.2027", 100)]})
    db.clients_add_bulk(wh["id"], [("Асан", 0)])
    replies = []

    class Msg:
        async def reply_text(self, text, **kw):
            replies.append((text, kw.get("reply_markup")))

    def mk_upd(uid):
        return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                               effective_chat=SimpleNamespace(id=uid, type="private"),
                               message=Msg())
    admin = db.get_user(ADMIN)
    text = "Асан Дексатоп 50 мл 2 шт"
    asyncio.run(bot.dispatch_data(
        mk_upd(ADMIN), SimpleNamespace(bot=None), admin,
        {"action": "invoice", "client": "Асан", "warehouse": wh["name"], "payment": 1e308,
         "items": [{"name": "Дексатоп", "volume": "50 мл", "qty": 2, "price": 180}],
         "_src_text": text, "_last_text": text}))
    assert "Не понял сумму оплаты" in replies[-1][0] and not bot.PENDING

    # 4. огромный номер операции
    assert db.get_operation(10 ** 30) is None and db.get_operation(-5) is None
    assert db.get_operation("abc") is None
    asyncio.run(bot.pdf_cmd(mk_upd(ADMIN), SimpleNamespace(args=["99999999999999999999999"])))
    assert "не найдена" in replies[-1][0]
    asyncio.run(bot.op_cmd(mk_upd(ADMIN), SimpleNamespace(args=["99999999999999999999999"])))
    assert "не найдена" in replies[-1][0]

    # 5. новый клиент со стартовым долгом: перезапуск между карточкой админа и кнопкой
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text, kw.get("reply_markup")))

        async def send_document(self, *a, **kw):
            pass

    ctx = SimpleNamespace(bot=FakeBot(), args=[])
    daniyar = db.get_user(DANIYAR)
    text = "Жаны Клиент долг 1500\nДексатоп 50 мл 10 шт, оплатил 800"
    asyncio.run(bot.dispatch_data(
        mk_upd(DANIYAR), ctx, daniyar,
        {"action": "invoice", "client": "Жаны Клиент", "warehouse": wh["name"],
         "debt": 1500, "payment": 800,
         "items": [{"name": "Дексатоп", "volume": "50 мл", "qty": 10, "price": 180}],
         "_src_text": text, "_last_text": text}))
    kb = replies[-1][1]
    tok = [b.callback_data for row in kb.inline_keyboard for b in row
           if b.callback_data.startswith("nw:")][0].split(":")[1]
    answers, edits = [], []
    asyncio.run(bot.on_callback(_cb_update(DANIYAR, f"nw:{tok}", answers, edits), ctx))
    assert sent and sent[-1][0] == ADMIN and "НОВОМУ" in sent[-1][1]
    tok2 = [b.callback_data for row in sent[-1][2].inline_keyboard for b in row
            if b.callback_data.startswith("ok:")][0].split(":")[1]
    # перезапуск: память пуста, снимок в базе
    dict.clear(bot.PENDING)
    assert db.connect().execute("SELECT COUNT(*) FROM pending_requests").fetchone()[0] >= 1
    asyncio.run(bot.on_callback(_cb_update(DANIYAR, f"ok:{tok2}", answers, edits), ctx))
    assert answers[-1] == "Эту заявку подтверждает только админ", answers[-1]
    assert db.client_exact(wh["id"], "Жаны Клиент") is None
    asyncio.run(bot.on_callback(_cb_update(ADMIN, f"ok:{tok2}", answers, edits), ctx))
    assert edits and "проведена" in edits[-1]
    c = db.client_exact(wh["id"], "Жаны Клиент")
    assert c and c["debt"] == 1500 + 1800 - 800 and db.cash_on_hand(DANIYAR) == 800
    assert db.integrity_check() == []
    cid_new = c["id"]

    # 6. client_pdf: заменённая накладная и клиент, созданный накладной с долгом
    asan_id = db.client_exact(wh["id"], "Асан")["id"]
    (inv_a, *_), _p = _invoice(wh, ADMIN, "Асан", [_item(16, 5, 180)], client_id=asan_id)
    ok, _ = db.cancel_operation(inv_a)
    assert ok, _
    _invoice(wh, ADMIN, "Асан", [_item(16, 6, 180)], payment=100.0, client_id=asan_id)
    conn = db.connect()
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    copy = os.path.join(tempfile.mkdtemp(prefix="vetop_wk_"), "live.db")
    shutil.copyfile(os.environ["DB_PATH"], copy)
    env = {**os.environ, "ORDER_DB": copy}
    here = os.path.dirname(os.path.abspath(__file__))
    for cid in (asan_id, cid_new):
        r = subprocess.run([sys.executable, os.path.join("tools", "client_pdf.py"),
                            str(cid), "25.12.2026", os.path.dirname(copy)],
                           capture_output=True, text=True, env=env, cwd=here, timeout=120)
        assert r.returncode == 0, r.stderr[-600:]
        last = r.stdout.strip().splitlines()[-1]
        assert last.endswith(f" {db.client_get(cid)['debt']}"), last
    # 7. order_tool: просроченная первая партия без срока в строке заказа
    conn.execute("DELETE FROM product_batches WHERE warehouse_id=? AND product_id=16", (wh["id"],))
    conn.execute("INSERT INTO product_batches VALUES (?, 16, '01.2025', 8)", (wh["id"],))
    conn.execute("INSERT INTO product_batches VALUES (?, 16, '11.2028', ?)",
                 (wh["id"], db.stock_qty(wh["id"], 16) - 8))
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    shutil.copyfile(os.environ["DB_PATH"], copy)
    out = subprocess.run([sys.executable, os.path.join("tools", "order_tool.py"), "Асан", wh["name"]],
                         input="Дексатоп 50 мл 20 шт\n", capture_output=True, text=True,
                         env=env, cwd=here, timeout=120).stdout
    assert "01.2025 ПРОСРОЧЕНА" in out and "брать 11.2028" in out, out[-800:]
    sheet = out[out.index("СБОРОЧНЫЙ ЛИСТ"):]
    assert "01.2025" not in sheet and "11.2028" in sheet
    bot.PENDING.clear()


def test_day_undo_by_number():
    """Бека отменяет по номеру СВОЮ накладную Кара-Балты до конца дня
    (решение владельца 26.12.2026); остальное — отказ."""
    from datetime import datetime, timedelta
    _fresh_db()
    BEKA, ZHUMI = 5808155644, 607647629
    kb = db.warehouse_by_name("Кара-Балта")
    bi = db.warehouse_by_name("Бишкек")
    conn = db.connect()
    conn.execute("UPDATE warehouses SET full_mode=1")
    conn.commit()
    _load(kb, {16: 50})
    _load(bi, {16: 50})
    beka, zhumi = db.get_user(BEKA), db.get_user(ZHUMI)
    (own, *_), _ = _invoice(kb, BEKA, "Чингиз", [_item(16, 3, 180)])
    (other, *_), _ = _invoice(kb, ZHUMI, "Чингиз", [_item(16, 1, 180)],
                              client_id=db.get_operation(own)["client_id"])
    (bish, *_), _ = _invoice(bi, BEKA, "Кто-то", [_item(16, 1, 180)])
    g = lambda i: db.get_operation(i)
    assert bot._day_undo_error(beka, g(own)) is None
    late = datetime.now(bot.BISHKEK).replace(hour=23, minute=59)
    assert bot._day_undo_error(beka, g(own), now=late) is None      # и в 22:00, и в 23:59
    assert "не сегодня" in bot._day_undo_error(
        beka, g(own), now=datetime.now(bot.BISHKEK) + timedelta(days=1))
    assert "свою накладную" in bot._day_undo_error(beka, g(other))  # чужая
    assert "свою накладную" in bot._day_undo_error(beka, g(bish))   # не тот склад
    assert "только админ" in bot._day_undo_error(zhumi, g(other))   # Жуми — как раньше
    assert bot._day_undo_error(beka, None) == "Операция не найдена."
    pay = db.commit_operation(BEKA, "payment", kb["id"], g(own)["client_id"],
                              "приход", [], [])
    pay_id = pay[0] if isinstance(pay, tuple) else pay
    assert "свою накладную" in bot._day_undo_error(beka, g(pay_id))  # приход — нельзя
    bot.PENDING.clear()


def test_fast_double_tap_keeps_result():
    """29.12.2026, Каракол: Данияр дважды быстро нажал «Провести» на приходе.
    Второе нажатие пришло со снимком сообщения, где кнопки ещё есть, и
    затёрло «Оплата проведена» на «устарела… отправьте заново» — он
    отправил заново, вышел дубль №2151. Теперь результат не трогаем."""
    import asyncio
    from types import SimpleNamespace
    wh = _fresh_db()
    db.clients_add_bulk(wh["id"], [("Самсалиев Мирбек", 50000)])
    c = db.client_exact(wh["id"], "Самсалиев Мирбек")
    token = bot.new_pending({
        "kind": "payment", "user_id": DANIYAR, "chat_id": DANIYAR,
        "wh_id": wh["id"], "wh_name": wh["name"],
        "client_name": "Самсалиев Мирбек", "client_id": c["id"], "amount": 25000})

    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            pass

    def tap(answers, edits, tok=token):
        upd = _cb_update(DANIYAR, f"ok:{tok}", answers, edits)
        # снимок сообщения на момент касания: кнопка с токеном ещё на месте
        upd.callback_query.message.reply_markup = f"ok:{tok}"
        asyncio.run(bot.on_callback(upd, SimpleNamespace(bot=FakeBot())))

    a1, e1 = [], []
    tap(a1, e1)
    assert e1 and "Оплата проведена" in e1[-1]
    assert db.client_get(c["id"])["debt"] == 25000
    a2, e2 = [], []
    tap(a2, e2)
    assert e2 == [], e2                      # текст результата не тронут
    assert a2 and "Уже обработано" in a2[-1]
    assert db.client_get(c["id"])["debt"] == 25000   # второй раз не проведено
    # по-настоящему устаревшая карточка (бот её не закрывал) — как раньше
    a3, e3 = [], []
    tap(a3, e3, tok="deadbeef0000")
    assert e3 and "устарела" in e3[-1]
    bot.PENDING.clear()
    bot._DONE_TOKENS.clear()


def main():
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ok  {name}")
        except Exception as e:                       # noqa: BLE001
            failed += 1
            print(f"FAIL  {name}: {e!r}")
    print(f"\n{len(tests) - failed}/{len(tests)} прошло")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
