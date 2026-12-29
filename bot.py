# Телеграм-бот ВЕТОП: накладные, склады по регионам, долги клиентов.
import asyncio
import difflib
import html
import json
import math
import logging
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from anthropic import AsyncAnthropic
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.ext import (ApplicationBuilder, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import bridge
import db
import prices
from db import BISHKEK
from invoice_pdf import (fmt_num, generate_act_pdf, generate_pdf_invoice,
                         generate_price_pdf, generate_report_pdf, safe_filename)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("vetop")
# httpx на уровне INFO пишет в лог КАЖДЫЙ запрос к Telegram с полным URL,
# а в URL — токен бота (замечено на скриншоте логов Railway 22.10.2026).
# Логи Railway видит только владелец, но токен в логах — лишний риск.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
# Sonnet 5: сильная модель по цене $2/$10 за млн токенов (акция до 31.08.2026,
# потом $3/$15) — в 2.5 раза дешевле Opus. Переопределяется переменной
# окружения CLAUDE_MODEL (например, claude-haiku-4-5 — ещё дешевле).
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5")

# Водяной знак «ЧЕРНОВИК» на черновиках. С 13.08.2026 включён по умолчанию:
# все склады в полном учёте, настоящие накладные проводятся через бота, и
# черновик не должен выглядеть как накладная. Вернуть старое поведение
# (черновики без знака) — переменная DRAFT_WATERMARK=0 на Railway.
DRAFT_WATERMARK = os.environ.get("DRAFT_WATERMARK", "1") == "1"

# Переходный период ЗАВЕРШЁН 13.08.2026: все склады в полном учёте.
# Режим черновиков теперь определяется ТОЛЬКО самим складом (/fullmode выкл
# Склад — накладные снова черновики, операции сотрудников там закрыты).
# Глобальная переменная TRANSITION_MODE больше не используется (ревизия
# 14.08.2026: она делала «/fullmode выкл» пустышкой).

TRANSITION_HINT = (
    "⏳ Ваш склад пока работает в режиме черновиков — эта операция для него "
    "недоступна.\n\n"
    "Накладные выписывать можно — просто напишите как обычно:\n"
    "Асан, Албенивер 200мл 1к, долг 31470, приход 5000\n\n"
    "Придёт готовая PDF-накладная, остатки и долги не изменятся."
)


# Час вечерней сводки по времени Бишкека (0-23)
SUMMARY_HOUR = int(os.environ.get("SUMMARY_HOUR", "20"))

# Час вечерней сводки по черновикам админу в личку (переходный период)
DRAFT_SUMMARY_HOUR = int(os.environ.get("DRAFT_SUMMARY_HOUR", "19"))

# Долг считается «старым», если клиент не платил столько дней
DEBT_ALERT_DAYS = int(os.environ.get("DEBT_ALERT_DAYS", "30"))

# Окно раздела «Растущие долги» в отчёте о должниках, дней
DEBT_GROWTH_DAYS = int(os.environ.get("DEBT_GROWTH_DAYS", "30"))

# Час ежедневного бэкапа базы админу в личку (по Бишкеку)
BACKUP_HOUR = int(os.environ.get("BACKUP_HOUR", "3"))

# Товар считается «мёртвым», если не продавался столько дней
DEADSTOCK_DAYS = int(os.environ.get("DEADSTOCK_DAYS", "60"))

# --- Распознавание голосовых сообщений (речь -> текст, Whisper) ---
# Claude аудио не принимает, поэтому используется отдельный сервис.
# Рекомендуется Groq (бесплатно): зарегистрироваться на console.groq.com,
# создать ключ и добавить на Railway переменную GROQ_API_KEY.
# Альтернатива — OpenAI (платно): переменная OPENAI_API_KEY.
STT_API_KEY = (os.environ.get("STT_API_KEY") or os.environ.get("GROQ_API_KEY")
               or os.environ.get("OPENAI_API_KEY"))
_STT_VIA_OPENAI = (not os.environ.get("STT_API_KEY")
                   and not os.environ.get("GROQ_API_KEY")
                   and bool(os.environ.get("OPENAI_API_KEY")))
STT_BASE_URL = os.environ.get("STT_BASE_URL") or (
    "https://api.openai.com/v1" if _STT_VIA_OPENAI
    else "https://api.groq.com/openai/v1")
STT_MODEL = os.environ.get("STT_MODEL") or (
    "whisper-1" if _STT_VIA_OPENAI else "whisper-large-v3")
STT_LANGUAGE = os.environ.get("STT_LANGUAGE", "ru")  # "auto" = определять язык самому
MAX_VOICE_SECONDS = int(os.environ.get("MAX_VOICE_SECONDS", "300"))

# ElevenLabs Scribe — распознавание с поддержкой кыргызского (Whisper его не
# знает). Если задан ELEVENLABS_API_KEY, голосовые идут через ElevenLabs
# с автоопределением языка (русский/кыргызский вперемешку — ок).
ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY")
ELEVENLABS_STT_MODEL = os.environ.get("ELEVENLABS_STT_MODEL", "scribe_v1")

ADMIN_ID = 632294583  # Абдурроууф

# Рабочие склады компании
WAREHOUSE_NAMES = ["Бишкек", "Кара-Балта", "Каракол", "Манас"]

# Постоянные сотрудники: склад по умолчанию + доступ к другим складам.
# Применяется только при первом создании записи — дальше рулят команды админа.
STAFF = {
    632294583:  {"name": "Абдурроууф", "warehouse": "Бишкек",  "access": []},
    607647629:  {"name": "Жуми",       "warehouse": "Бишкек",  "access": ["Кара-Балта"]},
    5808155644: {"name": "Бека",       "warehouse": "Бишкек",  "access": ["Кара-Балта"]},
    1616348285: {"name": "Данияр",     "warehouse": "Каракол", "access": []},
    6525019701: {"name": "Азамат",     "warehouse": "Манас",   "access": []},
}

# Кому можно отменять СВОИ накладные по номеру до конца дня (до полуночи по
# Бишкеку) и с какого склада — решение владельца 26.12.2026: Бека, Кара-Балта.
DAY_UNDO = {5808155644: "Кара-Балта"}

# Таймаут явный (ревизия 06.09.2026): по умолчанию у клиента 600 с и два
# повтора — зависший запрос держал бы ВСЕХ (обновления обрабатываются
# последовательно). Фото/длинные списки укладываются в 120 с.
anthropic_client = AsyncAnthropic(api_key=ANTHROPIC_API_KEY,
                                  timeout=120.0, max_retries=1)

chat_histories = {}
HISTORY_LIMIT = 10  # история пересылается с каждым запросом — короче = дешевле
# Старые сообщения истории режутся до этого размера: полный JSON накладной
# на 20 позиций весит ~1000 токенов и был главным пожирателем баланса
# (~46% стоимости запроса по аудиту 27.07.2026). Текущее сообщение
# пользователя уходит целиком — режется только прошлое.
HISTORY_MSG_MAX = 700


def _request_history(chat_id) -> list:
    """Окно истории для запроса к ИИ.

    - Начинается с user-сообщения: срез [-10:] мог начинаться с ответа
      ассистента, а Messages API требует первым user — каждый второй запрос
      в длинном диалоге падал с 400 (баг найден аудитом 27.07.2026).
    - Все сообщения, кроме последнего (текущего), обрезаются до
      HISTORY_MSG_MAX символов — для контекста хватает начала."""
    h = chat_histories.get(chat_id, [])[-HISTORY_LIMIT:]
    while h and h[0]["role"] != "user":
        h = h[1:]
    out = []
    for i, m in enumerate(h):
        c = m["content"]
        if i < len(h) - 1 and isinstance(c, str) and len(c) > HISTORY_MSG_MAX \
                and not c.startswith(QR_SCAN_MARK):
            # След сканов QR не режем (ревизия 18.10.2026): 22 коробки
            # контейнера ≈ 1200 символов, в 700 влезало 14 позиций —
            # накладная «Асан» после сканов молча теряла строки.
            c = c[:HISTORY_MSG_MAX] + " …[обрезано]"
        out.append({"role": m["role"], "content": c})
    return out

# Неподтверждённые заявки (накладные/приходы/перемещения) до нажатия кнопки.
class _PendingStore(dict):
    """Заявки-карточки: память + зеркало в базе, чтобы кнопки переживали
    перезапуск бота при деплое (просьба владельца 08.08.2026 — «Заявка
    устарела» после наших обновлений). pop чистит и снимок в базе."""

    def pop(self, token, *default):
        try:
            db.pending_delete(token)
        except Exception:
            pass
        return super().pop(token, *default)


PENDING = _PendingStore()
# Обычная заявка живёт СУТКИ (было 15 минут — владелец 14.08.2026 попросил
# «чтобы в любой момент можно было провести или отмену нажать»: «Заявка
# устарела» на живой карточке раздражала). Проверки на кнопке никуда не
# делись: остатки перепроверяются, права перепроверяются, цены заявки
# зафиксированы в момент карточки.
PENDING_TTL = 24 * 60 * 60
APPROVAL_TTL = 24 * 60 * 60  # заявка на перемещение ждёт админа сутки
# Сотрудник может отменить/заменить свою операцию в течение часа (просьба
# владельца 20.07.2026; настраивается: UNDO_MINUTES)
UNDO_WINDOW = int(os.environ.get("UNDO_MINUTES", "60")) * 60


def short_name(name) -> str:
    """Название без скобок с действующим веществом: «ЦЕФТИ DC (шприц / 500 мг
    …)» → «ЦЕФТИ DC». Для карточек подтверждения (просьба владельца
    21.12.2026: длинные названия трудно проверять с телефона). В PDF и
    журнале — полное имя, как раньше."""
    return re.sub(r"\s*\([^)]*\)", "", str(name or "")).strip()


def esc(s) -> str:
    return html.escape(str(s))


MONEY_MAX = 1e10


def _money_ok(x) -> bool:
    """Число из ответа модели годится как сумма/цена: конечное и в разумных
    пределах. json.loads принимает NaN/Infinity, а float("1e308") — честное
    число: карточка с «× nan» или долг −1e+308 доходили до базы (проверка
    25.12.2026), спасало только ограничение NOT NULL."""
    try:
        x = float(x)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(x) and abs(x) < MONEY_MAX


def money(n) -> str:
    return f"{fmt_num(n)} сом"


def fmt_usd(x) -> str:
    """$0.47, $1.7, $87.5 — без хвостовых нулей (fmt_num округляет до целых)."""
    return f"{float(x):.2f}".rstrip("0").rstrip(".")


def usd_rate() -> float:
    """Курс сом/$ для закупочных цен (settings usd_rate, задаёт админ)."""
    try:
        return float(db.get_setting("usd_rate") or 0)
    except ValueError:
        return 0.0


def buy_markup_pct() -> float:
    """Накладные расходы на закуп в % (таможня, доставка) — settings."""
    try:
        return float(db.get_setting("buy_markup_pct") or 0)
    except ValueError:
        return 0.0


def buy_som_map() -> dict:
    """{product_id: закупочная цена в СОМАХ}. Только для отчётов админа —
    в промпт ИИ закупочные цены не попадают (секрет + лишние токены).

    Сомовая цена (из реестра закупок 1С или заданная владельцем) —
    ГЛАВНАЯ: она зафиксирована приходной накладной, курс её не меняет
    (решение владельца 30.08.2026). Долларовая — запасной путь для
    товаров без сомовой цены: пересчитывается по текущему курсу и
    накладным расходам; без курса такие товары просто без закупа."""
    out = dict(db.products_buy_som_map())
    rate = usd_rate()
    if rate > 0:
        k = rate * (1 + buy_markup_pct() / 100)
        for pid, usd in db.products_buy_map().items():
            out.setdefault(pid, usd * k)
    return out


def is_admin(user_row) -> bool:
    return user_row["role"] == "admin"


def is_training_wh(wh) -> bool:
    """Учебный склад-полигон (имя начинается с «Учеб», договорённость
    03.08.2026): секции в отчётах показываются, но в общие итоги /report,
    /margin и /stockcost учебные цифры не входят — полигон можно держать
    постоянно, не пачкая настоящие деньги."""
    return str(wh["name"]).strip().lower().startswith("учеб")


def training_wh_ids() -> set:
    return {w["id"] for w in db.all_warehouses() if is_training_wh(w)}


def can_transfer(user_row) -> bool:
    return user_row["role"] in ("admin", "senior")


async def get_actor(update: Update):
    """Активный пользователь из базы; иначе отказ."""
    tg_user = update.effective_user
    if tg_user is None:
        return None
    row = db.get_user(tg_user.id)
    if row is None or not row["active"]:
        # Посторонним — ПОЛНАЯ тишина, и в группах, и в личке (решение
        # владельца 07.08.2026): молчащий бот не интересен любопытным.
        # Раньше в личке отвечали «⛔ нет доступа».
        return None
    return row


async def send_long(message, text: str):
    """Отправляет длинный текст кусками до 4000 символов (по строкам)."""
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 4000:
            await message.reply_text(chunk, parse_mode="HTML")
            chunk = line
        else:
            chunk = f"{chunk}\n{line}" if chunk else line
    if chunk:
        await message.reply_text(chunk, parse_mode="HTML")


async def send_long_bot(bot, chat_id, text: str):
    """То же, что send_long, но для фоновых рассылок (bot.send_message).

    Лимит Telegram — 4096 символов: длинное напоминание о должниках раньше
    просто не доходило (BadRequest глотался логом)."""
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 4000:
            await bot.send_message(chat_id, chunk, parse_mode="HTML")
            chunk = line
        else:
            chunk = f"{chunk}\n{line}" if chunk else line
    if chunk:
        await bot.send_message(chat_id, chunk, parse_mode="HTML")


def _pending_key(payload: dict):
    """Смысловой отпечаток заявки (без служебных полей) для дедупликации."""
    try:
        return json.dumps({k: v for k, v in payload.items()
                           if k not in ("created", "ttl", "_token")},
                          sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return None


def new_pending(payload: dict, ttl: int = PENDING_TTL) -> str:
    now = time.monotonic()
    for k in [k for k, v in PENDING.items() if now - v["created"] > v.get("ttl", PENDING_TTL)]:
        PENDING.pop(k, None)
    # Одинаковое сообщение, отправленное дважды (двойное касание, повтор
    # голосового), создавало ДВЕ живые карточки — нажатие обеих задваивало
    # операцию. Новая идентичная заявка гасит старую, но только СВЕЖУЮ
    # (окно 2 минуты): «сдал 5000» утром и «сдал 5000» вечером — это две
    # настоящие операции, старая заявка должна жить.
    key = _pending_key(payload)
    if key is not None:
        for k in [k for k, v in PENDING.items()
                  if now - v["created"] < 120 and _pending_key(v) == key]:
            PENDING.pop(k, None)
    token = secrets.token_hex(6)
    payload["created"] = now
    payload["ttl"] = ttl
    PENDING[token] = payload
    _persist_pending(token)
    return token


def _persist_pending(token: str):
    """Снимок заявки в базу — кнопка сработает и после перезапуска бота.
    Несериализуемая заявка (не должно случаться) живёт только в памяти."""
    p = PENDING.get(token)
    if p is None:
        return
    try:
        blob = json.dumps(p, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return
    left = p.get("ttl", PENDING_TTL) - (time.monotonic() - p["created"])
    if left <= 0:
        return
    try:
        db.pending_save(token, blob, time.time() + left)
    except Exception as e:
        log.warning("Не удалось сохранить заявку (kind=%s): %s", p.get("kind"), e)


def _restore_pending(token: str):
    """Заявка не в памяти (бот перезапускался) — поднимаем снимок из базы."""
    try:
        row = db.pending_load(token)
    except Exception:
        return None
    if row is None:
        return None
    blob, expires = row
    left = expires - time.time()
    if left <= 0:
        try:
            db.pending_delete(token)
        except Exception:
            pass
        return None
    try:
        p = json.loads(blob)
    except (ValueError, TypeError):
        return None
    p["created"] = time.monotonic()
    p["ttl"] = left
    dict.__setitem__(PENDING, token, p)
    return p


def get_pending(token: str):
    p = PENDING.get(token)
    if p is None:
        p = _restore_pending(token)
    if p is None:
        return None
    if time.monotonic() - p["created"] > p.get("ttl", PENDING_TTL):
        PENDING.pop(token, None)
        return None
    # Обновляем снимок: правки заявки прошлых шагов (выбор клиента, партии)
    # не потеряются при перезапуске между нажатиями кнопок
    _persist_pending(token)
    return p


def confirm_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Провести", callback_data=f"ok:{token}"),
        InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}"),
    ]])


async def _group_only_feed_whs(update, actor):
    """Область отчётной команды в ГРУППЕ: только склад(ы) этого чата-ленты,
    и только доступные автору (просьба владельца 03.08.2026 — «в общем чате
    показывать только этот склад, а не все»). Аргумент-склад в группе
    игнорируется. Возвращает (склады, in_group): в личке — (None, False);
    в группе без привязки/доступа отказ уже отправлен — ([], True)."""
    chat = update.effective_chat
    if chat is None or chat.type == "private":
        return None, False
    whs = [w for w in db.warehouses_of_feed(chat.id)
           if db.can_view_warehouse(actor, w["id"])]
    if not whs:
        try:
            await update.message.reply_text(
                "🔒 В группе я показываю только склад этого чата. Тут склад "
                "не привязан (или у вас нет к нему доступа) — напишите мне "
                "в личку.")
        except Exception:
            pass
        return [], True
    return whs, True


async def _require_private(update) -> bool:
    """Отчёты с чувствительными данными (телефоны, долги, кассы, журнал) —
    только в личке: в группе PDF увидели бы все участники чата, в том числе
    по чужим складам (аудит 27.07.2026). True = можно продолжать."""
    if update.effective_chat and update.effective_chat.type != "private":
        try:
            await update.message.reply_text(
                "🔒 Эта команда работает в личке с ботом — напишите мне напрямую.")
        except Exception:
            pass
        return False
    return True


# --- Универсальная панель выбора склада для отчётов ---
# ПРАВИЛО ПРОЕКТА (владелец, 15.08.2026: «при ЛЮБОМ запросе — панель выбора
# складов и „все сразу“»): каждый отчёт по складам без явного склада в
# аргументах обязан спрашивать кнопками через _maybe_ask_warehouse, а не
# вываливать все склады. Новые отчёты — регистрировать в REPORT_PICKS.
REPORT_PICKS: dict = {}   # key -> {emoji, question, whs(actor), render}


async def _maybe_ask_warehouse(update, actor, key, params=None) -> bool:
    """Складов больше одного — спрашиваем кнопками (+ «Все сразу»).
    True — вопрос задан, команда должна выйти; False — склад один
    (или ни одного), пусть команда показывает сразу."""
    spec = REPORT_PICKS[key]
    whs = spec["whs"](actor)
    if len(whs) <= 1:
        return False
    payload = {"kind": "pick_report", "report": key, "user_id": actor["id"],
               "chat_id": update.effective_chat.id, "params": params or {}}
    token = new_pending(payload)
    kb = [[InlineKeyboardButton(f"{spec['emoji']} {w['name']}",
                                callback_data=f"prp:{token}:{w['id']}")]
          for w in whs]
    kb.append([InlineKeyboardButton("🗂 Все склады сразу",
                                    callback_data=f"prp:{token}:all")])
    kb.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
    await update.message.reply_text(spec["question"],
                                    reply_markup=InlineKeyboardMarkup(kb))
    return True


KNOWN_COMMANDS: set = set()  # заполняется в main() из зарегистрированных команд
COMMAND_CALLBACKS: dict = {}  # имя команды -> обработчик (для команд, присланных «кодом»)


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Опечатка в команде (/infobd вместо /dbinfo) — подсказываем ближайшие
    команды (просьба владельца 07.08.2026: бот молчал на опечатку, выглядело
    как поломка). Отвечаем только сотрудникам; в группе — только если команда
    адресована именно нашему боту (/команда@имябота), чтобы не встревать
    в команды других ботов чата."""
    msg = update.effective_message
    if msg is None or not msg.text or not msg.text.startswith("/"):
        return
    raw = msg.text.split()[0][1:]
    cmd, _, target = raw.partition("@")
    if update.effective_chat and update.effective_chat.type != "private":
        if target.lower() != (context.bot.username or "").lower():
            return
    tg_user = update.effective_user
    row = db.get_user(tg_user.id) if tg_user else None
    if row is None or not row["active"]:
        return  # незнакомцам не подсказываем — как и везде, тишина
    cmd_l = cmd.lower()
    if not cmd_l or cmd_l in KNOWN_COMMANDS:
        return
    matches = difflib.get_close_matches(cmd_l, sorted(KNOWN_COMMANDS),
                                        n=3, cutoff=0.6)
    # Перестановка букв целиком (/infobd -> /dbinfo) difflib может недооценить
    for known in KNOWN_COMMANDS:
        if known not in matches and sorted(known) == sorted(cmd_l):
            matches.insert(0, known)
    if matches:
        hint = " или ".join("/" + m for m in matches[:3])
        text = (f"🤔 Не знаю команду /{esc(cmd_l)}. "
                f"Возможно, вы имели в виду {hint}?")
    else:
        text = (f"🤔 Не знаю команду /{esc(cmd_l)}. "
                "Список команд — в /start.")
    try:
        await msg.reply_text(text)
    except Exception:
        pass


async def on_error(update, context):
    """Необработанная ошибка хендлера (ревизия 06.09.2026): раньше PTB
    только писал в лог, а пользователь видел молчание — «бот сломался».
    В личке — короткий ответ, в группе — тишина."""
    log.error("Ошибка в обработчике: %s", context.error, exc_info=context.error)
    try:
        chat = getattr(update, "effective_chat", None)
        msg = getattr(update, "effective_message", None)
        if chat is not None and chat.type == "private" and msg is not None:
            await msg.reply_text(
                "⚠️ Что-то пошло не так, команда не выполнена. Повторите "
                "через минуту; если повторится — покажите Джарвису: "
                f"{type(context.error).__name__}")
    except Exception:
        pass


async def on_chat_migrated(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Группа стала супергруппой — Telegram меняет id чата, и привязка
    ленты (/feed) молча слетала: команды в чате отвечали «склад не привязан»,
    лента операций пропадала. Теперь привязка переезжает автоматически."""
    msg = update.effective_message
    if msg is None:
        return
    if msg.migrate_to_chat_id:            # служебное сообщение в СТАРОМ чате
        old_id, new_id = msg.chat.id, msg.migrate_to_chat_id
    elif msg.migrate_from_chat_id:        # служебное сообщение в НОВОМ чате
        old_id, new_id = msg.migrate_from_chat_id, msg.chat.id
    else:
        return
    names = db.migrate_feed_chat(old_id, new_id)
    if not names:
        return                            # второе из двух служебных сообщений
    log.info("Чат %s переехал в %s, лента складов перенесена: %s",
             old_id, new_id, ", ".join(names))
    try:
        await context.bot.send_message(
            ADMIN_ID,
            "ℹ️ Групповой чат «" + esc(msg.chat.title or str(new_id))
            + "» переехал в супергруппу — привязка ленты складов ("
            + ", ".join(f"«{esc(n)}»" for n in names)
            + ") перенесена автоматически, ничего делать не нужно.",
            parse_mode="HTML")
    except Exception as e:
        log.warning("Не удалось сообщить админу о переезде чата: %s", e)


async def notify_admin(context, actor_row, text: str):
    """Дублирует админу каждую операцию, проведённую не им самим."""
    if actor_row["id"] == ADMIN_ID:
        return
    try:
        await context.bot.send_message(
            ADMIN_ID, f"🔔 <b>{esc(actor_row['name'])}</b>: {esc(text)}", parse_mode="HTML"
        )
    except Exception as e:
        log.warning("Не удалось уведомить админа: %s", e)


async def post_feed(context, wh_ids, text: str, exclude_chat_id=None):
    """Постит сводку операции в чаты-ленты складов, которых она коснулась.

    exclude_chat_id — чат, где операцию и так уже видели (операция сделана
    прямо в чате склада), туда дубль не шлём."""
    chats = set()
    for wh_id in wh_ids:
        wh = db.warehouse_by_id(wh_id)
        if wh and wh["feed_chat_id"]:
            chats.add(wh["feed_chat_id"])
    chats.discard(exclude_chat_id)
    for chat_id in chats:
        try:
            await context.bot.send_message(chat_id, text, parse_mode="HTML")
        except Exception as e:
            log.warning("Не удалось отправить в ленту %s: %s", chat_id, e)


def _feed_muted(user_id, wh_id) -> bool:
    """Накладные и приходы, проведённые САМИМ АДМИНОМ, не идут в ленту
    складов со скрытыми долгами (/hidedebts) — просьба владельца
    13.08.2026: «все мои операции не должны переходить в общий чат
    Бишкека — не накладные, не приходы; перемещения можно».
    Операции сотрудников и остальные типы идут в ленту как обычно."""
    return user_id == ADMIN_ID and wh_id in hidden_debt_wh_ids()


def _feed_muted_op(op_type, user_id, wh_id) -> bool:
    """То же правило, но для СВОДОК в общий чат (просьба владельца
    30.08.2026: «не хочу, чтобы в общий чат показывалось, сколько денег
    поступает МНЕ; поступления сотрудников — можно, а мне в личку все
    данные»). Отдельные операции админа лента и так не показывает
    (_feed_muted), но вечерние «Итоги дня» и /report в группе считали
    ОБЩУЮ сумму — деньги владельца были видны сотрудникам.
    Прячем те же типы, что и лента: накладные и приходы денег;
    перемещения/возвраты/списания/инкассации остаются."""
    return (op_type in ("invoice", "payment")
            and _feed_muted(user_id, wh_id))


async def feed_return_pdf(context, wh_id, client_label, p, op_id,
                          actor_name, note="", exclude_chat_id=None):
    """Возврат в ленту чата — PDF БЕЗ цен и БЕЗ долга (просьба владельца
    18.08.2026): только товар, количество и срок, как у перемещения.
    Долги Бишкека скрыты — текстовая сводка возврата светила долг клиента
    в общий чат. Возвратная накладная с ценами остаётся в личке."""
    wh = db.warehouse_by_id(wh_id)
    if not wh or not wh["feed_chat_id"] or wh["feed_chat_id"] == exclude_chat_id:
        return
    rows = []
    for it in p["items"]:
        rows.append([it["name"], it["volume"], f"{it['qty']} шт",
                     it.get("expiry") or "—"])
    total_qty = sum(it["qty"] for it in p["items"])
    now = datetime.now(BISHKEK)
    pdf = generate_report_pdf(
        "ВОЗВРАТ ТОВАРА",
        f"ОсОО «ВЕТОП» · от «{client_label}» · склад «{wh['name']}» · "
        f"{now.strftime('%d.%m.%Y %H:%M')} · операция №{op_id}",
        [{"headers": ["Товар", "Фасовка", "Количество", "Срок годности"],
          "rows": rows, "widths": [82, 26, 32, 27], "numbered": True,
          "footer": f"Итого: {len(rows)} позиций · {fmt_num(total_qty)} шт"}],
        footer=box_note_text(p["items"], with_total=False))
    caption = (f"🔙 <b>{esc(actor_name)}</b> — возврат от "
               f"«{esc(client_label)}» ({len(rows)} поз.)")
    if note:
        caption += f"\n{esc(note)}"
    try:
        await context.bot.send_document(
            chat_id=wh["feed_chat_id"],
            document=InputFile(pdf, filename=(
                f"возврат_{safe_filename(client_label)}_"
                f"{now.strftime('%d%m%Y_%H%M')}.pdf")),
            caption=caption, parse_mode="HTML")
    except Exception as e:
        log.warning("Не удалось отправить возврат в ленту склада %s: %s", wh_id, e)


async def feed_invoice_pdf(context, wh_id, client_label, p, old_debt, total,
                           caption=None, exclude_chat_id=None, op_id=None):
    """PDF проведённой накладной — в чат-ленту склада (просьба владельца:
    накладные Каракола видны всей команде склада). Сводка операции идёт
    подписью к файлу — отдельное текстовое сообщение не шлём (дубль)."""
    wh = db.warehouse_by_id(wh_id)
    if not wh or not wh["feed_chat_id"] or wh["feed_chat_id"] == exclude_chat_id:
        return
    try:
        await send_invoice_pdf(context, wh["feed_chat_id"], client_label, p,
                               old_debt, total, caption=caption, op_id=op_id)
    except Exception as e:
        log.warning("Не удалось отправить PDF в ленту склада %s: %s", wh_id, e)


async def feed_operation(context, op_id: int, actor_name: str, prefix: str,
                         note: str = "", exclude_chat_id=None):
    op = db.get_operation(op_id)
    if op is None:
        return
    text = f"{prefix} <b>{esc(actor_name)}</b> — {esc(op['summary'])}"
    if note:
        text += f"\n{esc(note)}"
    await post_feed(context, db.operation_warehouses(op), text,
                    exclude_chat_id=exclude_chat_id)


# ---------- Системный промпт ----------
# Разделён на две части ради кэширования (экономия ~90% на повторных чтениях):
# статичная (правила + прайс, одинаковые для всех и помеченные cache_control)
# и динамичная (дата, сотрудник, склады) — она идёт ПОСЛЕ статичной,
# чтобы не ломать кэш-префикс.

def _build_static_system() -> str:
    parts = []
    parts.append('Ты — помощник компании ОсОО «ВЕТОП», оптового поставщика ветеринарных препаратов. '
                 'Ты разбираешь сообщения сотрудников и превращаешь их в структурированные действия.')
    parts.append('Данные о сегодняшней дате, сотруднике и складах — в отдельном системном блоке ниже.')
    parts.append("")
    parts.append("=== РЕЖИМ 1: ВОПРОСЫ О ПРАЙСЕ ===")
    parts.append("Отвечай на вопросы о ценах, фасовках, составе препаратов. Кратко и по делу, обычным текстом.")
    parts.append("")
    parts.append("=== РЕЖИМ 2: НАКЛАДНАЯ ===")
    parts.append("Когда сотрудник перечисляет клиента и товары — верни ТОЛЬКО JSON, без пояснений и без ```:")
    parts.append('{"action": "invoice", "client": "Имя контрагента", "warehouse": null, "debt": 0, "payment": 0, '
                 '"phone": null, '
                 '"items": [{"name": "точное название из прайса", "volume": "фасовка", "qty": количество_в_штуках, '
                 '"box_qty": количество_коробок_или_null, "price": цена_из_прайса, '
                 '"price_explicit": false}]}')
    parts.append('- "price": цена из прайса; если сотрудник сам написал цену в строке '
                 'товара («по 600», «цена 85») — поставь её и "price_explicit": true.')
    parts.append('- "phone": если сотрудник указал телефон клиента — строкой, иначе null.')
    parts.append('- Дата в начале («накладная от 13.10:», «отгружено 13.10») — дата отгрузки, '
                 'бот возьмёт её сам: это не клиент, не количество и не цена.')
    parts.append('- "client": полное имя контрагента, как его назвал сотрудник. У многих клиентов '
                 'в имени есть город или село, где находится их аптека («Асан Токмок», '
                 '«Джумгалбек Кара-Балта») — это ЧАСТЬ ИМЕНИ клиента, включай её в "client".')
    parts.append('- "warehouse": заполняй ТОЛЬКО если явно прозвучало слово «склад» '
                 '(«со склада Ош», «склад Бишкек»). Просто название города рядом с именем '
                 'клиента — НЕ склад, а часть имени; в этом случае warehouse = null '
                 '(бот сам подставит склад сотрудника).')
    parts.append('- "debt": заполняй ТОЛЬКО если сотрудник сам явно указал долг числом (например «долг 31470»). '
                 'Старый долг существующих клиентов бот подставит из базы автоматически — не выдумывай его.')
    parts.append('- "payment": если вместе с накладной указан приход/оплата (например «приход 5000»), иначе 0.')
    parts.append("")
    parts.append("=== РЕЖИМ 3: ПРИХОД ДЕНЕГ (без товаров) ===")
    parts.append('Если сообщение — только оплата без товаров («Асан приход 5000», «Асан оплатил 3000»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "payment", "client": "Имя контрагента", "amount": сумма, "warehouse": null}')
    parts.append('- "client": имя целиком, как написал сотрудник. У многих клиентов в имени '
                 'есть город или село («Ден Каракол», «Асан Токмок», «Аку Куба Карабалта») — '
                 'это ЧАСТЬ ИМЕНИ, включай её в "client" и НЕ считай складом.')
    parts.append('- "warehouse": заполняй ТОЛЬКО если явно прозвучало слово «склад» '
                 '(«со склада Ош»). Город рядом с именем — не склад, тогда warehouse = null.')
    parts.append('- Несколько сумм от ОДНОГО клиента («приход 13550 и 61620», «два прихода», '
                 'ответ «можно отдельно» на твой вопрос) — добавь поле "amounts": [13550, 61620] '
                 '(ВСЕ суммы списком, в порядке из сообщения), а в "amount" положи первую. '
                 'Одна сумма — просто "amount", без "amounts". НИКОГДА не отбрасывай '
                 'вторую и последующие суммы — бот проведёт каждую отдельной операцией.')
    parts.append("")
    parts.append("=== РЕЖИМ 4: ПРИХОД / ПЕРЕМЕЩЕНИЕ ТОВАРА ===")
    parts.append('Если сообщение — пополнение склада товаром или перемещение между складами '
                 '(например «Беке: Альтопен 100мл 2к», «на склад Манас: ...», '
                 '«с Бишкека на Каракол: ...», «нужно на Каракол: ...»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "transfer", "from_warehouse": null_или_имя_склада, "to_warehouse": "имя склада", '
                 '"items": [{"name": "...", "volume": "...", "qty": штук, "box_qty": коробок_или_null, '
                 '"price": цена, "expiry": null_или_срок, "lot": null_или_номер_серии}]}')
    parts.append('- Если назван сотрудник — подставь имя склада этого сотрудника в to_warehouse '
                 '(список сотрудников и складов — в блоке ниже).')
    parts.append('- "from_warehouse" заполняй только при явном перемещении «с X на Y»; '
                 'приход товара извне (с завода/базы) — null.')
    parts.append('- "expiry": срок годности, если указан рядом с товаром («срок 11.2028», '
                 '«11/28», «до 12.27») — строкой в формате "MM.YYYY" (месяц двумя цифрами, '
                 'год четырьмя); не указан — null.')
    parts.append('- "lot": номер серии/партии завода, если назван рядом с товаром '
                 '(«партия 2606912», «серия A123») — строкой как есть; не назван — null.')
    parts.append("ВАЖНО: не путай накладную с приходом. Выбирай transfer ТОЛЬКО если есть "
                 "явные слова прихода («приход», «привезли», «пополнение», «на склад X: ...» "
                 "в начале), перемещения («с X на Y»), или первое слово — точное имя "
                 "сотрудника из списка в блоке ниже.")
    parts.append("Если в сообщении имя человека и товары — это накладная (invoice), ДАЖЕ если "
                 "упомянут склад: склад пиши в поле warehouse, а не делай transfer. Имена "
                 "клиентов бывают похожи на названия складов и имена сотрудников (учти, что "
                 "голосовые распознаются с ошибками). Если сомневаешься, накладная это или "
                 "приход — не выбирай ничего, спроси текстом.")
    parts.append("Перемещение между складами проводит только админ — заявка обычного "
                 "сотрудника уйдёт ему на подтверждение, это нормально.")
    parts.append("")
    parts.append("=== РЕЖИМ 5: МИНИМАЛЬНЫЕ ОСТАТКИ (только админ и старшие) ===")
    parts.append('Если сообщение задаёт неснижаемый остаток («минимум для Каракола: '
                 'Альтопен 100мл 20 шт, Дексатоп 50мл 10 шт»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "set_min", "warehouse": "имя склада", '
                 '"items": [{"name": "точное название из прайса", "volume": "фасовка", "qty": число}]}')
    parts.append('- qty: 0 означает убрать порог для товара.')
    parts.append("")
    parts.append("=== РЕЖИМ 6: ИНВЕНТАРИЗАЦИЯ ===")
    parts.append('Если сообщение — пересчёт фактических остатков («инвентаризация: '
                 'Альтопен 100мл 18, Дексатоп 50мл 9», «инвентаризация Каракол: ...», '
                 '«фактический остаток: ...»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "inventory", "warehouse": null_или_имя_склада, '
                 '"items": [{"name": "точное название из прайса", "volume": "фасовка", "qty": фактическое_количество}]}')
    parts.append('- qty — сколько товара РЕАЛЬНО насчитали на складе (может быть 0).')
    parts.append('- Здесь коробки тоже переводи в штуки по прайсу.')
    parts.append("")
    parts.append("=== РЕЖИМ 7: СПЕЦЦЕНЫ КЛИЕНТА (только админ и старшие) ===")
    parts.append('Если сообщение задаёт индивидуальную цену («цена для Асана: '
                 'Альтопен 100мл 85», «спеццена для Асана ...»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "set_price", "client": "Имя", "warehouse": null, '
                 '"items": [{"name": "точное название из прайса", "volume": "фасовка", "price": цена}]}')
    parts.append('- price: 0 означает убрать спеццену (вернётся цена прайса).')
    parts.append("")
    parts.append("=== РЕЖИМ 8: ВОЗВРАТ ТОВАРА ОТ КЛИЕНТА ===")
    parts.append('Если клиент возвращает товар («возврат от Асана: Альтопен 100мл 5 шт»), '
                 'верни ТОЛЬКО JSON:')
    parts.append('{"action": "return", "client": "Имя", "warehouse": null, '
                 '"items": [{"name": "точное название из прайса", "volume": "фасовка", '
                 '"qty": штук, "box_qty": коробок_или_null, "price": цена, '
                 '"price_explicit": false, "expiry": null_или_срок}]}')
    parts.append('- price бери из прайса; если сотрудник сам явно написал цену возврата '
                 '(например «по 85») — поставь её и "price_explicit": true.')
    parts.append('- "expiry": срок годности, если указан рядом с товаром '
                 '(«срок 11.2028», «11/28») — строкой "MM.YYYY"; нет — null '
                 '(бот сам спросит срок с упаковки, это нормально).')
    parts.append('- Коробки переводи в штуки как обычно. Возврат подтверждает админ.')
    parts.append("")
    parts.append("=== РЕЖИМ 10: ТЕЛЕФОН КЛИЕНТА ===")
    parts.append('Если сообщение сохраняет номер клиента («телефон Асана: 0700 12 34 56», '
                 '«номер Асана 0555443322»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "set_phone", "client": "Имя", "phone": "номер строкой", "warehouse": null}')
    parts.append("")
    parts.append("=== РЕЖИМ 9: СДАЧА ВЫРУЧКИ (ИНКАССАЦИЯ) ===")
    parts.append('Если сотрудник сдаёт наличные руководителю («сдал 50000», «сдаю выручку '
                 '50 000», «инкассация 30000»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "handover", "amount": сумма}')
    parts.append('- Если в сообщении назван СОТРУДНИК, который сдал деньги '
                 '(«Азамат сдал кассу 228500», «от Азамата: сдал 50000», '
                 '«Данияр сдал выручку 30000») — это админ принимает деньги '
                 'у сотрудника: добавь поле "as_employee": "<Имя сотрудника>" '
                 '(имя — из списка сотрудников в динамическом блоке).')
    parts.append("")
    parts.append("=== РЕЖИМ 11: ИЗМЕНЕНИЕ ОБЩЕГО ПРАЙСА (только админ) ===")
    parts.append('Если админ меняет цену в общем прайсе — БЕЗ имени клиента '
                 '(«новая цена Альтопен 100мл — 95», «поменяй цену Дексатоп 50мл на 190», '
                 '«теперь Клозатоп 1л стоит 990»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "change_price", "items": [{"name": "точное название из прайса", '
                 '"volume": "фасовка", "price": новая_цена}]}')
    parts.append('- Не путай со спецценой клиента (set_price): там всегда названо имя клиента. '
                 'Здесь меняется прайс для всех.')
    parts.append("")
    parts.append("=== РЕЖИМ 12: ОБЕЩАНИЕ ОПЛАТЫ ===")
    parts.append('Если клиент пообещал заплатить («Асан обещал 50000 в пятницу», '
                 '«Болот заплатит 20000 пятнадцатого», «Асан обещал рассчитаться завтра»), '
                 'верни ТОЛЬКО JSON:')
    parts.append('{"action": "promise", "client": "Имя", "amount": сумма_или_0, "date": "YYYY-MM-DD"}')
    parts.append('- Дату вычисли из сегодняшней даты (в блоке ниже): «завтра», «в пятницу», '
                 '«15 числа» → конкретная дата ISO. Если дата не названа — поставь завтра.')
    parts.append('- Если сумма не названа — amount: 0.')
    parts.append('Если клиент ВЫПОЛНИЛ обещание («Асан выполнил обещание», «Асан закрыл '
                 'обещание») или обещание надо УБРАТЬ («удали обещание Асана», «отмени '
                 'обещание Асан», «сними обещание») — верни ТОЛЬКО JSON: '
                 '{"action": "promise_done", "client": "Имя"}')
    parts.append('- promise_done выбирай только при слове «обещание». Если названа сумма '
                 'принесённых денег («Асан принёс 5000») — это оплата, режим 3.')
    parts.append("")
    parts.append("=== РЕЖИМ 13: СПИСОК НОВЫХ КЛИЕНТОВ (только админ) ===")
    parts.append('Если админ передаёт список клиентов для справочника («добавь клиентов '
                 'на Каракол: Асан, Болот, ...», «новые клиенты: ...», или фото списка '
                 'клиентов), верни ТОЛЬКО JSON:')
    parts.append('{"action": "add_clients", "warehouse": null_или_имя_склада, '
                 '"clients": [{"name": "Полное имя", "debt": 0, "phone": null_или_телефон}]}')
    parts.append('- Имена пиши полностью, включая город/село («Джумгалбек Кара-Балта»).')
    parts.append('- "debt": стартовый долг клиента, если указан рядом с именем '
                 '(«Асан — 31470», «Болот долг 12000»); не указан — 0.')
    parts.append('- "phone": телефон, если указан рядом с именем; не указан — null.')
    parts.append('- Выбирай этот режим только при явных словах о добавлении клиентов, '
                 'без товаров.')
    parts.append("")
    parts.append("=== РЕЖИМ 14: ДОБАВИТЬ ТОВАР В ПОСЛЕДНЮЮ НАКЛАДНУЮ ===")
    parts.append('Если сотрудник дополняет уже выписанную накладную («добавь в последнюю '
                 'накладную Мустанга: Дексатоп 50мл 5 шт», «допиши к накладной Асана ...», '
                 '«забыл в накладную Асана добавить ...»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "amend_invoice", "client": "Имя", "warehouse": null, '
                 '"op_id": номер_накладной_или_null, '
                 '"items": [{"name": "точное название из прайса", "volume": "фасовка", '
                 '"qty": штук, "box_qty": коробок_или_null, "price": цена}]}')
    parts.append('- "op_id": если назван НОМЕР накладной («добавь в накладную '
                 '№45: ...») — обязательно заполни его; не назван — null '
                 '(возьмётся последняя накладная клиента).')
    parts.append('- В items — ТОЛЬКО добавляемые товары; старые бот подставит сам. '
                 'Коробки переводи в штуки как обычно. Если нужно изменить '
                 'количество или убрать товар — это режим 16 (замена целиком).')
    parts.append("")
    parts.append("=== РЕЖИМ 16: ЗАМЕНИТЬ НАКЛАДНУЮ ЦЕЛИКОМ ===")
    parts.append('Если сотрудник исправляет уже проведённую накладную — меняет '
                 'количество, убирает товар, переделывает состав («замени '
                 'накладную №45: Асан, Альтопен 100мл 10 шт, ...», «исправь '
                 'накладную Асана: ...», «в накладной №45 должно быть ...»), '
                 'верни ТОЛЬКО JSON:')
    parts.append('{"action": "replace_invoice", "op_id": номер_накладной_или_null, '
                 '"client": "Имя_или_null", "warehouse": null, '
                 '"items": [полный НОВЫЙ состав накладной, поля как в режиме 2]}')
    parts.append('- "op_id": номер накладной, если назван («накладную №45», '
                 '«накладная 45»); не назван — null.')
    parts.append('- Без номера обязательно имя клиента — заменится его ПОСЛЕДНЯЯ '
                 'накладная.')
    parts.append('- items — полный новый состав (все товары, которые должны '
                 'остаться), цены из прайса, коробки переводи в штуки.')
    parts.append('- Не путай с режимом 14: там товары ДОБАВЛЯЮТСЯ к старым, '
                 'здесь состав заменяется целиком.')
    parts.append("")
    parts.append("=== РЕЖИМ 15: СПИСАНИЕ ТОВАРА СО СКЛАДА ===")
    parts.append('Если товар убирают со склада без покупателя и без денег («спиши '
                 'Альтопен 100мл 5 шт — просрочка», «списание Каракол: Дексатоп 50мл '
                 '3 шт, бой», «утилизация ...», «разбилось 2 флакона ...», '
                 '«испортился ...»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "writeoff", "warehouse": null_или_имя_склада, '
                 '"reason": "причина", '
                 '"items": [{"name": "точное название из прайса", "volume": "фасовка", '
                 '"qty": штук, "box_qty": коробок_или_null, "price": цена, '
                 '"expiry": null_или_срок}]}')
    parts.append('- "reason": причина коротко словами («просрочка», «бой», «порча», '
                 '«недостача», «утилизация»); не названа — "не указана".')
    parts.append('- "expiry": срок годности списываемой партии, если назван («срок '
                 '11.2028», «11/28») — строкой "MM.YYYY"; не назван — null '
                 '(бот спросит сам, это нормально).')
    parts.append('- price бери из прайса — она нужна для суммы списания. '
                 'Коробки переводи в штуки как обычно.')
    parts.append('- Не путай с возвратом (там есть клиент, товар приходит НА склад) '
                 'и с инвентаризацией (там фактический остаток, а не сколько убрать).')
    parts.append('- Списание проводит только админ — заявка сотрудника уйдёт ему '
                 'на подтверждение, это нормально.')
    parts.append("")
    parts.append("=== РЕЖИМ 17: ЗАКУП И КУРС (только админ) ===")
    parts.append('Закупочная цена товара — слова «закуп», «закупочная цена», '
                 '«себестоимость» («закупочная цена Дексатоп 50мл 0.47», '
                 '«закуп Пенстоп-G 100мл 2.5 доллара», можно списком), '
                 'верни ТОЛЬКО JSON:')
    parts.append('{"action": "set_buy_price", "currency": "usd", '
                 '"items": [{"name": "точное название из прайса", '
                 '"volume": "фасовка", "price": цена_за_штуку}]}')
    parts.append('- currency: "usd" по умолчанию (закупают в долларах); '
                 'если явно сказано «сом» — "som" (сомовая цена запишется '
                 'как есть, курс её потом не меняет).')
    parts.append('- price — цена за ОДНУ штуку (единицу прайса); количества '
                 'здесь нет, коробки в штуки не переводи.')
    parts.append('Курс доллара («курс 88», «курс доллара 87.5») → '
                 '{"action": "set_usd_rate", "rate": число}')
    parts.append('Накладные расходы на закуп («накладные расходы 10%», '
                 '«расходы на растаможку 12 процентов») → '
                 '{"action": "set_buy_markup", "percent": число}')
    parts.append('- Не путай с режимом 11: там ПРОДАЖНАЯ цена прайса, здесь — '
                 'закупочная (слова «закуп», «курс», «расходы»).')
    parts.append("")
    parts.append("=== РЕЖИМ 18: ИСПРАВЛЕНИЕ СРОКА ПАРТИИ (только админ) ===")
    parts.append('Если админ исправляет ОШИБОЧНО записанный срок годности партии '
                 'на складе — товар никуда не движется, меняется только срок '
                 '(«исправь срок Пенстоп-G 100мл на Кара-Балте: 06.2028 на '
                 '06.2029», «перенеси партию Дексатоп 50мл 11.2027 в 11.2028 '
                 'на Караколе»), верни ТОЛЬКО JSON:')
    parts.append('{"action": "fix_expiry", "warehouse": "имя склада", '
                 '"name": "точное название из прайса", "volume": "фасовка", '
                 '"old_expiry": "MM.YYYY или null", "new_expiry": "MM.YYYY", '
                 '"qty": число_или_null}')
    parts.append('- old_expiry — неверный срок, который записан сейчас '
                 '(null = партия «без срока»); new_expiry — правильный срок.')
    parts.append('- qty — только если явно названо количество; не названо — '
                 'null (переносится вся партия).')
    parts.append('- Не путай со списанием (там товар убирают) и перемещением '
                 '(там другой склад): здесь товар остаётся, правится запись срока.')
    parts.append("")
    parts.append("=== ВАЖНО: КОРОБКИ ===")
    parts.append('Сотрудники могут писать количество коробками: "1к", "2к", "3к" и т.д.')
    parts.append('В прайсе у каждого товара есть "шт/кор" — количество штук в одной коробке.')
    parts.append("Ты ОБЯЗАН перевести коробки в штуки: qty = количество_коробок × шт_в_коробке")
    parts.append("Примеры:")
    parts.append('- "Албенивер 200мл 1к" → 1 коробка × 50 шт/кор = qty: 50, box_qty: 1')
    parts.append('- "Альтопен 100мл 2к" → 2 коробки × 80 шт/кор = qty: 160, box_qty: 2')
    parts.append('- "Дексатоп 50мл 10 шт" → qty: 10, box_qty: null (просто штуки, без пересчёта)')
    parts.append('Другие обозначения коробок: "к", "кор", "коробка", "коробок", "box"')
    parts.append('ШПРИЦЫ ЦЕФТИ DC и ЦЕФНОМ LC: коробка БОЛЬШАЯ = 288 шт (12 пачек '
                 'по 24). "пач"/"пачка"/"уп" = 24 шт: "Цефти DC 2 пач" → qty: 48, '
                 'box_qty: null; "Цефти DC 1 к" → qty: 288, box_qty: 1.')
    parts.append("")
    parts.append("=== РЕЖИМ: ПЕРЕИМЕНОВАНИЕ КЛИЕНТА (только админ) ===")
    parts.append('«переименуй клиента Сапаркулова Алмагул в Сапаркулова Алмагуль» / '
                 '«переименуй Динислам Токмок на Нураалы Токмок» / '
                 '«исправь имя Ден Каракол на Денис Каракол» → верни ТОЛЬКО JSON: '
                 '{"action": "rename_client", "client": "старое имя", '
                 '"new_name": "новое имя", "warehouse": null}')
    parts.append('- ПОРЯДОК ВАЖЕН: "client" — имя, которое стоит в сообщении ПЕРВЫМ '
                 '(оно уже есть в базе), "new_name" — имя ПОСЛЕ слова «в», «на» или '
                 '«→» (его в базе ещё нет). Местами не меняй.')
    parts.append('- Оба имени пиши В ТОЧНОСТИ как в сообщении — ничего не исправляй '
                 'и не подставляй из списка известных клиентов. warehouse — только '
                 'если явно назван склад, иначе null.')
    parts.append("")
    parts.append("=== РЕЖИМ: ПСЕВДОНИМЫ КЛИЕНТОВ (только админ) ===")
    parts.append('«Вика Уманец — она же Виктория» / «запомни: Валя это Валентина и Валя '
                 'Липатова» → верни ТОЛЬКО JSON: {"action": "client_alias", '
                 '"client": "основное имя клиента", "warehouse": null, '
                 '"aliases": ["Имя1", "Имя2"]}')
    parts.append('- client — имя из справочника; aliases — дополнительные имена. '
                 'Если в сообщении назван склад («склад Каракол», «на Караколе») — '
                 'заполни warehouse; иначе null (бот сам найдёт клиента по складам). '
                 'Несколько клиентов за раз — несколько сообщений, обработай первого '
                 'и попроси прислать остальных отдельно.')
    parts.append("")
    parts.append("=== ДРУГИЕ ПРАВИЛА ===")
    parts.append("- Цены бери СТРОГО из прайса")
    parts.append("- Если товар не найден — напиши текстом что не нашёл")
    parts.append("- Если что-то неясно — уточни у сотрудника текстом")
    parts.append("- Имя контрагента обязательно для накладной и прихода денег")
    parts.append('- Если сообщение начинается с «проведи за <Имя>:» или «за <Имя>:», '
                 'где <Имя> — имя СОТРУДНИКА (из списка сотрудников в динамическом '
                 'блоке), добавь в JSON действия поле "as_employee": "<Имя>". '
                 'В остальных случаях это поле не добавляй.')
    parts.append('- В динамическом блоке будет список «Известные клиенты». '
                 'Сообщения часто приходят из распознавания голоса с ошибками '
                 'в именах: если имя клиента в сообщении созвучно одному из '
                 'списка — подставь точное имя из списка. Если не похоже ни '
                 'на одно — это новый клиент: оформляй с именем как есть, '
                 'НЕ спрашивай подтверждения и не проверяй существование.')
    parts.append('- ВАЖНО про подстановку имён: заменяй имя только когда это '
                 'ОЧЕВИДНО тот же человек (совпадает почти всё слово: '
                 '«Осон Токмон» → «Асан Токмок»). Короткое имя НЕ раздувай до '
                 'длинного чужого («Ден» — это НЕ «Данияр Алышбаев») и не '
                 'выбрасывай из имени слова, включая города («Ден Каракол» '
                 'остаётся «Ден Каракол»). Сомневаешься — оставь имя как есть, '
                 'бот сам предложит похожих кнопками.')
    parts.append('- Ты НЕ проводишь операции сам: после твоего JSON бот показывает '
                 'карточку, которую человек ещё должен подтвердить кнопкой, а бот '
                 'может и отказать (клиента нет, товара не хватает). Никогда не '
                 'пиши «я провёл/записал приход/накладную». Пометка '
                 '[ИТОГ БОТА: …] в твоём прошлом ответе — это реальный результат, '
                 'опирайся только на неё.')
    parts.append('- Список «Известные клиенты» НЕПОЛНЫЙ (лишь часть справочника). '
                 'На вопрос «есть ли клиент X?» не отвечай по списку — скажи, что '
                 'точно проверить можно командой /client X (карточка, ищет по всем '
                 'складам) или /clients Склад (весь справочник).')
    parts.append("")
    parts.append("ПРАЙС-ЛИСТ (формат: №. Название | Фасовка | шт/кор | цена):")
    parts.append(prices.PRICE_LIST_TEXT)
    parts.append("")
    parts.append("Сотрудники пишут и диктуют по-русски или по-кыргызски (бывает "
                 "вперемешку) — понимай оба языка. Названия товаров всё равно "
                 "сопоставляй с прайсом, числительные переводи в цифры.")
    parts.append("Отвечай кратко, на языке сотрудника (по умолчанию — на русском).")
    return "\n".join(parts)


# Строится один раз: байт-в-байт одинаковый для всех запросов — иначе кэш не работает.
STATIC_SYSTEM = _build_static_system()


def _static_prompt_problems() -> list:
    """Самопроверка экономии при старте: статичный блок обязан быть
    байт-в-байт одинаковым от вызова к вызову и без сегодняшней даты —
    иначе кэш промпта (90% скидка на правила+прайс) молча перестаёт
    работать, и каждый запрос платит полную цену. Список проблем пустой,
    когда всё в порядке; найденное уходит тревогой админу в _post_init."""
    problems = []
    if _build_static_system() != _build_static_system():
        problems.append("статичный блок промпта собирается по-разному "
                        "от вызова к вызову")
    if datetime.now(BISHKEK).strftime("%d.%m.%Y") in STATIC_SYSTEM:
        problems.append("в статичный блок промпта попала сегодняшняя дата")
    return problems


def _refresh_price_dependents():
    """После изменения прайса: пересобрать системный промпт и подсказку Whisper.
    Кэш промпта при этом обновится один раз — это нормально."""
    global STATIC_SYSTEM, STT_PROMPT
    STATIC_SYSTEM = _build_static_system()
    STT_PROMPT = _build_stt_prompt()


# Известные клиенты дёргаются на каждое сообщение (фильтр чатов складов,
# динамический промпт) — а данные меняются редко. Кэш на 2 минуты.
_KNOWN_CLIENTS_CACHE = {"ts": 0.0, "data": {}}


def known_clients_cached(limit: int, wh_ids: list = None) -> list:
    """Имена клиентов с кэшем 2 мин; wh_ids — только эти склады (для
    промпта сотрудника), None — вся база (фильтр чатов, подсказка STT)."""
    now = time.monotonic()
    if now - _KNOWN_CLIENTS_CACHE["ts"] > 120:
        _KNOWN_CLIENTS_CACHE["data"] = {}
        _KNOWN_CLIENTS_CACHE["ts"] = now
    key = tuple(sorted(wh_ids)) if wh_ids is not None else None
    if key not in _KNOWN_CLIENTS_CACHE["data"]:
        _KNOWN_CLIENTS_CACHE["data"][key] = db.known_client_names(300, wh_ids)
    return _KNOWN_CLIENTS_CACHE["data"][key][:limit]


def build_dynamic_system(actor) -> str:
    """Маленький изменяемый блок: дата, сотрудник, склады."""
    own = db.warehouse_of(actor["id"])
    visible = db.visible_warehouses(actor)
    role = {"admin": "админ", "senior": "старший"}.get(actor["role"], "обычный сотрудник")
    lines = [
        f"Сегодня: {datetime.now(BISHKEK).strftime('%d.%m.%Y')}.",
        f"Сотрудник: {actor['name']} (роль: {role}).",
        f"Его склад по умолчанию: «{own['name'] if own else '—'}».",
        "Склады, доступные сотруднику: "
        + (", ".join(f"«{w['name']}»" for w in visible) or "—") + ".",
        "Сотрудники и их склады по умолчанию:",
    ]
    for u in db.list_users():
        w = db.warehouse_of(u["id"])
        if w:
            lines.append(f"- {u['name']} → склад «{w['name']}»")
    lines.append("Все склады: " + ", ".join(f"«{w['name']}»" for w in db.all_warehouses()))
    # Только имена клиентов СКЛАДОВ СОТРУДНИКА (правила про список — в
    # статичном кэшируемом блоке; чужие склады сотруднику не показываем).
    wh_ids = None if is_admin(actor) else [w["id"] for w in visible]
    known = known_clients_cached(40, wh_ids)
    if known:
        lines.append("Известные клиенты: " + ", ".join(known) + ".")
    return "\n".join(lines)


# Слово «Черновик» отрезается ДО отправки модели (DRAFT_RE) — без этой
# подсказки она видит голый текст и может принять накладную за приход
# на склад: инцидент 30.08.2026, «Черновик. Аза Манас шаары (Бека) …» —
# в имени клиента и сотрудник («Аза» ≈ Азамат), и склад («Манас»), бот
# ответил «приход товара извне может внести только админ».
DRAFT_HINT = ("\nСОТРУДНИК ВЫПИСЫВАЕТ ЧЕРНОВИК НАКЛАДНОЙ (он начал сообщение "
              "словом «черновик», оно уже убрано). Это ВСЕГДА РЕЖИМ 2 "
              "(invoice): первая строка — имя клиента целиком, даже если в "
              "нём есть название склада или имя сотрудника («Аза Манас шаары "
              "(Бека)» — это ИМЯ КЛИЕНТА). НИКОГДА не выбирай здесь transfer, "
              "writeoff, inventory или return.")


def system_blocks(actor, draft=False) -> list:
    """Системный промпт с кэшированием статичной части (~90% скидка на чтениях).

    TTL 1 час (а не 5 минут по умолчанию): сообщения приходят с перерывами
    больше 5 минут, и короткий кэш почти всегда протухал — каждый запрос
    платил за запись. Часовой кэш пишется один раз (2x вместо 1.25x), дальше
    чтения по 0.1x, и каждое обращение продлевает его ещё на час."""
    return [
        {"type": "text", "text": STATIC_SYSTEM,
         "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        {"type": "text", "text": build_dynamic_system(actor)
                                 + (DRAFT_HINT if draft else "")},
    ]


def _extract_action_strict(reply: str):
    decoder = json.JSONDecoder()
    i = reply.find("{")
    while i != -1:
        try:
            obj, _ = decoder.raw_decode(reply[i:])
            if isinstance(obj, dict) and "action" in obj:
                return obj
        except json.JSONDecodeError:
            pass
        i = reply.find("{", i + 1)
    return None


def _json_lenient(reply: str) -> str:
    """Типичные огрехи модели, из-за которых JSON не разбирался и заказ
    из шести строк получал ответ «список слишком длинный» (11.09.2026):
    комментарии // после значений, запятая перед } или ], None/True/False
    по-питоньи, ```-ограды."""
    t = reply.replace("```json", " ").replace("```", " ")
    if len(t) > 20000:
        # Разбор по кавычкам квадратичен на несбалансированных кавычках:
        # 32k символов — 4 с блокировки (аудит 18.10.2026). Такой ответ —
        # патология модели, строгий разбор уже не прошёл.
        return t

    def _outside(seg: str) -> str:
        seg = re.sub(r"//[^\n]*", "", seg)
        seg = re.sub(r",\s*([}\]])", r"\1", seg)
        seg = re.sub(r"\bNone\b", "null", seg)
        seg = re.sub(r"\bTrue\b", "true", seg)
        return re.sub(r"\bFalse\b", "false", seg)
    # Строки в кавычках не трогаем — «ИП Нон//Стоп», «None» в имени
    # клиента, телефон с http:// должны дойти как есть (аудит 14.09.2026).
    return re.sub(r'"(?:\\.|[^"\\])*"|[^"]+',
                  lambda m: m.group(0) if m.group(0).startswith('"') else _outside(m.group(0)),
                  t)


def extract_action(reply: str):
    """Достаёт из ответа модели первый JSON-объект с полем action."""
    obj = _extract_action_strict(reply)
    if obj is None and "{" in reply:
        obj = _extract_action_strict(_json_lenient(reply))
    return obj


# Усилие ИИ (19.10.2026, «делай» владельца, экономия): у Sonnet 5
# «размышление» включено по умолчанию и оплачивается как выходные токены.
# Разбор короткой операции — простая задача, output_config.effort
# снижает число токенов на размышление. CLAUDE_EFFORT: low | medium |
# high (пусто — не передавать). Если API отвергнет параметр (старая
# модель/прокси), бот один раз повторит запрос без него и дальше работает
# как раньше (_EFFORT_OFF).
CLAUDE_EFFORT = os.environ.get("CLAUDE_EFFORT", "medium").strip().lower()
if CLAUDE_EFFORT not in ("", "low", "medium", "high"):
    CLAUDE_EFFORT = "medium"
_EFFORT_OFF = {"reason": ""}


def _effort_kwargs() -> dict:
    if not CLAUDE_EFFORT or _EFFORT_OFF["reason"]:
        return {}
    return {"extra_body": {"output_config": {"effort": CLAUDE_EFFORT}}}


async def _claude_create(**kw):
    """messages.create с усилием ИИ; непринятый параметр — повтор без него."""
    extra = _effort_kwargs()
    try:
        return await anthropic_client.messages.create(**kw, **extra)
    except Exception as e:
        msg = str(e)
        if extra and ("output_config" in msg or "effort" in msg) \
                and getattr(e, "status_code", 400) == 400:
            _EFFORT_OFF["reason"] = msg[:200]
            log.warning("API не принял усилие ИИ (%s) — дальше без него: %s",
                        CLAUDE_EFFORT, msg[:200])
            return await anthropic_client.messages.create(**kw)
        raise


# Цены Anthropic, $ за миллион токенов: (вход, выход).
# Кэш: чтение = 10% от входа, запись часового кэша = 200% от входа.
MODEL_PRICES_USD = {
    "claude-sonnet-5": (2.0, 10.0),    # сверено со справочником 06.09.2026
    "claude-sonnet-4-5": (3.0, 15.0),
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-opus-4-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0),
}


def _request_cost_usd(model: str, input_tokens: int, output_tokens: int,
                      cache_read: int, cache_write: int) -> float:
    p_in, p_out = MODEL_PRICES_USD.get(model, (3.0, 15.0))
    return (input_tokens * p_in + output_tokens * p_out
            + cache_read * p_in * 0.1 + cache_write * p_in * 2.0) / 1_000_000


def track_usage(resp):
    """Пишет стоимость каждого запроса к API в базу (для /api)."""
    try:
        u = resp.usage
        inp = u.input_tokens or 0
        out = u.output_tokens or 0
        cr = getattr(u, "cache_read_input_tokens", 0) or 0
        cw = getattr(u, "cache_creation_input_tokens", 0) or 0
        cost = _request_cost_usd(CLAUDE_MODEL, inp, out, cr, cw)
        db.record_api_usage(CLAUDE_MODEL, inp, out, cr, cw, cost)
    except Exception:
        log.warning("Не удалось записать расход API", exc_info=True)


def _response_text(resp) -> str:
    """Текст ответа. У Sonnet 5 первым блоком может идти размышление —
    берём первый текстовый блок, а не content[0]."""
    return next((b.text for b in resp.content if b.type == "text"), "").strip()


# Лимит длины ответа. Оплачиваются только реально сгенерированные токены,
# поэтому запас ничего не стоит; 2500 не хватало на длинные списки с фото
# (21.07.2026 ответ обрезался на середине JSON — бот показал сырой JSON).
CLAUDE_MAX_TOKENS = 8000


SLOW_AI_SECONDS = 40   # через столько секунд ожидания — «⏳ думаю дольше обычного»


async def _await_with_notice(coro, update, quiet=False):
    """Ждёт ответ ИИ; если он не пришёл за SLOW_AI_SECONDS, пишет человеку
    «⏳ думаю дольше обычного» (тишина 24.09.2026 выглядела как поломка —
    владелец отправил сообщение три раза). В quiet-режиме чата склада
    молчим, как и на всё остальное."""
    task = asyncio.ensure_future(coro)
    try:
        return await asyncio.wait_for(asyncio.shield(task), SLOW_AI_SECONDS)
    except asyncio.TimeoutError:
        if not quiet:
            try:
                await update.message.reply_text(
                    "⏳ Думаю дольше обычного — подождите, ответ придёт. "
                    "Повторно отправлять не нужно.")
            except Exception:
                pass
        return await task


async def ask_claude(history: list, actor, draft=False) -> str:
    resp = await _claude_create(
        model=CLAUDE_MODEL,
        max_tokens=CLAUDE_MAX_TOKENS,
        system=system_blocks(actor, draft=draft),
        messages=history,
    )
    track_usage(resp)
    return _response_text(resp)


# ---------- Разбор позиций ----------

def _product_by_text(product: dict, volume: str, src_text: str):
    """Защита от подмены товара ИИ (инцидент 11.10.2026: владелец написал
    «Альтопен 1 л», модель отдала «АЛЬТОПЕН-ФОРТЕ 1 л» — другой препарат,
    почти вдвое дороже; match_product по имени от модели этого не видит).
    Если в коротком имени товара есть слово, которого в тексте сообщения
    НЕТ («форте», «плюс»), а остальные слова есть, — ищем в прайсе товар
    только по словам из текста с той же фасовкой. Нашёлся ДРУГОЙ товар —
    возвращаем его (правка ИИ не по тексту). Иначе None (оставить как есть).
    Текста нет (фото) — проверка не делается."""
    text = (src_text or "").lower()
    if not text.strip() or product is None:
        return None
    # Сначала — ПОСТРОЧНО (инцидент 18.11.2026: в перемещении из 14 строк
    # была строка «Альтопен форте плюс 100 мл» и строка «Альтопен 1 л» —
    # модель отдала АЛЬТОПЕН-ФОРТЕ 1 л, а слово «форте» нашлось в ЧУЖОЙ
    # строке, и защита промолчала). Берём строки с этой фасовкой и хотя бы
    # одним словом товара: подтверждает хоть одна — товар верный; ни одна —
    # берём замену по первой такой строке. Таких строк нет (текст в одну
    # строку, фасовка записана иначе) — проверка по всему тексту, как раньше.
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) > 1:
        vk = prices._vol_key(volume or product["volume"])
        pwords = [w.lower() for w in prices._name_words(
            prices._base_name(product["name"])) if len(w) >= 4]
        cands = []
        for ln in lines:
            if not vk or not re.search(
                    r"(?<![0-9])" + re.escape(vk), prices._vol_key(ln)):
                continue
            lw = re.findall(r"[a-zа-яё0-9]+", ln)
            if any(tw == w or (tw[:4] == w[:4] and difflib.SequenceMatcher(
                    None, tw, w).ratio() >= 0.8) for tw in lw for w in pwords):
                cands.append(ln)
        if cands:
            alts = [_product_text_check(product, volume, ln) for ln in cands]
            if any(ok for ok, _alt in alts):
                return None
            return next((alt for _ok, alt in alts if alt is not None), None)
    return _product_text_check(product, volume, text)[1]


def _product_text_check(product: dict, volume: str, text: str):
    """(подтверждён ли товар текстом, замена | None) для куска текста."""
    text_words = re.findall(r"[a-zа-яё0-9]+", text)
    words = [w.lower() for w in prices._name_words(prices._base_name(product["name"]))]
    present, missing = [], []
    for w in words:
        if len(w) < 4:
            present.append(w)           # «la», «300», «2» — не различают товар
            continue
        # Слово текста считается «тем же» с опечаткой (≥0.8), только если
        # оно само не слово ДРУГОГО товара прайса: «альтопер» ≈ «альтопен»
        # (0.875), но Альтопер — отдельный препарат, и при ошибке модели
        # Альтопер → Альтопен-Форте защита подставляла Альтопен (ревизия
        # 18.10.2026). «Альтапен» ничьё слово — проходит как опечатка.
        ok = any(tw == w or (tw[:4] == w[:4] and difflib.SequenceMatcher(
            None, tw, w).ratio() >= 0.8 and tw not in _other_product_words(w))
            for tw in text_words)
        (present if ok else missing).append(w)
    if not missing:
        return True, None
    if not any(len(w) >= 4 for w in present):
        # Ни одного слова товара в тексте нет («Альтопер 100 мл» → модель
        # отдала АЛЬТОПЕН-ФОРТЕ): ищем по словам текста, ПОХОЖИМ на слово
        # модели (≥0.6). Инцидент 19.10.2026: «Албтопеер 100 мл» в заказе
        # из двух строк — брались ЛЮБЫЕ слова прайса из текста, и
        # «Празимектоп» из первой строки подменил вторую позицию.
        present = [tw for tw in text_words
                   if len(tw) >= 4 and any(
                       difflib.SequenceMatcher(None, tw, w).ratio() >= 0.6
                       for w in missing)]
        if not present:
            return False, None
    alt = prices.match_product(" ".join(present), volume)
    if alt is None or alt["id"] == product["id"]:
        return False, None
    return False, alt


_PRICE_WORD_RE = re.compile(
    r"(?:(?<![a-zа-яё])(?:по|цена|цене|ценой)|[x×х*])\s*"
    r"(\d{1,3}(?:[ '’]\d{3})+|\d+)(?:[.,]\d+)?"
    r"(?!\s*(?:к|кор|короб\w*|шт|штук\w*|мл|л|г|гр|кг|фл|таб|уп|доз\w*)"
    r"(?![a-zа-яё]))(?![./]\d)")


def _price_written_in_text(product: dict, volume: str, price: float,
                           src_text: str) -> bool:
    """Написал ли человек эту цену сам в строке этого товара («по 600»,
    «цена 85», «× 600»). Строка товара — как в _product_by_text: с его
    фасовкой и словом названия; текст в одну строку — он весь. Число после
    «по» с единицей («по 2 к», «по 10 мл») или датой — не цена."""
    text = (src_text or "").lower()
    if not text.strip() or product is None or not price:
        return False
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) > 1:
        vk = prices._vol_key(volume or product["volume"])
        pwords = [w.lower() for w in prices._name_words(
            prices._base_name(product["name"])) if len(w) >= 4]
        mine = []
        for ln in lines:
            if not vk or not re.search(
                    r"(?<![0-9])" + re.escape(vk), prices._vol_key(ln)):
                continue
            lw = re.findall(r"[a-zа-яё0-9]+", ln)
            if any(tw == w or (tw[:4] == w[:4] and difflib.SequenceMatcher(
                    None, tw, w).ratio() >= 0.8) for tw in lw for w in pwords):
                mine.append(ln)
        lines = mine
    for ln in lines:
        for m in _PRICE_WORD_RE.finditer(ln):
            try:
                if int(re.sub(r"\D", "", m.group(1))) == int(round(price)):
                    return True
            except ValueError:
                pass
    return False


_PRODUCT_WORDS_CACHE = {}


def _other_product_words(w: str) -> set:
    """Слова (≥4 букв) коротких имён прайса, кроме самого w."""
    if not _PRODUCT_WORDS_CACHE:
        words = set()
        for pr in prices.PRICE_LIST_DATA:
            for x in prices._name_words(prices._base_name(pr["name"]).lower()):
                if len(x) >= 4:
                    words.add(x)
        _PRODUCT_WORDS_CACHE["all"] = words
    return _PRODUCT_WORDS_CACHE["all"] - {w}


def parse_items(raw_items: list, src_text: str = ""):
    """Проверяет позиции от Claude и сопоставляет их с прайсом.

    src_text — текст сообщения человека (для защиты от подмены товара
    моделью, см. _product_by_text). Возвращает (items, warnings) или
    бросает ValueError с текстом для пользователя.
    """
    items, warnings, unknown = [], [], []
    for it in raw_items:
        if not isinstance(it, dict):
            raise ValueError("Не разобрал список позиций — напишите товары "
                             "построчно: «Товар фасовка — количество».")
        name = str(it.get("name") or "").strip()
        volume = str(it.get("volume") or "").strip()
        try:
            qty = int(float(it.get("qty")))
            price = float(it.get("price"))
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"Не понял количество или цену у позиции «{name}».")
        if qty <= 0 or qty > 10 ** 6 or price < 0 or not _money_ok(price):
            raise ValueError(f"Странное количество/цена у позиции «{name}» — проверьте сообщение.")
        box_qty = it.get("box_qty")
        try:
            box_qty = int(box_qty) if box_qty else None
        except (TypeError, ValueError):
            box_qty = None
        product = prices.match_product(name, volume)
        # Модель выдумала товар, которого в прайсе НЕТ («Альтопен 500 мл» →
        # «АЛЬТОПЕН-ФОРТЕ 500 мл», 16.12.2026): ищем по строке сообщения
        # так же, как при подмене существующего товара.
        alt = _product_by_text(
            product or {"id": None, "name": name, "volume": volume},
            volume, src_text)
        # Цена, которую человек сам написал в строке товара («по 600»,
        # «цена 85»), главнее спеццены клиента (15.12.2026: Рознице со
        # спецценой 610 строка «по 600» прошла по 610 — промпт накладной
        # не просил price_explicit). Модель должна ставить флаг сама;
        # это страховка по тексту.
        if not it.get("price_explicit") and _price_written_in_text(
                alt or product, volume, price, src_text):
            it = {**it, "price_explicit": True}
        if alt is not None:
            shown = (f"{product['name']} {product['volume']}" if product
                     else f"{name} {volume}".strip())
            warnings.append(
                f"«{shown}» в сообщении не "
                f"написан — взят «{alt['name']} {alt['volume']}» по тексту; "
                f"проверьте")
            log.warning("Подмена товара ИИ: %s -> %s (текст: %r)",
                        shown, alt["name"], src_text[:80])
            if not it.get("price_explicit") and alt["price"] is not None:
                price = float(alt["price"])
            name, product = alt["name"], alt
        if product is None:
            # Операцию с нераспознанным товаром не создаём вовсе (решение
            # владельца 16.12.2026): раньше было лишь предупреждение «остаток
            # не изменится», и товар уезжал, оставаясь в учёте (№1596).
            unknown.append(f"{name} {volume}".strip())
            continue
        if difflib.SequenceMatcher(
                None, prices._base_name(name),
                prices._base_name(product["name"])).ratio() < 0.75:
            # Нечёткий подбор ушёл далеко от написанного — показать, ЧТО
            # именно спишется (ревизия 27.08.2026: подмена товара была
            # невидима на карточке подтверждения).
            warnings.append(f"«{name}» принят как «{product['name']} "
                            f"{product['volume']}» — проверьте")
        items.append({
            "name": name, "volume": volume, "qty": qty, "price": price,
            "box_qty": box_qty, "product_id": product["id"] if product else None,
            "price_explicit": bool(it.get("price_explicit")),
        })
    if unknown:
        many = len(unknown) > 1
        raise ValueError(
            ("Товары не найдены" if many else "Товар не найден") + " в прайсе: "
            + ", ".join(f"«{u}»" for u in unknown)
            + ". Операция НЕ создана — иначе остаток по "
            + ("ним" if many else "нему")
            + " не изменился бы. Напишите название как в прайсе (/price) "
              "и отправьте сообщение заново.")
    if not items:
        raise ValueError("Не распознал ни одной позиции.")
    return items, warnings


# ---------- «6 — это коробок или штук?» (11.09.2026, просьба владельца) ----------
# Инцидент: «Албенивер 500 мл - 6 (01/29)» — единица не написана, модель
# приняла 6 ШТУК, а сотрудник имел в виду 6 коробок (120 шт). Для товара,
# который ходит коробками, бот теперь переспрашивает кнопками ДО карточки
# подтверждения. Проверка бесплатная: числа-количества ищутся в тексте
# самого сообщения, не через ИИ.

UNIT_CHECK_ACTIONS = ("invoice", "amend_invoice", "replace_invoice",
                      "transfer", "return", "writeoff")

# Число и слово сразу за ним («6 к», «35 шт», «500 мл», «6 (01/29)» → «6», «»).
# Числа, приклеенные к точке/дроби/апострофу/двоеточию — сроки (06/29,
# 12.2027), суммы (13'550), время — не количества.
_QTY_TOKEN_RE = re.compile(
    r"(?<!\d)(?<!\d[.,/:'’])(?<![+])(\d+)(?!\d)(?![.,/:'’]\d)\s*([a-zа-яё%]*)",
    re.IGNORECASE)
_VOL_UNITS = ("мл", "л", "г", "гр", "кг", "мг", "мкг", "таб", "табл", "%",
              "ml", "l", "g", "kg", "mg", "мл.", "литр", "литра", "литров",
              "грамм", "грам", "кило")
_PIECE_UNIT_PREFIXES = ("шт", "фл", "бут", "амп", "банк", "пак",
                        "шприц", "доз", "ед", "pc", "пуз")
# Пачка внутри коробки (шприцы Цефти DC / Цефном LC: коробка 288 = 12 пачек
# по 24). У товаров без пачек «пач»/«уп» считаются штуками, как раньше.
_PACK_UNIT_PREFIXES = ("пач", "уп", "pack")
_BOX_UNIT_PREFIXES = ("кор", "короб", "кароб", "box", "ящ")
_MONEY_WORDS = ("приход", "оплата", "оплатил", "оплатила", "заплатил",
                "заплатила", "долг", "сдал", "сдала", "сом", "сомов", "по",
                "цена", "скидка", "аванс", "наличными", "нал", "тел",
                "телефон", "курс", "за", "минус", "плюс", "№", "n")


def _qty_tokens(text: str):
    """Числа-количества в тексте по группам: голые (без единицы), штуки,
    коробки, пачки. Возвращает четыре словаря число → сколько раз
    встретилось."""
    bare, pieces, boxes, packs = {}, {}, {}, {}
    low = str(text or "").lower()
    for m in _QTY_TOKEN_RE.finditer(low):
        num, unit = m.group(1), m.group(2)
        if len(num) >= 5:
            continue                      # телефон, сумма — не количество
        n = int(num)
        before = low[max(0, m.start() - 40):m.start()].rstrip()
        prev = re.split(r"[\s,;:()\-—–]+", before)[-1] if before else ""
        if prev in _MONEY_WORDS or unit in ("сом", "с", "сома", "сомов"):
            continue
        if unit in _VOL_UNITS or unit == "%":
            continue
        if unit == "к" or unit.startswith(_BOX_UNIT_PREFIXES):
            boxes[n] = boxes.get(n, 0) + 1
        elif unit and unit.startswith(_PACK_UNIT_PREFIXES):
            packs[n] = packs.get(n, 0) + 1
        elif unit and unit.startswith(_PIECE_UNIT_PREFIXES):
            pieces[n] = pieces.get(n, 0) + 1
        else:
            bare[n] = bare.get(n, 0) + 1
    return bare, pieces, boxes, packs


def _unit_questions(data: dict) -> list:
    """Позиции, у которых количество написано БЕЗ единицы («6»), а товар
    ходит коробками (box > 1 в прайсе) — по ним надо переспросить.

    Смотрим только на последнее сообщение человека (в личке _src_text —
    склейка трёх реплик, там числа из прошлых операций); если в нём
    количеств нет вовсе (позиции были в предыдущей реплике) — по склейке.
    Каждое число текста «расходуется» одной позицией: «Празимектоп 500 мл
    6 к, Албенивер 500 мл 6» — первая забирает «6 к», вторая — голую «6».
    Возвращает [{"i": индекс, "n": число из текста, "box": шт в коробке,
    "name", "volume"}].
    """
    items = data.get("items") or []
    texts = [str(data.get("_last_text") or "")]
    src = str(data.get("_src_text") or "")
    if src and src != texts[0]:
        texts.append(src)
    for text in texts:
        if not text.strip():
            continue
        bare, pieces, boxes, packs = _qty_tokens(text)
        # У товаров без пачек «2 пач» — это штуки (как раньше); пачечные
        # товары берут свои числа из packs (см. ниже).
        pieces_plain = dict(pieces)
        for k, v in packs.items():
            pieces_plain[k] = pieces_plain.get(k, 0) + v
        out, found = [], False
        for i, it in enumerate(items):
            if not isinstance(it, dict):
                continue
            try:
                qty = int(float(it.get("qty")))
            except (TypeError, ValueError, OverflowError):
                continue
            try:
                bq = int(it.get("box_qty") or 0)
            except (TypeError, ValueError, OverflowError):
                bq = 0
            product = prices.match_product(str(it.get("name") or ""),
                                           str(it.get("volume") or ""))
            try:
                box = int(product["box"]) if product else 0
            except (TypeError, ValueError, KeyError):
                box = 0
            pack = prices.pack_size(product["id"]) if product else None
            pcs = pieces if pack else pieces_plain
            n = bq if bq > 0 else qty
            ask = forced = False
            if bq > 0 and boxes.get(n, 0) > 0:
                boxes[n] -= 1
                found = True                  # «6 к» → коробки, всё честно
                if pack:
                    # Страховка (25.09.2026): у шприцев «к» раньше значило
                    # малую пачку — переспрашиваем всегда, даже при явном «к».
                    ask = forced = True
            elif pack and qty % pack == 0 and packs.get(qty // pack, 0) > 0:
                packs[qty // pack] -= 1
                found = True                  # «2 пач» → 48 шт, модель поняла
            elif bq == 0 and pcs.get(n, 0) > 0:
                pcs[n] -= 1
                found = True                  # «6 шт» — штуки, вопросов нет
            elif bare.get(n, 0) > 0:
                bare[n] -= 1
                found, ask = True, True       # голое число
            elif bq == 0 and boxes.get(n, 0) > 0:
                boxes[n] -= 1                 # в тексте «6 к», модель дала 6 шт
                found, ask = True, True
            elif pack and packs.get(n, 0) > 0:
                packs[n] -= 1                 # «2 пач», модель дала 2 шт
                found, ask = True, True
            small = bool(pack and bq == 0 and 0 < qty < pack)
            if ask and box > 1 and n > 0:
                out.append({"i": i, "n": n, "box": box, "pack": pack,
                            "forced": forced, "small": small,
                            "name": str(it.get("name") or ""),
                            "volume": str(it.get("volume") or "")})
        if found:
            return out + _small_pack_questions(items, out, texts)
    return _small_pack_questions(items, [], texts)


def _small_pack_questions(items: list, asked: list, texts: list) -> list:
    """Шприцы (товары с пачками) меньше пачки — переспросить всегда, даже
    если написано «1 шт» (просьба владельца 24.12.2026: Данияр пробил
    Чакееву 1 шт Цефти DC вместо пачки 24, накладная №2063). Исключение —
    список из сканов QR: там «1 шт» значит один отсканированный шприц."""
    # Список сканов узнаём по метке QR_SCAN_MARK, которую в историю ставит
    # код (_qr_reseed), а не по слову «серия» (проверка 25.12.2026: слово
    # «серия» из прошлой реплики — в личке _src_text склеивает три
    # сообщения — глушило переспрос у двух следующих накладных, и его можно
    # было просто дописать в текст). Количество, написанное самим человеком
    # в последнем сообщении, переспрашивается и при живом списке сканов.
    last = texts[0] if texts else ""
    if QR_SCAN_MARK in last:
        return []
    if len(texts) > 1 and QR_SCAN_MARK in texts[1] \
            and not any(_qty_tokens(last)):
        return []
    done = {q["i"] for q in asked}
    out = []
    for i, it in enumerate(items):
        if i in done or not isinstance(it, dict):
            continue
        try:
            qty = int(float(it.get("qty")))
            bq = int(it.get("box_qty") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        product = prices.match_product(str(it.get("name") or ""),
                                       str(it.get("volume") or ""))
        pack = prices.pack_size(product["id"]) if product else None
        if not pack or bq > 0 or not (0 < qty < pack):
            continue
        try:
            box = int(product["box"])
        except (TypeError, ValueError, KeyError):
            box = 0
        if box <= 1:
            continue
        out.append({"i": i, "n": qty, "box": box, "pack": pack,
                    "forced": False, "small": True,
                    "name": str(it.get("name") or ""),
                    "volume": str(it.get("volume") or "")})
    return out


def _unit_question(p: dict):
    """Текст и кнопки вопроса «коробок или штук?» по текущей позиции заявки."""
    qs, pos = p["qs"], int(p.get("pos", 0))
    qi = qs[pos]
    product = prices.match_product(qi["name"], qi["volume"])
    title = (f"{prices._base_name(product['name']).upper()} {product['volume']}"
             if product else f"{qi['name']} {qi['volume']}")
    n, box, pack = qi["n"], qi["box"], qi.get("pack")
    head = "❓ Уточните количество"
    if len(qs) > 1:
        head += f" ({pos + 1} из {len(qs)})"
    token = p["_token"]
    # Номер вопроса в кнопке: двойное касание на первом вопросе иначе
    # отвечало и за второй (аудит 14.09.2026).
    if pack:
        text = (f"{head}:\n<b>{esc(title)} — {n}</b>\n"
                f"Это коробок, пачек или штук? Большая коробка {box} шт "
                f"({box // pack} пачек), пачка {pack} шт: "
                f"{n} кор = {n * box} шт, {n} пач = {n * pack} шт.")
        if qi.get("forced"):
            text += ("\n⚠️ Написано «к»: у шприцев коробка теперь БОЛЬШАЯ "
                     "(288 шт). Если имели в виду малую — выберите «пачек».")
        elif qi.get("small"):
            text += (f"\n⚠️ Шприцы продаются пачками по {pack} шт. "
                     f"Точно {n} шт, не {n} пач?")
        kb = [[InlineKeyboardButton(f"📦 {n} коробок ({n * box} шт)",
                                    callback_data=f"pu:{token}:b:{pos}")],
              [InlineKeyboardButton(f"📦 {n} пачек ({n * pack} шт)",
                                    callback_data=f"pu:{token}:k:{pos}"),
               InlineKeyboardButton(f"🔢 {n} штук",
                                    callback_data=f"pu:{token}:p:{pos}")]]
    else:
        text = (f"{head}:\n<b>{esc(title)} — {n}</b>\n"
                f"Это коробок или штук? В коробке {box} шт: "
                f"{n} кор = {n * box} шт.")
        kb = [[InlineKeyboardButton(f"📦 {n} коробок ({n * box} шт)",
                                    callback_data=f"pu:{token}:b:{pos}"),
               InlineKeyboardButton(f"🔢 {n} штук",
                                    callback_data=f"pu:{token}:p:{pos}")]]
    left = len(qs) - pos
    if left > 1:
        kb.append([InlineKeyboardButton(f"📦 Все {left} — коробками",
                                        callback_data=f"pu:{token}:B:{pos}"),
                   InlineKeyboardButton("🔢 Все — штуками",
                                        callback_data=f"pu:{token}:P:{pos}")])
    kb.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
    return text, InlineKeyboardMarkup(kb)


async def _ask_units(update, actor, data: dict, qs: list, draft: bool):
    payload = {"kind": "pick_unit", "user_id": actor["id"],
               "chat_id": update.effective_chat.id,
               "action_data": data, "draft": draft, "qs": qs, "pos": 0}
    token = new_pending(payload)
    payload["_token"] = token
    _persist_pending(token)
    text, kb = _unit_question(payload)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb)


def _apply_unit_choice(items: list, qi: dict, choice: str):
    """choice: "b" — коробки, "k" — пачки (только у товаров с пачками),
    "p" — штуки."""
    it = items[qi["i"]]
    if choice == "k" and not qi.get("pack"):
        choice = "p"
    if choice == "b":
        it["qty"] = qi["n"] * qi["box"]
        it["box_qty"] = qi["n"]
    elif choice == "k":
        it["qty"] = qi["n"] * qi["pack"]
        it["box_qty"] = None
    else:
        it["qty"] = qi["n"]
        it["box_qty"] = None
    qi["as_box"] = choice == "b"
    qi["unit"] = choice


def box_prefix(it) -> str:
    """«N кор / » перед количеством позиции — только для целых коробок."""
    boxes = prices.whole_boxes(it.get("product_id"), it.get("qty"))
    if boxes:
        return f"{boxes} кор / "
    packs = prices.whole_packs(it.get("product_id"), it.get("qty"))
    return f"{packs} пач / " if packs else ""


def box_lines(items) -> list:
    """Строка «сколько это коробок» для карточки подтверждения в чате.

    Просьба владельца 16.08.2026: итог по коробкам виден не только в PDF,
    но и при подтверждении операции — до нажатия «Провести».
    """
    note = box_note_text(items)
    return ["", f"📦 {esc(note)}"] if note else []


def box_breakdown(items):
    """Сколько это коробок и штук (просьба владельца 16.08.2026).

    По каждой позиции количество раскладывается по вместимости коробки из
    прайса (поле box): целые коробки складываются, остаток идёт «россыпью».
    «Места» — сколько коробок займёт при погрузке, неполная коробка тоже
    место. Товар вне прайса (product_id пуст) считается только в штуках.
    Возвращает (коробки, россыпь, всего_штук, места, пачки). Пачки — только
    у товаров с пачками внутри коробки (шприцы, prices.PACKS): остаток от
    целых коробок раскладывается на пачки, россыпь — что меньше пачки.
    """
    boxes = loose = total = places = packs = 0
    for it in items:
        try:
            qty = int(it.get("qty") or 0)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        total += qty
        product = prices.BY_ID.get(it.get("product_id")) if it.get("product_id") else None
        try:
            per_box = int(product["box"]) if product else 0
        except (TypeError, ValueError, KeyError):
            per_box = 0
        if per_box <= 0:
            loose += qty
            continue
        boxes += qty // per_box
        rest = qty % per_box
        pack = prices.pack_size(it.get("product_id"))
        if pack and rest:
            packs += rest // pack
            places += rest // pack
            rest = rest % pack
        loose += rest
        places += qty // per_box + (1 if rest else 0)
    return boxes, loose, total, places, packs


def box_note_text(items, with_total=True, prefix="Всего: ") -> str:
    """Строка «сколько это коробок» для накладной и прихода/перемещения."""
    boxes, loose, total, places, packs = box_breakdown(items)
    if total <= 0:
        return ""
    parts_ = []
    if boxes:
        parts_.append(f"{fmt_num(boxes)} кор.")
    if packs:
        parts_.append(f"{fmt_num(packs)} пач.")
    if loose:
        parts_.append(f"{fmt_num(loose)} шт россыпью")
    if boxes or packs:
        text = prefix + " + ".join(parts_)
        if with_total:
            text += f" ({fmt_num(total)} шт)"
    else:
        # Целых коробок нет — общее число штук уже названо, не повторяем
        text = f"{prefix}{fmt_num(total)} шт россыпью"
    if places > 1 and places != boxes:
        # Полные коробки + неполные: сколько мест реально поедет в машине
        text += f" · мест примерно {fmt_num(places)}"
    return text


def resolve_warehouse(actor, wh_name: str):
    """Склад для операции: указанный (с проверкой доступа) или собственный.

    Возвращает (warehouse_row, error_text)."""
    if wh_name:
        wh = db.warehouse_by_name(wh_name)
        if wh is None:
            return None, f"Склад «{esc(wh_name)}» не найден. Доступные: " + \
                ", ".join(f"«{esc(w['name'])}»" for w in db.operable_warehouses(actor))
        if not db.can_use_warehouse(actor, wh["id"]):
            if db.can_view_warehouse(actor, wh["id"]):
                return None, (f"👁 У вас доступ к складу «{esc(wh['name'])}» только "
                              "на ПРОСМОТР — операции проводит команда склада "
                              "(или админ).")
            return None, f"⛔ У вас нет доступа к складу «{esc(wh['name'])}»."
        return wh, None
    own = db.warehouse_of(actor["id"])
    if own is None:
        return None, "У вас нет собственного склада — обратитесь к администратору."
    return own, None


# ---------- Накладная ----------

def apply_client_prices(p):
    """Подставляет спеццены клиента в позиции накладной (после выбора клиента)."""
    if not p.get("client_id"):
        return
    special = db.client_prices_map(p["client_id"])
    if not special:
        return
    for it in p["items"]:
        pid = it.get("product_id")
        # Явно названную сотрудником цену не трогаем
        if pid in special and not it.get("price_explicit"):
            it["price"] = special[pid]
            it["special"] = True


def apply_return_prices(p):
    """Возврат — по цене ПРОДАЖИ (25.09.2026, «делай» владельца): цена
    берётся из последней накладной этого клиента по товару на складе
    заявки; продаж в журнале нет — спеццена клиента, иначе прайс. Иначе
    клиент со спеццены 120 возвращал бы по прайсу 140 — минус 20 сом на
    штуку владельцу. Явно названную цену не трогаем."""
    apply_client_prices(p)
    pids = [it["product_id"] for it in p["items"] if it.get("product_id")]
    if not pids or not p.get("client_id"):
        return
    last = {}
    for op, it in db.product_sales(pids, {p["wh_id"]}, {p["client_id"]}):
        pid = it.get("product_id")
        if op["type"] == "invoice" and pid not in last:
            try:
                last[pid] = float(it.get("price"))
            except (TypeError, ValueError):
                continue
    for it in p["items"]:
        pid = it.get("product_id")
        if pid in last and not it.get("price_explicit"):
            it["price"] = last[pid]
            it["special"] = False
            it["sold_price"] = True


def insufficient_stock(wh_id: int, items, extra_available: dict | None = None):
    """Каких позиций не хватает на складе: [(name, volume, есть, нужно)].
    extra_available — количества, которые вернутся на склад перед проведением
    (например, при замене накладной)."""
    need = {}
    for it in items:
        pid = it.get("product_id")
        if pid:
            need[pid] = need.get(pid, 0) + it["qty"]
    lack = []
    for pid, qty in need.items():
        have = db.stock_qty(wh_id, pid) + (extra_available or {}).get(pid, 0)
        if have < qty:
            p = prices.BY_ID.get(pid)
            lack.append((p["name"] if p else f"товар №{pid}",
                         p["volume"] if p else "", have, qty))
    return lack


def lack_message(lack) -> str:
    lines = ["⛔ Не хватает товара на складе — накладная НЕ проведена:"]
    for name, volume, have, qty in lack:
        lines.append(f"• {esc(name)} {esc(volume)}: на складе {have} шт, "
                     f"в накладной {qty} шт")
    lines.append("Уменьшите количество или пополните склад. "
                 "Черновик выписать можно всегда.")
    return "\n".join(lines)


def invoice_summary(p) -> str:
    lines = ["📋 <b>Проверьте накладную</b>", f"🏬 Склад: <b>{esc(p['wh_name'])}</b>"]
    if p["client_id"]:
        c = db.client_get(p["client_id"])
        old_debt = c["debt"]
        lines.append(f"👤 Клиент: <b>{esc(c['name'])}</b> (текущий долг: {money(old_debt)})")
    else:
        old_debt = p["parsed_debt"]
        extra = f", начальный долг {money(old_debt)}" if old_debt else ""
        lines.append(f"👤 Клиент: <b>{esc(p['client_name'])}</b> — 🆕 новый{extra}")
    if p.get("ship_date"):
        lines.append(f"🚚 Отгружено: <b>{ship_date_text(p['ship_date'])}</b> "
                     f"(в отчётах — этим днём)")
    lines.append("")
    total = 0
    for i, it in enumerate(p["items"], 1):
        sub = it["qty"] * it["price"]
        total += sub
        box = box_prefix(it)
        special = " 💲спеццена" if it.get("special") else ""
        lines.append(f"{i}. {esc(short_name(it['name']))} {esc(it['volume'])} — {box}{it['qty']} шт × "
                     f"{fmt_num(it['price'])}{special} = <b>{money(sub)}</b>")
    lines.append("")
    lines.append(f"🧾 Сумма накладной: <b>{money(total)}</b>")
    if old_debt:
        lines.append(f"📌 Старый долг: {money(old_debt)}")
    if p["payment"]:
        lines.append(f"💵 Приход: {money(p['payment'])}")
    new_debt = old_debt + total - p["payment"]
    if new_debt <= 0 and p["payment"]:
        lines.append("🎉 Долг будет полностью погашен")
        if new_debt < 0:
            lines.append(f"(переплата {money(-new_debt)})")
    else:
        lines.append(f"📊 Итог долг: <b>{money(new_debt)}</b>")

    warns = list(p["warnings"])
    for it in p["items"]:
        if not it.get("price"):
            warns.append(f"{it['name']} {it['volume']}: ЦЕНА 0 — товар спишется "
                         f"без долга; проверьте цену")
        if it.get("product_id"):
            have = db.stock_qty(p["wh_id"], it["product_id"])
            if have < it["qty"]:
                warns.append(f"{it['name']} {it['volume']}: на складе {have} шт, в накладной {it['qty']} шт")
    if warns:
        lines.append("")
        for w in warns:
            lines.append(f"⚠️ {esc(w)}")
    lines += box_lines(p["items"])
    lines.append("")
    lines.append("Провести накладную?")
    return "\n".join(lines)


def _debt_suffix(new_debt: float) -> str:
    """Хвост сводки операции: долг клиента после неё — виден сразу в ленте,
    уведомлении админу и /log (просьба владельца 08.08.2026)."""
    if new_debt >= 0.5:
        return f", долг: {fmt_num(new_debt)} сом"
    if new_debt <= -0.5:
        return f", переплата: {fmt_num(-new_debt)} сом"
    return ", долг погашен"   # копеечный хвост от дробной цены — погашен


def commit_invoice(p, replace_op_id=None):
    """Проводит накладную: клиент, остатки, долг, журнал. Возвращает детали для PDF.

    replace_op_id — замена накладной (amend): сторно старой и проведение новой
    идут одной транзакцией в базе, чтобы сбой между ними не оставил учёт
    со снятой накладной без замены."""
    total = sum(it["qty"] * it["price"] for it in p["items"])
    cid = p["client_id"]
    create = None
    debt_delta = total - p["payment"]
    if cid is None:
        # Клиент создаётся с долгом 0, а стартовый долг входит в дельту
        # операции: тогда /undo снимает и его, и долг восстановим из журнала.
        create = (p["wh_id"], p["client_name"], 0, p.get("phone"))
        debt_delta += p["parsed_debt"]
        old_debt = p["parsed_debt"]
        client_label = p["client_name"]
    else:
        c = db.client_get(cid)
        if c is None:
            # Клиента могли удалить, пока заявка ждала кнопки (/resetwh)
            raise ValueError("клиент не найден — возможно, справочник "
                             "сбрасывали; отправьте накладную заново")
        old_debt = c["debt"]
        client_label = c["name"]
        if p.get("phone"):
            db.client_set_phone(cid, p["phone"])
        if replace_op_id:
            # Долг «до» для PDF/подписей — БЕЗ заменяемой накладной: её
            # сторно происходит внутри replace_operation, а c["debt"] здесь
            # ещё содержит старую накладную. Иначе итог на бумаге завышен
            # на её сумму (жалоба владельца 22.07.2026), хотя база верна.
            old = db.get_operation(replace_op_id)
            if old:
                try:
                    odata = json.loads(old["data"])
                    old_part = (float(odata.get("total") or 0)
                                - float(odata.get("payment") or 0))
                    for ocid, d in odata.get("debt_deltas", []):
                        if ocid == cid:
                            # Дельта старой накладной могла включать стартовый
                            # долг нового клиента (сверх «товар − оплата») —
                            # сторно снимет её целиком, поэтому остаток
                            # переносим в новую операцию, иначе стартовый долг
                            # молча пропадал при замене (найдено 02.08.2026).
                            old_debt -= old_part
                            debt_delta += d - old_part
                except (ValueError, TypeError):
                    pass
    # Дельты агрегируются по товару: план партий применяется один раз на
    # товар, и товар двумя строками (две партии) списывается правильно.
    qty_by_pid = {}
    for it in p["items"]:
        if it.get("product_id"):
            qty_by_pid[it["product_id"]] = (qty_by_pid.get(it["product_id"], 0)
                                            + it["qty"])
    stock_deltas = [(p["wh_id"], pid, -q) for pid, q in qty_by_pid.items()]
    summary = f"Накладная: {client_label} — {fmt_num(total)} сом (склад {p['wh_name']})"
    if p["payment"]:
        summary += f", приход {fmt_num(p['payment'])} сом"
    summary += _debt_suffix(old_debt + total - p["payment"])
    extra = {
        "items": [{**{k: it[k] for k in ("name", "volume", "qty", "price",
                                         "box_qty")},
                   "product_id": it.get("product_id")} for it in p["items"]],
        "total": total, "payment": p["payment"], "old_debt": old_debt,
    }
    if p.get("ship_date"):
        extra["ship_date"] = p["ship_date"]
    if replace_op_id:
        # Метка «эта накладная заменяет №N» — по ней /quality отличает
        # переделку (сторно + новая) от настоящей отмены (30.08.2026).
        extra["replaces"] = replace_op_id
    # Выбор партий продавцом (кнопки «какую партию продать?»): пустой выбор
    # или его отсутствие = «сначала старые» (FEFO внутри _apply_batches).
    batch_plan = {}
    for i, it in enumerate(p["items"]):
        rows = _choice_rows((p.get("batch_choices") or {}).get(str(i)), it["qty"])
        if rows and it.get("product_id"):
            batch_plan.setdefault((p["wh_id"], it["product_id"]), []).extend(rows)
    if replace_op_id:
        op_id, _ = db.replace_operation(
            replace_op_id, p.get("op_user_id") or p["user_id"], "invoice",
            p["wh_id"], cid, summary, stock_deltas, [(cid, debt_delta)], extra,
            batch_plan=batch_plan or None,
        )
    else:
        op_id, _ = db.commit_operation(
            p["user_id"], "invoice", p["wh_id"], cid, summary,
            stock_deltas, [(cid, debt_delta)], extra, create_client=create,
            batch_plan=batch_plan or None,
        )
    return op_id, client_label, old_debt, total, summary


async def send_invoice_pdf(context, chat_id, client_label, p, old_debt, total,
                           draft=False, caption=None, op_id=None):
    pdf = generate_pdf_invoice(
        client_label, p["items"], total,
        prev_debt=old_debt, payment=p["payment"], is_payment=p["payment"] > 0,
        warehouse_name=p["wh_name"], draft=draft, watermark=DRAFT_WATERMARK,
        doc_number=op_id,  # у черновика номера нет — он не операция журнала
        box_note=box_note_text(p["items"]),
        ship_date=ship_date_text(p.get("ship_date")),
    )
    date_str = datetime.now(BISHKEK).strftime("%d%m%Y")
    marked = draft and DRAFT_WATERMARK
    prefix = "черновик" if marked else "накладная"
    filename = f"{prefix}_{safe_filename(client_label)}_{date_str}.pdf"
    if caption is None:
        caption = ("📝 Черновик — не проведено, остатки и долги не изменены"
                   if draft else f"📄 Накладная для {client_label}")
        parse_mode = None
    else:
        parse_mode = "HTML"  # подпись ленты приходит уже с разметкой
    await context.bot.send_document(
        chat_id=chat_id, document=InputFile(pdf, filename=filename),
        caption=caption, parse_mode=parse_mode,
    )


async def _route_invoice_admin(message, context, p, requester,
                               token=None, editor=None):
    """Карточка накладной уходит админу (склад «/invadmin» — накладные
    выписывает только он): кнопки «Провести/Отклонить» у админа,
    сотруднику — «ждите подтверждения». editor — способ ответить
    сотруднику вместо message.reply_text (edit_message_text у кнопок)."""
    p["approver_id"] = ADMIN_ID
    p["requester_name"] = requester["name"]
    if token is None:
        token = new_pending(p, ttl=APPROVAL_TTL)
    else:
        p["ttl"] = APPROVAL_TTL
        _persist_pending(token)   # выбранный кнопкой клиент и срок — в базу
    note = (f"📨 Накладная по складу «{esc(p['wh_name'])}» отправлена "
            "админу на подтверждение — накладные этого склада выписывает "
            "только он. Я сообщу результат.")
    try:
        await context.bot.send_message(
            ADMIN_ID,
            f"🔔 <b>{esc(requester['name'])}</b> хочет выписать накладную "
            f"по складу «{esc(p['wh_name'])}» — накладные этого склада "
            f"выписываете только вы.\n\n" + invoice_summary(p),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Провести", callback_data=f"ok:{token}"),
                InlineKeyboardButton("❌ Отклонить", callback_data=f"no:{token}"),
            ]]))
    except Exception:
        log.exception("Не удалось отправить накладную админу")
        PENDING.pop(token, None)
        note = "⚠️ Не удалось отправить админу. Попробуйте позже."
    if editor is not None:
        await editor(note)
    else:
        await message.reply_text(note, parse_mode="HTML")


def _client_btn(actor, wh_id, c) -> str:
    """Подпись кнопки «Возможно, вы имели в виду». Долг показываем только
    тем, кому долги этого склада видны (/hidedebts, /showdebt) — ревизия
    06.09.2026: по частям имён кнопки выдавали долги чужих клиентов."""
    if _debts_hidden_from(actor, wh_id) and c["id"] not in open_debt_client_ids():
        return f"👤 {c['name']}"
    return f"👤 {c['name']} (долг {fmt_num(c['debt'])})"


async def start_invoice(update, context, actor, data, draft=False):
    wh, err = resolve_warehouse(actor, str(data.get("warehouse") or "").strip())
    if err:
        await update.message.reply_text(err, parse_mode="HTML")
        return
    client_name = str(data.get("client") or "").strip()
    if not client_name:
        await update.message.reply_text("Не понял имя клиента — напишите ещё раз, имя обязательно.")
        return
    # Модель могла подменить имя клиента на созвучное из списка известных
    # (16.08.2026: «Ден Каракол» → чужой клиент на другом складе). Если имени
    # нет в самом сообщении — верим тексту человека, а не правке модели.
    guess = db.client_exact(wh["id"], client_name)
    if guess and not _name_traceable(str(data.get("_src_text") or ""), guess["name"]):
        hint = _text_name_hint(str(data.get("_src_text") or ""))
        alt, alt_wh = _client_by_text(actor, hint)
        if alt and alt["id"] == guess["id"]:
            pass                       # это тот же клиент — работаем как обычно
        elif alt and _name_covered(hint, alt["name"]):
            log.warning("Накладная: имя «%s» заменено моделью на «%s» — "
                        "беру клиента из текста", hint, guess["name"])
            client_name, wh = alt["name"], alt_wh
        else:
            # Клиент админа в чате склада — там бот молчит всегда (вариант 3А:
            # сообщение сотрудника про такого клиента = сборочный лист).
            if (update.effective_chat is not None
                    and update.effective_chat.type != "private"
                    and guess["id"] in admin_only_client_ids()
                    and not is_admin(actor)):
                return
            await update.message.reply_text(
                _client_mismatch_msg(hint, guess["name"], wh["name"], "накладную"),
                parse_mode="HTML")
            return
    if not draft and not wh["full_mode"]:
        # Склад в режиме черновиков (/fullmode выкл): накладная автоматически
        # становится черновиком. Раньше это зависело ещё и от глобального
        # TRANSITION_MODE — после завершения переходного периода (14.08.2026)
        # режим определяет только сам склад, иначе «/fullmode выкл» молча
        # проводил бы всё по-настоящему.
        draft = True
    try:
        items, warnings = parse_items(data.get("items") or [],
                                       src_text=str(data.get("_src_text") or ""))
    except ValueError as e:
        await update.message.reply_text(f"⚠️ {e}")
        _note_outcome(update, f"операция НЕ создана — {str(e)[:160]}")
        return
    payment = float(data.get("payment") or 0)
    parsed_debt = float(data.get("debt") or 0)
    if not _money_ok(payment) or not _money_ok(parsed_debt):
        await update.message.reply_text("⚠️ Не понял сумму оплаты или долга — проверьте сообщение.")
        _note_outcome(update, "операция НЕ создана — непонятная сумма оплаты/долга")
        return
    phone = str(data.get("phone") or "").strip() or None

    if draft:
        c = db.client_exact(wh["id"], client_name)
        old_debt = c["debt"] if c else parsed_debt
        if c and _debts_hidden_from(actor, wh["id"]) \
                and c["id"] not in open_debt_client_ids():
            # Ревизия 06.09.2026: черновик сотрудника по скрытому складу
            # показывал «Старый долг» клиента (обход /hidedebts).
            old_debt = 0
        if c and not (not is_admin(actor) and c["id"] in admin_only_client_ids()):
            # Спеццены клиентов админа (/myclients — индивидуальные скидки)
            # сотруднику в черновик не подставляем.
            apply_client_prices({"client_id": c["id"], "items": items})
        total = sum(it["qty"] * it["price"] for it in items)
        p = {"items": items, "payment": payment, "wh_name": wh["name"]}
        await send_invoice_pdf(context, update.effective_chat.id,
                               c["name"] if c else client_name, p, old_debt, total, draft=True)
        # В журнал — после успешной отправки, чтобы при сбое не задвоить сводку
        db.log_draft(actor["id"], c["name"] if c else client_name, total,
                     [{"name": it["name"], "volume": it["volume"], "qty": it["qty"],
                       "sum": it["qty"] * it["price"]} for it in items])
        return

    # Реальная накладная: больше, чем есть на складе, выписать нельзя
    # (решение владельца 21.07.2026).
    lack = insufficient_stock(wh["id"], items)
    if lack:
        await update.message.reply_text(lack_message(lack), parse_mode="HTML")
        return

    payload = {
        "kind": "invoice", "user_id": actor["id"], "chat_id": update.effective_chat.id,
        "wh_id": wh["id"], "wh_name": wh["name"],
        "client_name": client_name, "client_id": None,
        "items": items, "warnings": warnings,
        "payment": payment, "parsed_debt": parsed_debt, "phone": phone,
        "ship_date": data.get("_ship_date") or None,
    }

    in_group = (update.effective_chat is not None
                and update.effective_chat.type != "private")
    exact = db.client_exact(wh["id"], client_name)
    if exact:
        if (not draft and exact["id"] in admin_only_client_ids()
                and not is_admin(actor)):
            # Клиент админа (вариант 3А): в чате склада — тишина (это
            # сборочный лист), в личке — честный отказ. Черновик словом
            # остаётся доступен (правило проекта: черновики — всегда).
            if not in_group:
                await update.message.reply_text(ADMIN_CLIENT_MSG)
            return
        payload["client_id"] = exact["id"]
        apply_client_prices(payload)
        if _admin_invoice_required(actor, wh["id"]):
            # Накладные этого склада выписывает только админ (/invadmin) —
            # карточка уходит ему, сотрудник ждёт подтверждения.
            await _route_invoice_admin(update.message, context, payload, actor)
            return
        token = new_pending(payload)
        await update.message.reply_text(invoice_summary(payload), parse_mode="HTML",
                                        reply_markup=confirm_kb(token))
        return

    candidates = db.fuzzy_clients(wh["id"], client_name)
    if not draft and not is_admin(actor) and any(
            c["id"] in admin_only_client_ids() for c in candidates):
        # Похоже на клиента админа с опечаткой — кнопки «возможно, вы имели
        # в виду» предлагали бы выписать ему или создать двойника.
        if not in_group:
            await update.message.reply_text(ADMIN_CLIENT_MSG)
        return
    token = new_pending(payload)
    rows = []
    for c in candidates:
        rows.append([InlineKeyboardButton(
            _client_btn(actor, wh["id"], c),
            callback_data=f"pk:{token}:{c['id']}")])
    rows.append([InlineKeyboardButton(f"➕ Новый клиент: {client_name[:30]}",
                                      callback_data=f"nw:{token}")])
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
    if candidates:
        text = (f"Клиент «<b>{esc(client_name)}</b>» не найден на складе «{esc(wh['name'])}».\n"
                f"Возможно, вы имели в виду:")
    else:
        text = (f"Клиент «<b>{esc(client_name)}</b>» не найден на складе «{esc(wh['name'])}».\n"
                f"Создать нового?")
    await update.message.reply_text(text, parse_mode="HTML",
                                    reply_markup=InlineKeyboardMarkup(rows))


# ---------- Сертификаты соответствия ----------
# На каждый препарат/поставку есть сертификат минсельхоза (просьба владельца
# 08.08.2026): админ шлёт боту PDF/фото с подписью «сертификат Название»,
# сотрудники получают его командой /cert Название и пересылают клиентам.
# Файл храним на серверах Telegram (file_id) — база не растёт.

CERT_CAPTION_RE = re.compile(r"^\s*сертификат(?:ы)?\s*(?:на\s+)?(.*)$",
                             re.IGNORECASE | re.DOTALL)
# «сертификат поставки F260403» — файл на ВСЮ поставку, без привязки
# к препарату (просьба владельца 08.08.2026: один PDF на поставку)
CERT_SUPPLY_RE = re.compile(r"^поставк\w*\s+(.+)$", re.IGNORECASE | re.DOTALL)

# Последний файл админа в личке: подпись «сертификат …» часто приходит
# ОТДЕЛЬНЫМ сообщением после файла (так удобнее с телефона, случай
# владельца 08.08.2026 — файл молча игнорировался, текст уходил в ИИ).
CERT_PENDING_DOC = {}              # (chat_id, user_id) -> данные файла
CERT_PENDING_TTL = 15 * 60


def _remember_cert_doc(update, file_id, kind, file_name):
    key = (update.effective_chat.id, update.effective_user.id)
    CERT_PENDING_DOC[key] = {"file_id": file_id, "kind": kind,
                             "file_name": file_name, "ts": time.time()}


async def cert_text_reply(update, actor, text) -> bool:
    """Текст «сертификат …» в личке (не подпись к файлу). Админ с недавно
    присланным файлом — привязываем файл; иначе подсказка. True = учтено."""
    key = (update.effective_chat.id, update.effective_user.id)
    pend = CERT_PENDING_DOC.get(key)
    if is_admin(actor) and pend and time.time() - pend["ts"] <= CERT_PENDING_TTL:
        CERT_PENDING_DOC.pop(key, None)
        age_min = int((time.time() - pend["ts"]) / 60)
        what = pend["file_name"] or ("фото" if pend["kind"] == "photo"
                                     else "файл без имени")
        src_label = (f"{what} (получен {age_min} мин назад)" if age_min
                     else f"{what} (получен только что)")
        await _handle_cert_upload(update, pend["file_id"], pend["kind"],
                                  pend["file_name"], text, src_label=src_label)
        return True
    if is_admin(actor):
        await update.message.reply_text(
            "Получить сертификат: /cert Название (список: /cert).\n"
            "Добавить: пришлите файл с подписью «сертификат Название» — "
            "или сначала файл, а подпись следующим сообщением.")
    else:
        await update.message.reply_text(
            "Сертификаты выдаёт команда /cert Название.\nЧто есть: /cert")
    return True


def _cert_short_names():
    """Названия препаратов без фасовок и расшифровок в скобках."""
    names, seen = [], set()
    for pr in prices.PRICE_LIST_DATA:
        nm = pr["name"].split("(")[0].strip()
        if nm and nm.lower() not in seen:
            seen.add(nm.lower())
            names.append(nm)
    for nm, _ in db.cert_names():   # препараты со старыми сертификатами
        if nm.lower() not in seen:
            seen.add(nm.lower())
            names.append(nm)
    return names


def _cert_product_match(query: str):
    """Препарат по названию: точно → подстрока → difflib.
    Возвращает (имя | None, кандидаты для уточнения)."""
    q = query.strip().lower()
    if not q:
        return None, []
    names = _cert_short_names()
    for nm in names:
        if nm.lower() == q:
            return nm, []
    subs = [nm for nm in names if q in nm.lower()]
    if len(subs) == 1:
        return subs[0], []
    if subs:
        return None, subs[:6]
    by_lower = {nm.lower(): nm for nm in names}
    close = difflib.get_close_matches(q, list(by_lower), n=3, cutoff=0.6)
    if len(close) == 1:
        return by_lower[close[0]], []
    return None, [by_lower[c] for c in close]


async def _handle_cert_upload(update, file_id, kind, file_name, caption,
                              src_label=None):
    """PDF/фото с подписью «сертификат …» от админа — сохранить привязку.
    src_label — описание файла, когда он был прислан ОТДЕЛЬНЫМ сообщением
    (ревизия 14.08.2026: показываем, ЧТО именно привязали, — за 15 минут
    последним файлом могло оказаться фото накладной, а не сертификат)."""
    actor = await get_actor(update)
    if actor is None:
        return
    if not is_admin(actor):
        await update.message.reply_text(
            "Сертификаты добавляет только администратор.")
        return
    m = CERT_CAPTION_RE.match(caption)
    rest = (m.group(1) if m else "").strip()
    note = None
    for dash in ("—", " - ", "–"):
        if dash in rest:
            rest, note = [x.strip() for x in rest.split(dash, 1)]
            break
    if not rest:
        await update.message.reply_text(
            "Подпишите файл так: «сертификат Альтопен» (несколько препаратов — "
            "через запятую, примечание — после тире: «сертификат Альтопен — "
            "поставка 07.2026»).")
        return
    m_sup = CERT_SUPPLY_RE.match(rest)
    if m_sup:
        label = " ".join(m_sup.group(1).split())
        name = f"Поставка {label}"
        db.cert_add(name, file_id, kind, file_name, note)
        await update.message.reply_text(
            f"✅ Сертификат сохранён: {name}\n"
            f"Сотрудники получат его командой /cert поставка {label}"
            + (f"\n📎 Привязан: {src_label}" if src_label else ""))
        return
    ok, bad = [], []
    for part in [p.strip() for p in rest.split(",") if p.strip()]:
        name, cands = _cert_product_match(part)
        if name is None:
            hint = f" (похоже на: {', '.join(cands)})" if cands else ""
            bad.append(part + hint)
        else:
            db.cert_add(name, file_id, kind, file_name, note)
            ok.append(name)
    lines = []
    if ok:
        lines.append("✅ Сертификат сохранён: " + ", ".join(ok))
        lines.append(f"Сотрудники получат его командой /cert {ok[0].lower()}")
        if src_label:
            lines.append(f"📎 Привязан: {src_label}")
    if bad:
        lines.append("⚠️ Не распознал препарат: " + "; ".join(bad)
                     + ". Напишите название как в прайсе.")
    await update.message.reply_text("\n".join(lines))


# Контракты СТАРЫХ поставок: их сертификаты догружены позже свежих и не
# должны становиться дефолтом /cert (видны через «/cert Название все»).
# Новую старую поставку достаточно вписать сюда либо добавить слово
# «старая» в примечание подписи.
CERT_OLD_SUPPLIES = ("F241009",)


def _cert_default(certs):
    """Какой сертификат слать по умолчанию: самый свежий ЗАГРУЖЕННЫЙ,
    кроме помеченных старыми (словом «старая» или контрактом из
    CERT_OLD_SUPPLIES) — те только по запросу «все»."""
    def is_old(c):
        note = c["note"] or ""
        return ("стар" in note.lower()
                or any(s in note for s in CERT_OLD_SUPPLIES))
    fresh = [c for c in certs if not is_old(c)]
    return (fresh or certs)[:1]


async def _send_cert_files(update, name, certs):
    for c in certs:
        cap = f"📜 Сертификат: {name}"
        if c["note"]:
            cap += f" — {c['note']}"
        try:
            cap += " (добавлен " + datetime.fromisoformat(
                c["ts"]).strftime("%d.%m.%Y") + ")"
        except ValueError:
            pass
        try:
            if c["file_kind"] == "photo":
                await update.message.reply_photo(c["file_id"], caption=cap)
            else:
                await update.message.reply_document(c["file_id"], caption=cap)
        except Exception:
            # file_id мёртв (например, сменился токен бота) — честно сказать,
            # а не промолчать (ревизия 14.08.2026).
            log.warning("Сертификат «%s» не отправился", name, exc_info=True)
            await update.message.reply_text(
                f"⚠️ Файл сертификата «{name}» не отправился — попросите "
                f"администратора загрузить его заново.")


# ---------- Инструкции по применению (02.12.2026, «делай» владельца) ----------
# 54 PDF (из docx владельца, LibreOffice) и их тексты лежат в репозитории
# instructions/ — не в Telegram по file_id (смена токена их не убьёт).
# Имя файла «NN Название инструкция.pdf» сопоставляется с коротким именем
# прайса (без фасовки) по нормализованной форме: пробелы, дефисы, «+»
# не считаются. Обновить инструкцию = заменить файл.
INSTR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "instructions")
_INSTR_INDEX: dict | None = None


def _instr_norm(s: str) -> str:
    return re.sub(r"[\s\-–‑+«»]", "", str(s or "").lower()).replace("ё", "е")


def instructions_index() -> dict:
    """{нормализованное имя: {"name": имя из прайса, "pdf": путь,
    "txt": путь|None}} — читается с диска один раз."""
    global _INSTR_INDEX
    if _INSTR_INDEX is not None:
        return _INSTR_INDEX
    shorts = {}
    for p in prices.BY_ID.values():
        nm = p["name"].split("(")[0].strip()
        shorts.setdefault(_instr_norm(nm), nm)
    idx = {}
    try:
        files = sorted(os.listdir(INSTR_DIR))
    except OSError:
        files = []
    for f in files:
        if not f.lower().endswith(".pdf"):
            continue
        base = re.sub(r"^\d+\s+", "", f[:-4]).replace(" инструкция", "").strip()
        key = _instr_norm(base)
        txt = os.path.join(INSTR_DIR, "txt", f[:-4] + ".txt")
        idx[key] = {"name": shorts.get(key, base), "pdf": os.path.join(INSTR_DIR, f),
                    "txt": txt if os.path.exists(txt) else None}
    _INSTR_INDEX = idx
    return idx


def instruction_for(short_name: str):
    """Инструкция по короткому имени прайса (как в /cert) или None."""
    return instructions_index().get(_instr_norm(short_name))


def instruction_text(short_name: str, limit: int = 7000) -> str:
    """Текст инструкции для ИИ (обрезан до limit символов)."""
    it = instruction_for(short_name)
    if not it or not it["txt"]:
        return ""
    try:
        with open(it["txt"], encoding="utf-8") as fh:
            return fh.read()[:limit]
    except OSError:
        return ""


async def _send_instruction_file(message, it: dict, caption: str):
    try:
        with open(it["pdf"], "rb") as fh:
            await message.reply_document(
                document=InputFile(fh, filename=f"Инструкция {it['name'].title()}.pdf"),
                caption=caption[:1024], read_timeout=120, write_timeout=120)
        return True
    except Exception:
        log.warning("Инструкция «%s» не отправилась", it["name"], exc_info=True)
        return False


async def instr_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/instr Название — PDF инструкции по применению (сотрудники, любой
    чат: в инструкции нет ни цен, ни остатков)."""
    actor = await get_actor(update)
    if actor is None:
        return
    query = " ".join(context.args or []).strip()
    if not query:
        n = len(instructions_index())
        await update.message.reply_text(
            f"📄 Инструкции по применению есть на {n} препаратов.\n"
            "Получить: /instr Название (например, /instr Дексатоп).\n"
            "Вопрос по инструкции можно задать словами: "
            "«сколько Дексатопа корове 400 кг?»")
        return
    name, cands = _cert_product_match(query)
    if name is None:
        await update.message.reply_text(
            "Уточните препарат: " + ", ".join(cands) if cands
            else f"Препарат «{query}» не нашёл.")
        return
    it = instruction_for(name)
    if not it:
        await update.message.reply_text(f"На «{name}» инструкции в боте пока нет.")
        return
    if not await _send_instruction_file(update.message, it, f"📄 Инструкция: {it['name']}"):
        await update.message.reply_text("⚠️ Файл инструкции не отправился — повторите позже.")


# Вопрос по применению препарата словами («сколько Дексатопа корове
# 400 кг?», «срок ожидания Топмектина по молоку?») — ИИ отвечает ПО ТЕКСТУ
# инструкции, а не по памяти: текст подставляется в сообщение один раз,
# только для этого вопроса и только по одному препарату; кэшируемый
# блок правил не меняется.
INSTR_Q_RE = re.compile(
    r"(доз|сколько|как\s+(примен|дава|коло|ввод|развод|пои)|срок\w*\s+ожид|"
    r"противопоказ|побочн|можно|нельзя|беремен|стельн|лактир|дойн|хран|инструкц|"
    r"показани|курс|через\s+сколько|передозир|молок|мяс|убо[йя]|разреш)", re.I)


def _instr_question_product(text: str):
    """Инструкция препарата, упомянутого в тексте: сравнение в нормализованном
    виде (без пробелов/дефисов), хвостовые числа имени («-200», «100», «2»)
    не обязательны, падежное окончание прощается («Дексатопа», «Тилтопзина»);
    из нескольких подходящих берётся самое длинное имя («Альтопен-Форте»,
    а не «Альтопен»)."""
    ntext = _instr_norm(text)
    best, best_len = None, 0
    for it in instructions_index().values():
        words = [w for w in re.split(r"[\s\-–]+", it["name"].lower()) if w]
        while words and re.fullmatch(r"[\d.,]+|мг|мкг", words[-1]):
            words.pop()
        nb = _instr_norm(" ".join(words)) or _instr_norm(it["name"])
        full = _instr_norm(it["name"])
        stem = nb[:-2] if len(nb) > 6 else nb
        # Полное имя с числом («цефном25») весомее основы («цефном»), основа
        # весомее падежной формы — иначе «Цефном 25» уходил в «Цефном LC».
        for cand, bonus in ((full, 2), (nb, 1), (stem, 0)):
            if cand in ntext:
                score = len(cand) * 4 + bonus
                if score > best_len:
                    best, best_len = it, score
                break
    return best


async def instr_question_reply(update, context, actor, text: str, quiet=False) -> bool:
    """Вопрос по применению → ответ ИИ по тексту инструкции. True — обработано."""
    if not INSTR_Q_RE.search(text) or len(text) > 400:
        return False
    # Похоже на операцию (количества «2 к», «10 шт», «приход 5000») или на
    # вопрос об остатках/ценах («сколько Дексатопа на складе», «есть ли») —
    # это к учёту и прайсу, не к инструкции.
    # Единицы и слова учёта («2 фл в долг», «сколько осталось», «сколько
    # брал») — проверка 25.12.2026: такие тексты уходили в инструкцию, а
    # накладная не создавалась.
    if re.search(r"\d+\s*(к|кор\w*|шт\w*|пач\w*|сом|фл\w*|бут\w*|амп\w*|уп\w*|"
                 r"банк\w*|пак\w*|шприц\w*)\b", text, re.I) or re.search(
            r"приход|оплат|склад|остат|остал|в наличии|есть ли|стоит|цен[аыу]|прайс|"
            r"долг|должен|должна|брал|взял|купил|продал|"
            r"на\s+(бишкек|каракол|кара-?балт|манас)", text, re.I):
        return False
    it = _instr_question_product(text)
    if not it:
        return False
    body = instruction_text(it["name"])
    if not body:
        return False
    chat_id = update.effective_chat.id
    content = (f"Вопрос сотрудника: {text}\n\n"
               f"Ниже ИНСТРУКЦИЯ ПО ПРИМЕНЕНИЮ препарата «{it['name']}». Ответь на вопрос "
               "ТОЛЬКО по ней, обычным текстом, коротко (3–6 строк), без JSON. Если в "
               "инструкции ответа нет — так и скажи. Если спрашивают дозу на животное — "
               "посчитай по таблице и покажи расчёт.\n\n" + body)
    if not quiet:
        await context.bot.send_chat_action(chat_id=chat_id, action="typing")
    try:
        reply = await _await_with_notice(
            ask_claude([{"role": "user", "content": content}], actor), update, quiet=quiet)
    except Exception as e:
        log.exception("Claude API error (instruction question)")
        await update.message.reply_text(
            f"⚠️ Не получилось ответить — ИИ не ответил ({type(e).__name__}). "
            f"Инструкция файлом: /instr {it['name'].lower()}")
        return True
    reply = (reply or "").strip() or "В инструкции ответа на этот вопрос нет."
    # В историю диалога — вопрос и ответ, без текста инструкции.
    h = chat_histories.setdefault(chat_id, [])
    h.append({"role": "user", "content": text})
    h.append({"role": "assistant", "content": reply})
    chat_histories[chat_id] = h[-HISTORY_LIMIT:]
    tail = f"\n\n📄 Полная инструкция: /instr {it['name'].lower()}"
    out = reply + tail
    for i in range(0, len(out), 4000):
        await update.message.reply_text(out[i:i + 4000])
    return True


async def cert_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/cert Название[, ещё название...] — сертификаты соответствия."""
    actor = await get_actor(update)
    if actor is None:
        return
    args = list(context.args or [])
    send_all = False
    if args and args[-1].lower() in ("все", "всё", "all"):
        send_all = True
        args = args[:-1]
    query = " ".join(args).strip()
    if not query:
        have = db.cert_names()
        if not have:
            await update.message.reply_text(
                "📜 Сертификатов в боте пока нет.\n"
                "Админ добавляет их так: прислать боту PDF или фото с подписью "
                "«сертификат Название препарата».")
            return
        lines = ["📜 Сертификаты есть на препараты:"]
        lines += [f"• {nm}" + (f" — {k} шт" if k > 1 else "")
                  for nm, k in have]
        lines += ["", "Получить: /cert Название"]
        await send_long(update.message, "\n".join(lines))
        return
    # Несколько препаратов через запятую — пачкой одной командой
    # (просьба владельца 08.08.2026): /cert альтопен, албенивер, дексатоп
    parts = [x.strip() for x in query.split(",") if x.strip()]
    if len(parts) > 1:
        missing = []
        for part in parts:
            name, cands = _cert_product_match(part)
            if name is None:
                hint = f" (уточните: {', '.join(cands)})" if cands else ""
                missing.append(part + hint)
                continue
            certs = db.certs_of(name)
            if not certs:
                missing.append(f"{part} (сертификата пока нет)")
                continue
            await _send_cert_files(update, name, _cert_default(certs))
        if missing:
            await update.message.reply_text(
                "⚠️ Не отправил: " + "; ".join(missing))
        return
    name, cands = _cert_product_match(query)
    if name is None:
        if cands:
            await update.message.reply_text(
                "Уточните препарат: " + ", ".join(cands))
        else:
            await update.message.reply_text(
                f"Препарат «{query}» не нашёл. Список с сертификатами: /cert")
        return
    certs = db.certs_of(name)
    if not certs:
        await update.message.reply_text(
            f"На «{name}» сертификата в боте пока нет. Что есть: /cert")
        return
    await _send_cert_files(update, name,
                           certs if send_all else _cert_default(certs))
    if not send_all and len(certs) > 1:
        await update.message.reply_text(
            f"Это самый свежий из {len(certs)}. Прислать все: "
            f"/cert {name.lower()} все")


async def certdel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/certdel Название — админ удаляет сертификаты препарата."""
    if await _require_admin(update) is None:
        return
    query = " ".join(context.args or []).strip()
    if not query:
        await update.message.reply_text("Использование: /certdel Название")
        return
    name, cands = _cert_product_match(query)
    if name is None:
        await update.message.reply_text(
            "Уточните препарат: " + ", ".join(cands) if cands
            else f"Препарат «{query}» не нашёл.")
        return
    n = db.certs_delete(name)
    await update.message.reply_text(
        f"🗑 Удалено сертификатов «{name}»: {n}." if n
        else f"У «{name}» сертификатов не было.")


# ---------- Телефон клиента ----------

def amend_summary(p, old_total: float) -> str:
    c = db.client_get(p["client_id"])
    total = sum(it["qty"] * it["price"] for it in p["items"])
    # долг клиента без старой накладной (её сторнируем при проведении)
    debt_before = c["debt"] - (old_total - p["payment"])
    what = ("будет отменена, вместо неё НОВЫЙ состав:" if p.get("full_replace")
            else "будет отменена, вместо неё:")
    lines = [f"🔁 <b>Замена накладной №{p['old_op_id']}</b> — склад «{esc(p['wh_name'])}»",
             f"👤 Клиент: <b>{esc(c['name'])}</b>",
             f"Старая накладная на {money(old_total)} {what}", ""]
    if p.get("ship_date"):
        lines.insert(2, f"🚚 Отгружено: <b>{ship_date_text(p['ship_date'])}</b>")
    for i, it in enumerate(p["items"], 1):
        sub = it["qty"] * it["price"]
        box = box_prefix(it)
        mark = " 🆕" if i > p["old_count"] and not p.get("full_replace") else ""
        lines.append(f"{i}. {esc(short_name(it['name']))} {esc(it['volume'])} — {box}{it['qty']} шт × "
                     f"{fmt_num(it['price'])} = <b>{money(sub)}</b>{mark}")
    lines += ["", f"🧾 Сумма новой накладной: <b>{money(total)}</b>"]
    if p["payment"]:
        lines.append(f"💵 Приход (из старой накладной): {money(p['payment'])}")
    lines.append(f"📊 Итог долг клиента: <b>{money(debt_before + total - p['payment'])}</b>")
    if p["warnings"]:
        lines.append("")
        lines += [f"⚠️ {esc(w)}" for w in p["warnings"]]
    lines += box_lines(p["items"])
    lines += ["", "Заменить накладную?"]
    return "\n".join(lines)


async def _invoice_by_op_id(update, actor, op_id_raw):
    """Накладная по номеру для дополнения/замены: проверки типа, статуса и
    доступа к складу. Возвращает (op, wh) или (None, None) — сообщение об
    ошибке уже отправлено."""
    try:
        op = db.get_operation(int(str(op_id_raw).lstrip("№# ").strip()))
    except (TypeError, ValueError, OverflowError):
        op = None
    if op is None or op["type"] != "invoice":
        await update.message.reply_text(
            f"Накладная №{esc(str(op_id_raw).lstrip('№# '))} не найдена. "
            "Номер смотрите в /log, /invoices или на PDF накладной.",
            parse_mode="HTML")
        return None, None
    if op["status"] != "done":
        await update.message.reply_text(
            f"Накладная №{op['id']} уже отменена — просто выпишите новую.")
        return None, None
    wh = db.warehouse_by_id(op["warehouse_id"])
    if wh is None:
        await update.message.reply_text("Склад этой накладной не найден.")
        return None, None
    if not is_admin(actor) and not db.can_use_warehouse(actor, wh["id"]):
        await update.message.reply_text(
            "⛔ Эта накладная со склада, где вы не проводите операции.")
        return None, None
    return op, wh


def _replace_rights_error(actor, op):
    """Кто вправе заменить накладную: админ — любую, сотрудник — только
    СВОЮ и не старше часа (окно UNDO_MINUTES). None — можно."""
    if is_admin(actor):
        return None
    if _admin_invoice_required(actor, op["warehouse_id"]):
        # Склад «/invadmin»: дополнение и замена — тоже только админ, иначе
        # сотрудник менял бы состав подтверждённой накладной в обход.
        return ("⛔ Накладные этого склада выписывает только админ — "
                "попросите его изменить накладную.")
    if op["client_id"] and op["client_id"] in admin_only_client_ids():
        # Клиент админа (вариант 3А): замена его накладной — тоже только админ
        return ADMIN_CLIENT_MSG + " Попросите его изменить накладную."
    if op["user_id"] != actor["id"]:
        return ("⛔ Эту накладную выписал другой сотрудник — заменить её "
                "может только админ.")
    try:
        ts = datetime.fromisoformat(op["ts"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=BISHKEK)
        age = (datetime.now(BISHKEK) - ts).total_seconds()
    except ValueError:
        age = UNDO_WINDOW + 1  # непонятная дата — считаем, что окно вышло
    if age > UNDO_WINDOW:
        return ("⛔ С момента накладной прошло больше часа — заменить её "
                "может только админ (попросите его).")
    return None


async def start_amend_invoice(update, context, actor, data):
    if data.get("op_id"):
        # «Добавь в накладную №45: …» — номер важнее имени клиента (раньше
        # номер молча терялся и дополнялась ПОСЛЕДНЯЯ накладная клиента —
        # аудит 02.08.2026). Склад определяет сама накладная.
        op, wh = await _invoice_by_op_id(update, actor, data["op_id"])
        if op is None:
            return
        if not wh["full_mode"]:
            await update.message.reply_text(
                "На этом складе сейчас черновики — просто выпишите черновик "
                "заново целиком, старый PDF выбросьте.")
            return
        c = db.client_get(op["client_id"]) if op["client_id"] else None
        if c is None:
            await update.message.reply_text(
                "Клиент этой накладной не найден в справочнике — дополнить нельзя.")
            return
    else:
        wh, err = resolve_warehouse(actor, str(data.get("warehouse") or "").strip())
        if err:
            await update.message.reply_text(err, parse_mode="HTML")
            return
        if not wh["full_mode"]:
            await update.message.reply_text(
                "На этом складе сейчас черновики — просто выпишите черновик заново "
                "целиком, старый PDF выбросьте.")
            return
        client_name = str(data.get("client") or "").strip()
        if not client_name:
            await update.message.reply_text("Не понял, чью накладную дополнить.")
            return
        c = db.client_exact(wh["id"], client_name)
        if c is None:
            cand = db.fuzzy_clients(wh["id"], client_name)
            if len(cand) == 1:
                c = cand[0]
            else:
                await update.message.reply_text(
                    f"Клиент «{esc(client_name)}» не найден на складе «{esc(wh['name'])}»."
                    + (" Похожие: " + ", ".join(x["name"] for x in cand) if cand else ""),
                    parse_mode="HTML")
                return
        if _client_guess_blocked(data, c):
            await update.message.reply_text(
                _client_mismatch_msg(_text_name_hint(str(data.get("_src_text") or "")),
                                     c["name"], wh["name"], "дополнение накладной"),
                parse_mode="HTML")
            return
        op = db.last_invoice_for_client(c["id"])
        if op is None:
            await update.message.reply_text(
                f"У клиента «{esc(c['name'])}» нет проведённых накладных — "
                "выпишите обычную накладную.", parse_mode="HTML")
            return
    err = _replace_rights_error(actor, op)
    if err:
        await update.message.reply_text(err)
        return
    try:
        new_items, warnings = parse_items(data.get("items") or [],
                                       src_text=str(data.get("_src_text") or ""))
    except ValueError as e:
        await update.message.reply_text(f"⚠️ {e}")
        _note_outcome(update, f"операция НЕ создана — {str(e)[:160]}")
        return
    old = json.loads(op["data"])
    old_items = []
    for it in old.get("items", []):
        # Товар берём по product_id из журнала (миграция _migrate_price_items
        # его чинила именно для этого); поиск по имени — только фолбэк для
        # совсем старых записей, иначе переименованный товар потерял бы id и
        # сторно вернуло бы его на склад без нового списания.
        pid = it.get("product_id")
        if not pid:
            product = prices.match_product(str(it.get("name") or ""),
                                           str(it.get("volume") or ""))
            pid = product["id"] if product else None
        old_items.append({
            "name": it.get("name"), "volume": it.get("volume"), "qty": it.get("qty"),
            "price": it.get("price"), "box_qty": it.get("box_qty"),
            "product_id": pid,
            "price_explicit": True,  # цены старой накладной не пересчитываем
        })
    old_total = sum((it["qty"] or 0) * (it["price"] or 0) for it in old_items)
    back = {}
    for it in old_items:
        if it.get("product_id"):
            back[it["product_id"]] = back.get(it["product_id"], 0) + it["qty"]
    lack = insufficient_stock(wh["id"], old_items + new_items, extra_available=back)
    if lack:
        await update.message.reply_text(lack_message(lack), parse_mode="HTML")
        return
    payload = {
        "kind": "amend_invoice", "user_id": actor["id"],
        # Новая накладная проводится от имени АВТОРА старой (иначе при замене
        # админом приход «переехал» бы из кассы сотрудника в кассу админа).
        "op_user_id": op["user_id"],
        "chat_id": update.effective_chat.id,
        "wh_id": wh["id"], "wh_name": wh["name"],
        "client_name": c["name"], "client_id": c["id"],
        "items": old_items + new_items, "warnings": warnings,
        "payment": float(old.get("payment") or 0), "parsed_debt": 0, "phone": None,
        "old_op_id": op["id"], "old_count": len(old_items),
        "ship_date": data.get("_ship_date") or old.get("ship_date") or None,
    }
    apply_client_prices(payload)
    token = new_pending(payload)
    await update.message.reply_text(amend_summary(payload, old_total),
                                    parse_mode="HTML", reply_markup=confirm_kb(token))


async def start_replace_invoice(update, context, actor, data):
    """«Замени накладную №45: <полный новый состав>» — сторно старой и
    проведение новой одной транзакцией (тот же механизм и та же карточка
    подтверждения, что у «добавь в последнюю», kind amend_invoice), но
    состав заменяется целиком: так можно изменить количество и убрать
    товар. Без номера — последняя накладная названного клиента."""
    op_id_raw = data.get("op_id")
    if op_id_raw:
        op, wh = await _invoice_by_op_id(update, actor, op_id_raw)
        if op is None:
            return
    else:
        wh, err = resolve_warehouse(actor, str(data.get("warehouse") or "").strip())
        if err:
            await update.message.reply_text(err, parse_mode="HTML")
            return
        client_name = str(data.get("client") or "").strip()
        if not client_name:
            await update.message.reply_text(
                "Не понял, какую накладную заменить. Назовите номер "
                "(«замени накладную №45: ...») или клиента "
                "(«замени накладную Асана: ...»).")
            return
        c0 = db.client_exact(wh["id"], client_name)
        if c0 is None:
            cand = db.fuzzy_clients(wh["id"], client_name)
            if len(cand) == 1:
                c0 = cand[0]
            else:
                await update.message.reply_text(
                    f"Клиент «{esc(client_name)}» не найден на складе «{esc(wh['name'])}»."
                    + (" Похожие: " + ", ".join(x["name"] for x in cand) if cand else ""),
                    parse_mode="HTML")
                return
        if _client_guess_blocked(data, c0):
            await update.message.reply_text(
                _client_mismatch_msg(_text_name_hint(str(data.get("_src_text") or "")),
                                     c0["name"], wh["name"], "замену накладной"),
                parse_mode="HTML")
            return
        op = db.last_invoice_for_client(c0["id"])
        if op is None:
            await update.message.reply_text(
                f"У клиента «{esc(c0['name'])}» нет проведённых накладных.",
                parse_mode="HTML")
            return
    if not wh["full_mode"]:
        await update.message.reply_text(
            "На этом складе сейчас черновики — просто выпишите черновик заново "
            "целиком, старый PDF выбросьте.")
        return
    err = _replace_rights_error(actor, op)
    if err:
        await update.message.reply_text(err)
        return
    c = db.client_get(op["client_id"]) if op["client_id"] else None
    if c is None:
        await update.message.reply_text(
            "Клиент этой накладной не найден в справочнике — заменить нельзя.")
        return
    try:
        new_items, warnings = parse_items(data.get("items") or [],
                                       src_text=str(data.get("_src_text") or ""))
    except ValueError as e:
        await update.message.reply_text(f"⚠️ {e}")
        _note_outcome(update, f"операция НЕ создана — {str(e)[:160]}")
        return
    if not new_items:
        await update.message.reply_text(
            "Перечислите ПОЛНЫЙ новый состав накладной — все товары, которые "
            "должны в ней остаться. Отменить её целиком может админ: /undo "
            f"{op['id']}.")
        return
    old = json.loads(op["data"])
    old_total = float(old.get("total") or 0)
    # Сторно старой накладной вернёт её товар на склад — этот запас доступен
    # новой (как и в «добавь в последнюю», где old_count строк — старые).
    back = {}
    for wh_id_, pid_, d_ in old.get("stock_deltas", []):
        if wh_id_ == wh["id"] and d_ < 0:
            back[pid_] = back.get(pid_, 0) - d_
    lack = insufficient_stock(wh["id"], new_items, extra_available=back)
    if lack:
        await update.message.reply_text(lack_message(lack), parse_mode="HTML")
        return
    payload = {
        "kind": "amend_invoice", "user_id": actor["id"],
        # Проводится от имени АВТОРА старой накладной — деньги и журнал
        # остаются на нём (та же логика, что у дополнения накладной).
        "op_user_id": op["user_id"],
        "chat_id": update.effective_chat.id,
        "wh_id": wh["id"], "wh_name": wh["name"],
        "client_name": c["name"], "client_id": c["id"],
        "items": new_items, "warnings": warnings,
        "payment": float(old.get("payment") or 0), "parsed_debt": 0, "phone": None,
        "old_op_id": op["id"], "old_count": 0,
        "full_replace": True, "returned_qty": back,
        "ship_date": data.get("_ship_date") or old.get("ship_date") or None,
    }
    apply_client_prices(payload)
    token = new_pending(payload)
    await update.message.reply_text(amend_summary(payload, old_total),
                                    parse_mode="HTML", reply_markup=confirm_kb(token))


def _clean_phone(raw: str):
    phone = re.sub(r"[^\d+]", "", str(raw or ""))
    return phone if len(re.sub(r"\D", "", phone)) >= 6 else None


async def start_set_phone(update, context, actor, data):
    wh_name = str(data.get("warehouse") or "").strip()
    wh, err = resolve_warehouse(actor, wh_name)
    if err:
        await update.message.reply_text(err, parse_mode="HTML")
        return
    client_name = str(data.get("client") or "").strip()
    phone = _clean_phone(data.get("phone"))
    if not client_name or not phone:
        await update.message.reply_text(
            "Не понял клиента или номер. Пример: «телефон Асана: 0700 12 34 56»")
        return
    exact = db.client_exact(wh["id"], client_name)
    if exact is None and not wh_name:
        # Склад не указан, и на складе по умолчанию клиента нет — ищем точное
        # имя по всем ОПЕРАЦИОННЫМ складам (запись телефона — не просмотр;
        # у админа это все склады).
        hits = []
        for w in db.operable_warehouses(actor):
            c_ = db.client_exact(w["id"], client_name)
            if c_ is not None:
                hits.append((w, c_))
        if len(hits) > 1:
            await update.message.reply_text(
                f"Клиент «{esc(client_name)}» есть на нескольких складах: "
                + ", ".join(f"«{esc(w['name'])}»" for w, _ in hits)
                + ". Укажите склад: «Каракол: телефон Асана 0700 12 34 56»",
                parse_mode="HTML")
            return
        if hits:
            wh, exact = hits[0]
    if exact:
        db.client_set_phone(exact["id"], phone)
        await update.message.reply_text(
            f"✅ Телефон клиента <b>{esc(exact['name'])}</b>: {esc(phone)}", parse_mode="HTML")
        return
    candidates = db.fuzzy_clients(wh["id"], client_name)
    if not candidates:
        await update.message.reply_text(
            f"❌ Клиент «{esc(client_name)}» не найден на складе «{esc(wh['name'])}».",
            parse_mode="HTML")
        return
    payload = {"kind": "set_phone", "user_id": actor["id"],
               "chat_id": update.effective_chat.id,
               "wh_id": wh["id"], "wh_name": wh["name"],
               "client_name": client_name, "client_id": None, "phone": phone}
    token = new_pending(payload)
    rows = [[InlineKeyboardButton(f"👤 {c['name']}", callback_data=f"pk:{token}:{c['id']}")]
            for c in candidates]
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
    await update.message.reply_text(
        f"Клиент «<b>{esc(client_name)}</b>» не найден. Кому сохранить номер {esc(phone)}?",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


# ---------- Касса и инкассация ----------

def handover_summary(p) -> str:
    cash = db.cash_on_hand(p["user_id"])
    name = p.get("requester_name") or db.get_user(p["user_id"])["name"]
    lines = ["💰 <b>Сдача выручки</b>",
             f"✍️ Сотрудник: <b>{esc(name)}</b>",
             f"💵 Сдаёт: <b>{money(p['amount'])}</b>",
             f"🧮 В кассе по данным бота: {money(cash)}"]
    if p["amount"] > cash:
        lines.append(f"⚠️ Сдаёт больше, чем числится в кассе (разница {money(p['amount'] - cash)})")
    elif p["amount"] < cash:
        lines.append(f"📌 После сдачи в кассе останется {money(cash - p['amount'])}")
    lines.append("")
    lines.append("Принять деньги?")
    return "\n".join(lines)


def handover_left_line(name: str, remaining, group: bool) -> str:
    """Строка «сколько осталось в кассе» после инкассации.

    В групповом чате (и в карточке у админа) — по имени сотрудника,
    в личке самому сотруднику — «в вашей кассе»."""
    who = f"В кассе {esc(name_genitive(name))}" if group else "В вашей кассе"
    return f"{who} осталось: {money(remaining)}"


def name_genitive(name: str) -> str:
    """Имя в родительном падеже для фраз «в кассе Данияра» — простое правило
    по последней букве (Данияр → Данияра, Бека → Беки, Жуми → Жуми)."""
    first = (name or "").split()[0] if (name or "").strip() else ""
    if not first:
        return name
    low = first.lower()
    if low.endswith("й"):
        gen = first[:-1] + "я"
    elif low.endswith("а"):
        gen = first[:-1] + ("и" if low[-2:-1] in "кгхжчшщ" else "ы")
    elif low.endswith("я"):
        gen = first[:-1] + "и"
    elif low[-1] in "бвгджзклмнпрстфхцчшщ":
        gen = first + "а"
    else:
        gen = first
    return gen


def commit_handover(p):
    u = db.get_user(p["user_id"])
    # Склад операции: чат склада, где написали «сдал» (лента этого склада
    # увидит инкассацию), иначе родной склад сотрудника.
    wh = (db.warehouse_by_id(p["wh_id"]) if p.get("wh_id")
          else db.warehouse_of(p["user_id"]))
    summary = f"Инкассация: {u['name']} сдал {fmt_num(p['amount'])} сом"
    # Остаток на руках — в самой сводке (лента, /log): просьба владельца
    # 14.09.2026 «в этом же сообщении показать остаток в кассе».
    left = db.cash_on_hand(p["user_id"]) - float(p["amount"])
    if abs(left) < 0.5:
        summary += ", касса обнулена"
    elif left > 0:
        summary += f", в кассе осталось {fmt_num(left)} сом"
    else:
        summary += f", касса ушла в минус: {fmt_num(left)} сом"
    extra = {"amount": p["amount"]}
    if p.get("approver_id"):
        extra["approved_by"] = p["approver_id"]
    op_id, _ = db.commit_operation(
        p["user_id"], "handover", wh["id"] if wh else None, None,
        summary, [], [], extra)
    return op_id, summary



def _employee_traceable(src_text: str, emp_name: str) -> bool:
    """Назван ли сотрудник в самом сообщении («проведи за Данияра», «от
    Беки»). Пусто (фото/голос без текста) — верим модели, как у клиентов
    (_name_traceable). Сравнение нечёткое: падежи и опечатки проходят."""
    text = str(src_text or "")
    if not text.strip():
        return True
    words = [w for w in re.findall(r"[^\W\d_]+", text.lower()) if len(w) >= 3]
    parts = [w for w in re.findall(r"[^\W\d_]+", str(emp_name).lower()) if len(w) >= 3]
    if not words or not parts:
        return True
    return any(_emp_word_alike(w, part) for part in parts for w in words)


def _emp_word_alike(w: str, part: str) -> bool:
    """Слово текста — это имя сотрудника? Как _word_alike, плюс прозвище-
    начало имени («Аза» → Азамат, «Дан» → Данияр; ревизия 18.10.2026:
    «Аза сдал кассу» от админа молча шло в кассу АДМИНА). Для клиентов
    (_name_traceable) префикс НЕ принимается — там это деньги чужому."""
    return _word_alike(w, part) or (len(w) >= 3 and part.startswith(w))


def _employee_in_text(text: str):
    """Сотрудник (не админ), названный в первых словах сообщения:
    «Азамат сдал кассу 228500», «от Азамата: сдал …». Один и только один."""
    words = [w for w in re.findall(r"[^\W\d_]+", str(text or "").lower())][:4]
    found = []
    for u in db.list_users():
        if u["role"] == "admin":
            continue
        nm = str(u["name"]).lower()
        if any(len(w) >= 3 and _emp_word_alike(w, nm) for w in words) \
                and not any(x["id"] == u["id"] for x in found):
            found.append(u)
    return found[0] if len(found) == 1 else None


async def start_handover(update, context, actor, data):
    # Сдача выручки доступна, если ЛЮБОЙ доступный сотруднику склад в полном
    # режиме: касса общая, а выручка могла прийти с полного склада (Бека —
    # родной Бишкек на черновиках, но торгует на Кара-Балте; инцидент
    # 27.07.2026 — бот отвечал «переходный период»).
    if not is_admin(actor) and not any(
            w["full_mode"] for w in db.operable_warehouses(actor)):
        await update.message.reply_text(TRANSITION_HINT)
        return
    try:
        amount = float(data.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0 or not _money_ok(amount):
        await update.message.reply_text("Не понял сумму. Пример: «сдал 50000».")
        return
    # Админ пишет «Азамат сдал кассу 228500» (14.09.2026: карточка показывала
    # «Сотрудник: Абдурроууф» — сдача уходила бы из кассы АДМИНА, владелец
    # нажал «Отмена»). Модель отдаёт as_employee, а если не отдала — имя
    # сотрудника ищется в начале самого сообщения.
    by_admin = bool(data.get("_by_admin"))
    if is_admin(actor) and not by_admin:
        emp = _employee_in_text(str(data.get("_last_text")
                                    or data.get("_src_text") or ""))
        if emp is not None:
            actor, by_admin = emp, True
    payload = {
        "kind": "handover", "user_id": actor["id"],
        "chat_id": update.effective_chat.id, "amount": amount,
    }
    feed_whs = (db.warehouses_of_feed(update.effective_chat.id)
                if update.effective_chat else [])
    if len(feed_whs) == 1 and db.can_use_warehouse(actor, feed_whs[0]["id"]):
        payload["wh_id"] = feed_whs[0]["id"]
    if is_admin(actor) or by_admin:
        if by_admin and update.effective_chat is not None \
                and update.effective_chat.type != "private":
            # Карточка в чате склада: иначе сам сотрудник мог бы нажать
            # «Провести» на сдаче, которую админ ещё не принял.
            payload["approver_id"] = ADMIN_ID
        token = new_pending(payload)
        await update.message.reply_text(handover_summary(payload), parse_mode="HTML",
                                        reply_markup=confirm_kb(token))
        return
    payload["approver_id"] = ADMIN_ID
    payload["requester_name"] = actor["name"]
    token = new_pending(payload, ttl=APPROVAL_TTL)
    try:
        await context.bot.send_message(
            ADMIN_ID, handover_summary(payload), parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Принял деньги", callback_data=f"ok:{token}"),
                InlineKeyboardButton("❌ Отклонить", callback_data=f"no:{token}"),
            ]]))
    except Exception:
        log.exception("Не удалось отправить инкассацию админу")
        PENDING.pop(token, None)
        await update.message.reply_text("⚠️ Не удалось отправить админу. Попробуйте позже.")
        return
    await update.message.reply_text(
        f"📨 Сдача выручки {money(amount)} отправлена админу на подтверждение. "
        f"Касса уменьшится, когда он подтвердит приём денег.", parse_mode="HTML")


_AMOUNT_IN_SUMMARY_RE = re.compile(r"\s*(?:[—–-]|\+)?\s*[\d'’]+\s*сом")


def _cash_section(u, limit=15):
    """Секция PDF: движения кассы сотрудника хронологически (последнее внизу).
    Показываются движения ПОСЛЕ последней инкассации «под ноль» (просьба
    владельца 07.08.2026); если такой не было — последние limit движений.
    Возвращает (касса, число движений, секция)."""
    cash = db.cash_on_hand(u["id"])
    moves, since = db.cash_movements_since_zero(u["id"])
    if since is None:
        moves = moves[:limit]
    rows = []
    for op, amt in reversed(moves):
        try:
            d = datetime.fromisoformat(op["ts"]).strftime("%d.%m.%Y %H:%M")
        except ValueError:
            d = op["ts"]
        sign = "+" if amt > 0 else "−"
        # Сумму из описания убираем — она уже показана в колонке «Сумма»
        what = _AMOUNT_IN_SUMMARY_RE.sub("", op["summary"], count=1).strip()
        rows.append([d, f"{sign}{fmt_num(abs(amt))}", what])
    if since:
        try:
            since_str = datetime.fromisoformat(since).strftime("%d.%m.%Y")
        except ValueError:
            since_str = since
        title = f"{u['name']} — движения после инкассации {since_str} (последнее внизу)"
        empty = "движений после инкассации ещё не было"
    else:
        title = f"{u['name']} — движения (последнее внизу)"
        empty = "движений по кассе ещё не было"
    sec = {"title": title,
           "headers": ["Дата", "Сумма", "Операция"],
           "rows": rows or [["—", "—", empty]],
           "widths": [30, 26, 126],
           "footer": f"Сейчас на руках: {money(cash)}"}
    return cash, len(moves), sec


async def _send_cash_pdf(message, target=None):
    """Касса PDF-файлом (просьба владельца 07.08.2026: «не список, а сразу
    PDF»). target — один сотрудник, None — все кассы одним файлом."""
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    if target is not None:
        cash, n_moves, sec = _cash_section(target, limit=20)
        if not n_moves and not cash:
            await message.reply_text(
                f"💰 Касса — {esc(target['name'])}: 0 сом, новых движений нет "
                "(всё сдано либо движений ещё не было).",
                parse_mode="HTML")
            return
        pdf = generate_report_pdf(
            "КАССА СОТРУДНИКА",
            f"ОсОО «ВЕТОП» · {target['name']} · на {date_str}", [sec])
        # safe_filename чистит имя БЕЗ расширения — точку «.pdf» она съедает,
        # и телефон не открывал файл (скриншот владельца 07.08.2026)
        fname = safe_filename(
            f"касса_{target['name']}_{date_str.replace('.', '')}") + ".pdf"
        await message.reply_document(
            document=InputFile(pdf, filename=fname),
            caption=f"💰 Касса — {target['name']}: на руках {money(cash)}")
        return
    summary_rows, sections, total = [], [], 0.0
    for u in db.list_users():
        cash, n_moves, sec = _cash_section(u, limit=10)
        if not n_moves and not cash:
            continue
        mark = " (админ)" if u["role"] == "admin" else ""
        summary_rows.append([u["name"] + mark, money(cash)])
        total += cash
        sections.append(sec)
    if not sections:
        await message.reply_text("💰 Кассы пусты — вся выручка сдана.")
        return
    sections.insert(0, {"title": "Наличные на руках",
                        "headers": ["Сотрудник", "На руках"],
                        "rows": summary_rows, "widths": [120, 62],
                        "footer": f"Всего в кассах: {money(total)}"})
    pdf = generate_report_pdf("КАССЫ СОТРУДНИКОВ",
                              f"ОсОО «ВЕТОП» · на {date_str}", sections)
    await message.reply_document(
        document=InputFile(pdf, filename=f"кассы_{date_str.replace('.', '')}.pdf"),
        caption=f"💰 В кассах всего: {money(total)}")


def _match_employee(arg: str, users):
    """Сотрудник по имени из аргумента (/cash Данияр): регистр не важен,
    небольшие опечатки прощаются; неоднозначность = не найден (кнопки)."""
    a = arg.lower()
    for u in users:
        if u["name"].lower() == a:
            return u
    sub = [u for u in users if a in u["name"].lower()]
    if len(sub) == 1:
        return sub[0]
    names = {u["name"].lower(): u for u in users}
    close = difflib.get_close_matches(a, list(names), n=1, cutoff=0.7)
    return names[close[0]] if close else None


async def cash_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    if is_admin(actor):
        users = db.list_users()
        employees = [u for u in users if u["role"] != "admin"]
        # /cash Данияр — сразу PDF этого сотрудника; /cash все — общий PDF
        arg = " ".join(context.args).strip() if context.args else ""
        if arg:
            if arg.lower() in ("все", "всех", "all"):
                await _send_cash_pdf(update.message)
                return
            u = _match_employee(arg, users)
            if u is not None:
                await _send_cash_pdf(update.message, u)
                return
            # имя не распознали — покажем кнопки выбора
        # Кнопки: каждый сотрудник по отдельности + все сразу
        # (просьба владельца 21.07.2026).
        if not employees:
            await _send_cash_pdf(update.message)
            return
        payload = {"kind": "pick_cash", "user_id": actor["id"],
                   "chat_id": update.effective_chat.id}
        token = new_pending(payload)
        kb = [[InlineKeyboardButton(f"👤 {u['name']}",
                                    callback_data=f"pc:{token}:{u['id']}")]
              for u in employees]
        kb.append([InlineKeyboardButton("👥 Все сразу", callback_data=f"pc:{token}:all")])
        kb.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
        await update.message.reply_text("Чью кассу показать?",
                                        reply_markup=InlineKeyboardMarkup(kb))
        return
    cash = db.cash_on_hand(actor["id"])
    await update.message.reply_text(
        f"💰 Ваша касса: <b>{money(cash)}</b>\n"
        f"Сдать выручку: напишите «сдал {fmt_num(cash) if cash > 0 else '50000'}»",
        parse_mode="HTML")


# ---------- Возврат товара ----------

def _return_purchases(p) -> dict:
    """История покупок клиента по позициям возврата (журнал: накладные и
    возвраты, только проведённые). {pid: {"sold", "returned", "rows"}},
    rows — [(дата, № оп., шт)] покупок, новые первыми."""
    pids = [it["product_id"] for it in p["items"] if it.get("product_id")]
    out = {pid: {"sold": 0, "returned": 0, "rows": []} for pid in pids}
    if not pids or not p.get("client_id"):
        return out
    for op, it in db.product_sales(pids, {p["wh_id"]}, {p["client_id"]}):
        h = out[it["product_id"]]
        qty = int(float(it.get("qty") or 0))
        if op["type"] == "invoice":
            h["sold"] += qty
            h["rows"].append((op["ts"][:10], op["id"], qty))
        else:
            h["returned"] += qty
    return out


def _return_purchase_check(requester, p, in_group: bool = False):
    """Возврат только того, что клиент реально покупал (предложение
    владельца 18.09.2026: Данияр оформил возврат Дорамека, которого Вика
    по журналу не брала). Сотруднику — отказ; админу — предупреждение
    (продажи до запуска бота в журнале нет — их возвращает только он).
    Возвращает (текст отказа | None, предупреждения)."""
    hist = _return_purchases(p)
    blocked, warns = [], []
    # Количество сверяется по ТОВАРУ целиком (ревизия 18.10.2026: «8 шт +
    # 8 шт» одного товара двумя строками проходило при купленных 15).
    want, seen = {}, set()
    for it in p["items"]:
        if it.get("product_id"):
            want[it["product_id"]] = want.get(it["product_id"], 0) + (it.get("qty") or 0)
    for it in p["items"]:
        pid = it.get("product_id")
        if not pid or pid in seen:
            continue
        seen.add(pid)
        h = hist[pid]
        avail = h["sold"] - h["returned"]
        label = f"{it['name']} {it['volume']}"
        if h["sold"] <= 0:
            blocked.append(f"{label} — по журналу клиент его не покупал")
        elif want[pid] > avail and in_group and not is_admin(requester):
            # В чате склада без чисел: сумма покупок клиента включает и
            # накладные владельца, которых лента не показывает (18.10.2026)
            blocked.append(f"{label} — в возврате {want[pid]} шт, по журналу "
                           f"клиент столько не покупал")
        elif want[pid] > avail:
            blocked.append(f"{label} — куплено {h['sold']} шт"
                           + (f", уже возвращено {h['returned']}" if h["returned"] else "")
                           + f"; вернуть можно не больше {max(avail, 0)}, "
                           f"а в возврате {want[pid]}")
    if not blocked:
        return None, warns
    if is_admin(requester):
        return None, ["ПО ЖУРНАЛУ НЕ СХОДИТСЯ (продажа до запуска бота?): "
                      + "; ".join(blocked) + ". Проводите, если уверены."]
    return ("❌ Возврат не принят — по журналу продаж:\n• " + "\n• ".join(blocked)
            + "\n\nВозврат товара, проданного до запуска бота или другим "
              "документом, может провести только админ."), warns


def _purchase_line(hist, it) -> str:
    """Строка «↳ куплено: …» под позицией карточки возврата — админ видит,
    что и когда клиент брал (просьба владельца 18.09.2026). С 18.10.2026
    строка стоит ПОД своей позицией (раньше все шли списком после
    позиций и при 2+ товарах было не понять, какая к какой)."""
    pid = it.get("product_id")
    if not pid:
        return ""
    h = hist[pid]
    if not h["rows"]:
        return "   ↳ покупок в журнале нет"
    parts = [f"{d[8:10]}.{d[5:7]} №{op} — {q} шт" for d, op, q in h["rows"][:4]]
    more = f" +ещё {len(h['rows']) - 4}" if len(h["rows"]) > 4 else ""
    ret = f"; уже возвращено {h['returned']}" if h["returned"] else ""
    return f"   ↳ куплено: {', '.join(parts)}{more}{ret}"


def return_summary(p) -> str:
    c = db.client_get(p["client_id"])
    lines = ["🔙 <b>Возврат товара — подтверждение</b>",
             f"🏬 Склад: <b>{esc(p['wh_name'])}</b>",
             f"👤 Клиент: <b>{esc(c['name'])}</b> (текущий долг: {money(c['debt'])})"]
    if p.get("requester_name"):
        lines.append(f"✍️ Заявка от: <b>{esc(p['requester_name'])}</b>")
    lines.append("")
    total = 0
    hist = _return_purchases(p)
    for i, it in enumerate(p["items"], 1):
        sub = it["qty"] * it["price"]
        total += sub
        box = box_prefix(it)
        special = " 💲спеццена" if it.get("special") else ""
        if it.get("sold_price"):
            special = " (по цене продажи)"
        lines.append(f"{i}. {esc(short_name(it['name']))} {esc(it['volume'])} — {box}{it['qty']} шт × "
                     f"{fmt_num(it['price'])}{special} = <b>{money(sub)}</b>")
        pl = _purchase_line(hist, it)
        if pl:
            lines.append(pl)
    lines.append("")
    lines.append(f"🔙 Сумма возврата: <b>{money(total)}</b>")
    new_debt = c["debt"] - total
    if new_debt < 0:
        lines.append(f"📊 Долг после возврата: {money(0)} (переплата {money(-new_debt)})")
    else:
        lines.append(f"📊 Долг после возврата: <b>{money(new_debt)}</b>")
    for w in p.get("warnings", []):
        lines.append(f"⚠️ {esc(w)}")
    lines += box_lines(p["items"])
    lines.append("")
    lines.append("Товар вернётся на склад, долг клиента уменьшится. Провести возврат?")
    return "\n".join(lines)


def _arrival_batch_plan(wh_id, items):
    """План партий для прихода (возврат, плюс инвентаризации): явный срок
    позиции, иначе ближайшая существующая датированная партия товара —
    товар не проваливается в партию «без срока» и остаётся виден в /expiry."""
    plan = {}
    for it in items:
        pid, qty = it.get("product_id"), it.get("qty") or 0
        if not pid or qty <= 0:
            continue
        exp = it.get("expiry")
        if not exp:
            dated = [b for b in db.product_batches_of(wh_id, pid)
                     if b["expiry"]]
            exp = dated[0]["expiry"] if dated else ""
        if exp:
            plan.setdefault((wh_id, pid), []).append((exp, qty))
    return plan


def commit_return(p):
    c = db.client_get(p["client_id"])
    if c is None:
        raise ValueError("клиент не найден — возможно, справочник сбрасывали")
    old_debt = c["debt"]
    total = sum(it["qty"] * it["price"] for it in p["items"])
    # Дельты по товару агрегируются (план партий применяется один раз)
    qty_by_pid = {}
    for it in p["items"]:
        if it.get("product_id"):
            qty_by_pid[it["product_id"]] = (qty_by_pid.get(it["product_id"], 0)
                                            + it["qty"])
    stock_deltas = [(p["wh_id"], pid, q) for pid, q in qty_by_pid.items()]
    batch_plan = _arrival_batch_plan(p["wh_id"], p["items"])
    summary = (f"Возврат: {c['name']} — {fmt_num(total)} сом "
               f"(склад {p['wh_name']})" + _debt_suffix(old_debt - total))
    extra = {
        "items": [{**{k: it[k] for k in ("name", "volume", "qty", "price",
                                         "box_qty")},
                   "product_id": it.get("product_id"),
                   "expiry": it.get("expiry")} for it in p["items"]],
        "total": total, "old_debt": old_debt,
    }
    if p.get("approver_id"):
        extra["approved_by"] = p["approver_id"]
    op_id, _ = db.commit_operation(
        p["user_id"], "return", p["wh_id"], p["client_id"], summary,
        stock_deltas, [(p["client_id"], -total)], extra,
        batch_plan=batch_plan or None)
    return op_id, c["name"], old_debt, total, summary


async def send_return_pdf(context, chat_id, client_label, p, old_debt, total):
    pdf = generate_pdf_invoice(
        client_label, p["items"], total, warehouse_name=p["wh_name"],
        doc_title="ВОЗВРАТ ТОВАРА", total_label="Сумма возврата",
        extra_totals=[("Долг до возврата", old_debt)]
        + ([("Долг после возврата", old_debt - total)]
           if old_debt - total >= 0 else
           [("Долг после возврата", 0),
            ("Переплата клиента", total - old_debt)]))
    date_str = datetime.now(BISHKEK).strftime("%d%m%Y")
    filename = f"возврат_{safe_filename(client_label)}_{date_str}.pdf"
    await context.bot.send_document(
        chat_id=chat_id, document=InputFile(pdf, filename=filename),
        caption=f"🔙 Возврат товара от {client_label}")


async def start_return(update, context, actor, data):
    wh, err = resolve_warehouse(actor, str(data.get("warehouse") or "").strip())
    if err:
        await update.message.reply_text(err, parse_mode="HTML")
        return
    if not is_admin(actor) and not wh["full_mode"]:
        await update.message.reply_text(TRANSITION_HINT)
        return
    client_name = str(data.get("client") or "").strip()
    if not client_name:
        await update.message.reply_text("Не понял, от какого клиента возврат.")
        return
    try:
        items, warnings = parse_items(data.get("items") or [],
                                       src_text=str(data.get("_src_text") or ""))
    except ValueError as e:
        await update.message.reply_text(f"⚠️ {e}")
        _note_outcome(update, f"операция НЕ создана — {str(e)[:160]}")
        return
    # Срок годности возврата, если указан («срок 11.2028») — как у прихода
    for it, raw in zip(items, data.get("items") or []):
        if isinstance(raw, dict) and raw.get("expiry"):
            exp = _norm_expiry(raw["expiry"])
            if exp:
                it["expiry"] = exp

    payload = {
        "kind": "return", "user_id": actor["id"], "chat_id": update.effective_chat.id,
        "wh_id": wh["id"], "wh_name": wh["name"],
        "client_name": client_name, "client_id": None,
        "items": items, "warnings": warnings,
    }

    async def _proceed():
        apply_return_prices(payload)
        refusal, pw = _return_purchase_check(
            actor, payload, in_group=update.effective_chat.type != "private")
        if refusal:
            await update.message.reply_text(refusal)
            _note_outcome(update, "возврат НЕ принят — клиент не покупал этот товар "
                                  "по журналу (или возвращает больше купленного)")
            return
        payload["warnings"] = list(payload.get("warnings") or []) + pw
        # Возврат уменьшает долг и увеличивает склад — проводит только админ.
        if not is_admin(actor):
            payload["approver_id"] = ADMIN_ID
            payload["requester_name"] = actor["name"]
            token = new_pending(payload, ttl=APPROVAL_TTL)
            try:
                await context.bot.send_message(
                    ADMIN_ID, return_summary(payload), parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("✅ Провести", callback_data=f"ok:{token}"),
                        InlineKeyboardButton("❌ Отклонить", callback_data=f"no:{token}"),
                    ]]))
            except Exception:
                log.exception("Не удалось отправить возврат админу")
                PENDING.pop(token, None)
                await update.message.reply_text("⚠️ Не удалось отправить админу. Попробуйте позже.")
                return
            c = db.client_get(payload["client_id"])
            await update.message.reply_text(
                f"📨 Возврат от «{esc(c['name'])}» отправлен админу на подтверждение. "
                f"Я сообщу результат.", parse_mode="HTML")
        else:
            token = new_pending(payload)
            await update.message.reply_text(return_summary(payload), parse_mode="HTML",
                                            reply_markup=confirm_kb(token))

    exact = db.client_exact(wh["id"], client_name)
    if exact:
        payload["client_id"] = exact["id"]
        await _proceed()
        return
    candidates = db.fuzzy_clients(wh["id"], client_name)
    if not candidates:
        await update.message.reply_text(
            f"❌ Клиент «{esc(client_name)}» не найден на складе «{esc(wh['name'])}». "
            f"Возврат возможен только от существующего клиента.", parse_mode="HTML")
        return
    token = new_pending(payload)
    rows = [[InlineKeyboardButton(_client_btn(actor, wh["id"], c),
                                  callback_data=f"pk:{token}:{c['id']}")]
            for c in candidates]
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
    await update.message.reply_text(
        f"Клиент «<b>{esc(client_name)}</b>» не найден на складе «{esc(wh['name'])}».\n"
        f"Возможно, вы имели в виду:",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


# ---------- Приход денег ----------

def payment_summary(p) -> str:
    c = db.client_get(p["client_id"])
    # Несколько сумм одним сообщением («13550 и 61620, можно отдельно»):
    # карточки после первой показывают долг с учётом предыдущих карточек,
    # иначе остаток в них выглядел бы неверно (сам приход считается по
    # живому долгу на момент кнопки — commit_payment).
    offset = float(p.get("debt_offset") or 0)
    old_debt = c["debt"] - offset
    remainder = old_debt - p["amount"]
    part = (f" ({p['part_i']} из {p['part_n']})"
            if p.get("part_n") and int(p["part_n"]) > 1 else "")
    # Кто принял деньги (в чью кассу): при «От Беки …» от админа карточка
    # раньше не показывала сотрудника — вопрос владельца 17.09.2026
    # «а где видно, что от имени Беки?». commit_payment пишет на user_id.
    taker = db.get_user(p["user_id"])
    taker_name = taker["name"] if taker else "?"
    lines = [
        f"💵 <b>Подтвердите приход{part}</b>",
        f"🏬 Склад: <b>{esc(p['wh_name'])}</b>",
        f"👤 Клиент: <b>{esc(c['name'])}</b>",
        f"💼 Принял деньги: <b>{esc(taker_name)}</b> (в его кассу)",
        f"⚠️ Текущий долг: {money(old_debt)}"
        + (" (с учётом карточки выше)" if offset else ""),
        f"✅ Оплата: <b>{money(p['amount'])}</b>",
    ]
    if p.get("wh_note"):
        lines.insert(2, p["wh_note"])
    if remainder <= 0:
        lines.append("🎉 Долг будет полностью погашен"
                     + (f" (переплата {money(-remainder)})" if remainder < 0 else ""))
    else:
        lines.append(f"📌 Остаток долга: <b>{money(remainder)}</b>")
    lines.append("")
    lines.append("Провести оплату?")
    return "\n".join(lines)


def payment_receipt(client_name, old_debt, amount) -> str:
    remainder = old_debt - amount
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    lines = [
        "━━━━━━━━━━━━━━━━━━━━━━━━",
        "💵 <b>ПРИХОД — ВЕТОП</b>",
        f"📅 {date_str}",
        f"👤 Контрагент: <b>{esc(client_name)}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━━━",
        f"⚠️ Долг: <b>{money(old_debt)}</b>",
        f"✅ Оплата: <b>{money(amount)}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━━━",
    ]
    if remainder <= 0:
        lines.append("🎉 Долг полностью погашен!")
        if remainder < -0.5:
            lines.append(f"↩️ Переплата: <b>{money(-remainder)}</b>")
    else:
        lines.append(f"📌 Остаток долга: <b>{money(remainder)}</b>")
    return "\n".join(lines)


def commit_payment(p):
    c = db.client_get(p["client_id"])
    old_debt = c["debt"]
    summary = (f"Приход: {c['name']} — {fmt_num(p['amount'])} сом "
               f"(склад {p['wh_name']})"
               + _debt_suffix(old_debt - p["amount"]))
    op_id, _ = db.commit_operation(
        p["user_id"], "payment", p["wh_id"], p["client_id"], summary,
        [], [(p["client_id"], -p["amount"])],
        {"amount": p["amount"], "old_debt": old_debt},
    )
    return op_id, c["name"], old_debt, summary


# Служебные слова, которые не могут быть частью имени клиента — выкидываем
# их, чтобы осталось то, как человек НАПИСАЛ имя (защита ниже).
_PAY_WORDS_RE = re.compile(
    r"\b(приход\w*|оплат\w*|заплат\w*|плат\w*|погас\w*|внес\w*|внёс|сдал\w*|"
    r"верн\w*|долг\w*|сом\w*|тысяч\w*|штук\w*|склад\w*|клиент\w*|"
    r"джарвис|от|за|на|мне|нам|ему|её|его|и|в|с)\b", re.IGNORECASE)


def _text_name_hint(src_text: str) -> str:
    """Имя клиента так, как его написал человек: без чисел и служебных слов.

    Дефис внутри слова сохраняется — «Кара-Балта» есть в именах клиентов.
    """
    t = re.sub(r"[\d'’`«»\"().,;:!?]+", " ", str(src_text or ""))
    words = (w.strip("-–—") for w in _PAY_WORDS_RE.sub(" ", t).split())
    return " ".join(w for w in words if w)


def _name_traceable(src_text: str, name: str) -> bool:
    """Есть ли имя клиента в самом сообщении (хотя бы одним словом).

    Защита от подмены имени моделью: 16.08.2026 «Ден Каракол 41'500»
    (клиент Бишкека) превратилось в оплату другого клиента «Данияр
    Алышбаев» на складе Каракол — бот показал готовую карточку, деньги
    ушли бы не туда. Сравнение нечёткое: голосовые распознаются с
    ошибками («Осон Токмон» → «Асан Токмок» — это нормально).
    """
    if not str(src_text or "").strip():
        return True                       # фото или голос без текста — не с чем сверять
    words = [w for w in re.findall(r"[^\W\d_]+", src_text.lower()) if len(w) >= 3]
    parts = [w for w in re.findall(r"[^\W\d_]+", str(name).lower()) if len(w) >= 3]
    if not parts or not words:
        return True                       # сверять нечего — не мешаем работать
    # Совпадение только по «общему» слову (город, байке, уулу, ит базар)
    # именем не считается: «Асан Токмок» не прослеживает «Динислам Токмок»
    # (ревизия 06.09.2026). Если имя целиком из общих слов — как раньше.
    own = [pt for pt in parts if pt not in GENERIC_NAME_WORDS] or parts
    return any(_word_alike(w, part) for part in own for w in words)


# Слова, которые встречаются в именах многих клиентов и сами по себе
# клиента не определяют (города, обращения): по ним имя не «прослеживается».
GENERIC_NAME_WORDS = {
    "бишкек", "каракол", "карабалта", "кара", "балта", "манас", "токмок",
    "ош", "талас", "нарын", "джалал", "абад", "кант", "сокулук", "беловодское",
    "беловодск", "ананьево", "чолпон", "ата", "балыкчы", "кочкор", "тюп",
    "кемин", "иссык", "куль", "кербен", "баткен", "узген", "кара-балта",
    "байке", "уулу", "кызы", "эже", "апа", "агай", "эжей", "ит", "базар",
    "магазин", "аптека", "ветаптека", "ферма", "ип", "осоо",
}


def _word_alike(w: str, part: str) -> bool:
    """Одно ли это слово с поправкой на ошибки распознавания.

    Ошибка распознавания длину слова почти не меняет («Осон» → «Асан»),
    а вот раздувание короткого имени в чужое длинное («Ден» → «Данияр»)
    — меняет: поэтому близким словам одной длины хватает меньшего сходства.
    """
    if w == part or w[:4] == part[:4]:
        return True
    ratio = difflib.SequenceMatcher(None, w, part).ratio()
    return ratio >= 0.7 or (abs(len(w) - len(part)) <= 1 and ratio >= 0.5)


def _name_covered(hint: str, name: str) -> bool:
    """Все ли слова имени клиента есть в том, что написал человек.

    Нужно перед подменой клиента: «Ден Каракол» покрывает клиента
    «Ден Каракол» целиком, а одно слово «Каракол» из ответа на уточняющий
    вопрос — нет, и подставлять по нему чужого клиента нельзя.
    """
    words = [w for w in re.findall(r"[^\W\d_]+", hint.lower()) if len(w) >= 3]
    parts = [w for w in re.findall(r"[^\W\d_]+", str(name).lower()) if len(w) >= 3]
    if not parts or not words:
        return False
    return all(any(_word_alike(w, part) for w in words) for part in parts)


def _client_mismatch_msg(hint: str, guess_name: str, wh_name: str, what: str) -> str:
    """Отказ, когда модель подставила клиента, которого в сообщении нет."""
    seen = (f"В сообщении я вижу «<b>{esc(hint)}</b>», но такого клиента в базе нет. "
            if hint and len(hint) <= 40 else "")
    return (f"🤔 {seen}Похоже, я мог перепутать клиента с "
            f"«<b>{esc(guess_name)}</b>» (склад «{esc(wh_name)}»), поэтому {what} "
            f"не провожу.\nНапишите имя клиента точно, как в справочнике — "
            f"посмотреть его можно командой /clients.")


def _client_guess_blocked(data, client) -> bool:
    """Клиента, которого нет в сообщении, трогать нельзя.

    Правило проекта после инцидента 16.08.2026: любое место, где клиент
    берётся из имени от ИИ, обязано пройти сверку с текстом человека.
    Здесь (замена и дополнение накладной) молча подменять клиента нечем —
    операция просто не проводится.
    """
    return client is not None and not _name_traceable(
        str(data.get("_src_text") or ""), client["name"])


def _client_by_text(actor, hint: str):
    """Клиент по тому, что человек написал сам (без правок ИИ).

    Возвращает (клиент, склад) только при ЕДИНСТВЕННОМ совпадении среди
    складов, где сотрудник вправе проводить операции; иначе (None, None).
    """
    if len(hint) < 3:
        return None, None
    found = []
    for wh in db.operable_warehouses(actor):
        c = db.client_exact(wh["id"], hint)
        if c and not any(x[0]["id"] == c["id"] for x in found):
            found.append((c, wh))
    return found[0] if len(found) == 1 else (None, None)


def _payment_amounts(data) -> list:
    """Суммы прихода из ответа модели: обычно одна ("amount"), но клиент
    может попросить провести несколько отдельно («13550 и 61620») —
    тогда модель отдаёт "amounts" списком (инцидент 27.08.2026: вторая
    сумма молча терялась). Кривые и неположительные значения выкидываются.
    """
    out = []
    raw = data.get("amounts")
    if isinstance(raw, (list, tuple)):
        for a in raw:
            try:
                v = float(a)
            except (TypeError, ValueError):
                continue
            if v > 0 and _money_ok(v):
                out.append(v)
    if not out:
        try:
            v = float(data.get("amount") or 0)
        except (TypeError, ValueError):
            v = 0
        if v > 0 and _money_ok(v):
            out = [v]
    return out[:10]                       # страховка от бреда модели


async def start_payment(update, context, actor, data):
    wh, err = resolve_warehouse(actor, str(data.get("warehouse") or "").strip())
    if err:
        await update.message.reply_text(err, parse_mode="HTML")
        return
    client_name = str(data.get("client") or "").strip()
    amounts = _payment_amounts(data)
    if not client_name or not amounts:
        await update.message.reply_text("Не понял клиента или сумму. Пример: «Асан приход 5000».")
        return
    amount = amounts[0]

    exact = db.client_exact(wh["id"], client_name)
    wh_note = ""
    # В чате склада — только склад чата (ревизия 18.10.2026): карточка с
    # долгом клиента ДРУГОГО склада (в т.ч. со скрытыми долгами) уходила бы
    # в общий чат. В личке — поиск по другим складам, как раньше.
    in_group = update.effective_chat is not None \
        and update.effective_chat.type != "private"
    if exact is None and not in_group:
        # Клиента на названном складе нет, а на ДРУГОМ операбельном складе
        # он есть ровно один (модель взяла склад из истории диалога:
        # 20.09.2026 «Дадажанов Фахридин 120'000» после фраз про Каракол
        # ушло на Каракол, клиент — Бишкека) — склад берём по клиенту,
        # в карточке говорим об этом. Сотруднику — только полные склады.
        found = []
        for w2 in db.operable_warehouses(actor):
            if w2["id"] == wh["id"] or (not is_admin(actor) and not w2["full_mode"]):
                continue
            c2 = db.client_exact(w2["id"], client_name)
            if c2:
                found.append((c2, w2))
        if len(found) == 1:
            wh_note = (f"⚠️ Склад взят по клиенту: «{esc(found[0][1]['name'])}» "
                       f"(на «{esc(wh['name'])}» такого клиента нет)")
            log.warning("Оплата: склад «%s» заменён на «%s» — клиент «%s» есть "
                        "только там", wh["name"], found[0][1]["name"], client_name)
            exact, wh = found[0]
    # Имя, которого в сообщении нет, — верить ему нельзя (см. _name_traceable).
    src_text = str(data.get("_src_text") or "")
    if exact and not _name_traceable(src_text, exact["name"]):
        hint = _text_name_hint(src_text)
        alt, alt_wh = _client_by_text(actor, hint)
        if alt and alt["id"] == exact["id"]:
            pass                       # это тот же клиент — работаем как обычно
        elif alt and _name_covered(hint, alt["name"]):
            # Написанное человеком имя нашлось целиком — оно и главнее
            log.warning("Оплата: имя «%s» заменено моделью на «%s» — "
                        "беру клиента из текста", hint, exact["name"])
            exact, wh = alt, alt_wh
        else:
            await update.message.reply_text(
                _client_mismatch_msg(hint, exact["name"], wh["name"], "оплату"),
                parse_mode="HTML")
            _note_outcome(update, "приход НЕ проведён — клиент не найден, "
                                  "попросил написать имя точно")
            return

    if not is_admin(actor) and not wh["full_mode"]:
        await update.message.reply_text(TRANSITION_HINT)
        return

    payload = {
        "kind": "payment", "user_id": actor["id"], "chat_id": update.effective_chat.id,
        "wh_id": wh["id"], "wh_name": wh["name"],
        "client_name": client_name, "client_id": None, "amount": amount,
    }
    if wh_note:
        payload["wh_note"] = wh_note
    if len(amounts) > 1:
        payload["amounts"] = amounts      # для пути с кнопками выбора клиента

    if exact:
        payload["client_id"] = exact["id"]
        payload.pop("amounts", None)
        # Несколько сумм — отдельная карточка на каждую (просьба владельца
        # 27.08.2026: «можно отдельно» проводило только первую).
        offset = 0.0
        for i, amt in enumerate(amounts, 1):
            pay = dict(payload)
            pay["amount"] = amt
            if len(amounts) > 1:
                pay["debt_offset"] = offset
                pay["part_i"], pay["part_n"] = i, len(amounts)
            token = new_pending(pay)
            await update.message.reply_text(payment_summary(pay), parse_mode="HTML",
                                            reply_markup=confirm_kb(token))
            offset += amt
        return

    candidates = db.fuzzy_clients(wh["id"], client_name)
    if not candidates and in_group:
        await update.message.reply_text(
            f"❌ Клиент «{esc(client_name)}» не найден на складе «{esc(wh['name'])}». "
            f"Если он на другом складе — напишите мне в личку.", parse_mode="HTML")
        _note_outcome(update, f"приход НЕ проведён — клиента «{client_name}» нет "
                              f"на складе чата «{wh['name']}»")
        return
    if not candidates:
        # На этом складе похожих нет — ищем по ДРУГИМ операбельным складам
        # сотрудника (инцидент 18.09.2026: «Чолпон Аалиева» на Бишкеке —
        # отказ, хотя похожий клиент мог лежать на другом складе). Кнопка
        # переключит склад заявки (alt_whs проверяется в pk). Сотруднику —
        # только склады в полном учёте: на черновичном оплата всё равно
        # запрещена.
        alt = []
        for w2 in db.operable_warehouses(actor):
            if w2["id"] == wh["id"] or (not is_admin(actor) and not w2["full_mode"]):
                continue
            for c in db.fuzzy_clients(w2["id"], client_name):
                alt.append((c, w2))
        if not alt:
            extra = ""
            if data.get("_by_admin"):
                # Операция шла «за сотрудника» — админ должен это видеть:
                # клиент мог быть на складе, куда сотруднику нельзя.
                whs_txt = ", ".join(w["name"] for w in db.operable_warehouses(actor)) or "—"
                elsewhere = [w["name"] for w in db.all_warehouses()
                             if db.client_exact(w["id"], client_name)
                             and not db.can_use_warehouse(actor, w["id"])]
                extra = (f"\n\n⚠️ Операция шла от имени сотрудника "
                         f"<b>{esc(actor['name'])}</b> (склады: {esc(whs_txt)}).")
                if elsewhere:
                    extra += (f" Клиент есть на складе «{esc(elsewhere[0])}», куда "
                              f"{esc(actor['name'])} проводить не может. Если деньги "
                              f"принимали вы сами — напишите без имени сотрудника.")
            await update.message.reply_text(
                f"❌ Клиент «{esc(client_name)}» не найден на складе «{esc(wh['name'])}» "
                f"(и похожих на других складах нет). Приход можно принять только от "
                f"существующего клиента.\nПроверить по всем складам: "
                f"/client {esc(client_name.split()[0])}" + extra,
                parse_mode="HTML")
            _note_outcome(update, f"приход НЕ проведён — клиента «{client_name}» "
                                  f"нет ни на одном складе")
            return
        alt = alt[:6]
        payload["alt_whs"] = sorted({w2["id"] for _c, w2 in alt})
        token = new_pending(payload)
        rows = [[InlineKeyboardButton(f"{_client_btn(actor, w2['id'], c)} — {w2['name']}",
                                      callback_data=f"pk:{token}:{c['id']}")]
                for c, w2 in alt]
        rows.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
        await update.message.reply_text(
            f"Клиент «<b>{esc(client_name)}</b>» не найден на складе «{esc(wh['name'])}».\n"
            f"Похожие есть на других складах — это он?",
            parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
        _note_outcome(update, f"приход НЕ проведён — клиента «{client_name}» нет на "
                              f"складе «{wh['name']}», показаны похожие с других "
                              f"складов кнопками")
        return
    token = new_pending(payload)
    rows = [[InlineKeyboardButton(_client_btn(actor, wh["id"], c),
                                  callback_data=f"pk:{token}:{c['id']}")]
            for c in candidates]
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
    await update.message.reply_text(
        f"Клиент «<b>{esc(client_name)}</b>» не найден на складе «{esc(wh['name'])}».\n"
        f"Возможно, вы имели в виду:",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
    _note_outcome(update, f"клиент «{client_name}» точно не найден — показаны "
                          f"похожие кнопками, приход ещё НЕ проведён")


# ---------- Перемещение / приход товара ----------

# Дата отгрузки в тексте накладной (21.10.2026, «делай» владельца: товар
# уехал 13.10, накладную выписали 21.10): «накладная от 13.10: …»,
# «отгружено 13.10.2026», «дата отгрузки 13.10». Разбирается кодом, без ИИ.
SHIP_DATE_RE = re.compile(
    r"(?:накладн\w*\s+от|отгру[жз]\w*|дата\s+отгрузки)\s*:?\s*"
    r"(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?(?![.\d]*\d{2}:\d{2})",
    re.IGNORECASE)
SHIP_DATE_MAX_DAYS = int(os.environ.get("SHIP_DATE_MAX_DAYS", "30"))


def _parse_ship_date(text: str):
    """Ищет дату отгрузки в тексте. Возвращает (iso «ГГГГ-ММ-ДД» | None,
    предупреждение | ""). Дата не в будущем и не старше SHIP_DATE_MAX_DAYS
    дней — чтобы опечатка «13.01» не улетела в январь."""
    m = SHIP_DATE_RE.search(text or "")
    if not m:
        return None, ""
    d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
    today = datetime.now(BISHKEK).date()
    year = today.year if not y else (int(y) + 2000 if len(y) == 2 else int(y))
    try:
        dt = date(year, mo, d)
    except ValueError:
        return None, f"⚠️ Дата отгрузки «{m.group(0).strip()}» не разобрана — накладная без неё."
    if not y and dt > today and today.month == 1 and mo == 12:
        dt = date(year - 1, mo, d)     # «от 28.12» в январе — прошлый год
    if dt > today:
        return None, f"⚠️ Дата отгрузки {dt.strftime('%d.%m.%Y')} в будущем — накладная без неё."
    if (today - dt).days > SHIP_DATE_MAX_DAYS:
        return None, (f"⚠️ Дата отгрузки {dt.strftime('%d.%m.%Y')} старше "
                      f"{SHIP_DATE_MAX_DAYS} дней — накладная без неё. Если дата верна, "
                      f"проведите накладную и напишите «накладная №N отгружена "
                      f"{dt.strftime('%d.%m.%Y')}».")
    return dt.isoformat(), ""


def ship_date_text(iso) -> str:
    """«13.10.2026» из «2026-10-13» (пусто — пустая строка)."""
    if not iso:
        return ""
    try:
        return date.fromisoformat(str(iso)).strftime("%d.%m.%Y")
    except ValueError:
        return str(iso)


SHIP_SET_RE = re.compile(
    r"^\s*накладн\w*\s*№?\s*(\d{1,7})\s+(?:отгру[жз]\w*|от)\s+"
    r"(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\s*\.?\s*$", re.IGNORECASE)


async def ship_date_reply(update, actor, text: str) -> bool:
    """«накладная №1231 отгружена 13.10» — задать дату отгрузки уже
    проведённой накладной (админ; сотрудник — только своей). Без ИИ."""
    m = SHIP_SET_RE.match(text or "")
    if not m:
        return False
    if update.effective_chat is None or update.effective_chat.type != "private":
        return False
    op_id = int(m.group(1))
    op = db.get_operation(op_id)
    if op is None or op["type"] != "invoice":
        await update.message.reply_text(f"Накладной №{op_id} в журнале нет.")
        return True
    if op["status"] != "done":
        await update.message.reply_text(f"Накладная №{op_id} отменена — дату не меняю.")
        return True
    if not is_admin(actor) and op["user_id"] != actor["id"]:
        await update.message.reply_text("Дату отгрузки чужой накладной меняет только админ.")
        return True
    iso, warn = _parse_ship_date("отгружено " + text[m.start(2):])
    if warn and not is_admin(actor):
        await update.message.reply_text(warn)
        return True
    if iso is None and is_admin(actor):
        # Админу окно 30 дней не указ — он чинит старые накладные осознанно
        d, mo, y = int(m.group(2)), int(m.group(3)), m.group(4)
        today = datetime.now(BISHKEK).date()
        year = today.year if not y else (int(y) + 2000 if len(y) == 2 else int(y))
        try:
            dt = date(year, mo, d)
        except ValueError:
            await update.message.reply_text(warn or "Не понял дату.")
            return True
        if dt > today:
            await update.message.reply_text(warn)
            return True
        iso = dt.isoformat()
    db.op_set_ship_date(op_id, iso)
    c = db.client_get(op["client_id"]) if op["client_id"] else None
    await update.message.reply_text(
        f"🚚 Накладная №{op_id}" + (f" ({esc(c['name'])})" if c else "")
        + f": дата отгрузки <b>{ship_date_text(iso)}</b>. В отчётах, /sales и акте "
          f"сверки она теперь считается этим днём; выписана {op['ts'][8:10]}."
          f"{op['ts'][5:7]}.{op['ts'][:4]}.", parse_mode="HTML")
    return True


def _norm_expiry(raw) -> str:
    """«11/28», «11.28», «до 12.2027» -> "MM.YYYY"; непонятное -> ""."""
    m = re.search(r"(\d{1,2})\s*[./-]\s*(\d{2,4})", str(raw or ""))
    if not m:
        return ""
    mm, year = int(m.group(1)), int(m.group(2))
    if not 1 <= mm <= 12:
        return ""
    if year < 100:
        year += 2000
    if not 2000 <= year <= 2099:
        return ""
    return f"{mm:02d}.{year}"


def _wrong_expiry_warnings(p):
    """Явно названный срок, которого нет среди партий склада-источника, —
    почти всегда опечатка (инцидент 22.08.2026: «Пенстоп 100 мл 3 к 06/28»
    списал с Бишкека несуществующую партию 06.2028 в минус, а на Кара-Балту
    товар лёг с неверным сроком). Не блокируем — предупреждаем в карточке,
    чтобы подтверждающий увидел ДО кнопки. Срок из ответа на вопрос бота
    (expiry_asked) не проверяем — товар на источнике лежит без срока,
    это штатный путь."""
    out = []
    # Списание (06.09.2026): тот же класс ошибки — явный срок, которого нет
    # на складе, создавал партию-призрак молча.
    if p.get("kind") == "writeoff":
        src_wh, src_name = p.get("wh_id"), p.get("wh_name")
    else:
        src_wh, src_name = p.get("from_wh_id"), p.get("from_wh_name")
    if not src_wh:
        return out
    for it in p["items"]:
        exp = it.get("expiry")
        if not it.get("product_id") or not exp or it.get("expiry_asked"):
            continue
        bq = db.batch_qty(src_wh, it["product_id"], exp)
        if bq >= it["qty"]:
            continue
        batches = db.product_batches_of(src_wh, it["product_id"])
        listed = ", ".join(f"{b['expiry'] or 'без срока'} — {b['qty']} шт"
                           for b in batches) or "партий нет"
        if bq <= 0:
            out.append(f"{it['name']} {it['volume']}: на складе "
                       f"«{src_name}» НЕТ партии со сроком {exp}. "
                       f"Партии сейчас: {listed}. Проверьте срок — похоже "
                       f"на опечатку!")
        else:
            out.append(f"{it['name']} {it['volume']}: в партии {exp} на "
                       f"складе «{src_name}» только {bq} шт из "
                       f"{it['qty']} — в минус партия не уйдёт, такая "
                       f"операция не проводится. Партии сейчас: {listed}.")
    return out


# Несуществующий срок при перемещении/списании (25.09.2026, решение
# владельца): сотруднику — отказ на 1-й и 2-й попытке, на 3-й одинаковой
# карточка проходит с пометкой; админу — отказ один раз, 2-я проходит.
EXPIRY_ATTEMPTS_KEY = "wrong_expiry_attempts"
EXPIRY_ATTEMPT_WINDOW = 3600          # попытки считаются в течение часа
EXPIRY_ATTEMPTS_ADMIN = 2
EXPIRY_ATTEMPTS_STAFF = 3


def _missing_expiry_items(p):
    """Позиции с явно названным сроком, которого НЕТ на складе-источнике,
    хотя датированные партии у товара там есть (почти всегда опечатка).
    Товар, лежащий только «без срока», сюда не попадает — там названный
    срок штатный (переносится на получателя), остаётся предупреждение."""
    if p.get("kind") == "writeoff":
        src_wh = p.get("wh_id")
    else:
        src_wh = p.get("from_wh_id")
    out = []
    if not src_wh:
        return out
    for it in p["items"]:
        exp = it.get("expiry")
        pid = it.get("product_id")
        if not pid or not exp or it.get("expiry_asked"):
            continue
        if db.batch_qty(src_wh, pid, exp) > 0:
            continue
        batches = db.product_batches_of(src_wh, pid)
        if any(b["expiry"] for b in batches):
            out.append((it, batches))
    return out


def _short_expiry_items(p):
    """Позиции с явным сроком, партия которого на складе-источнике ЕСТЬ, но
    её меньше, чем в строке (с учётом строк выше с тем же сроком). Такое
    перемещение/списание не проводим (29.10.2026, «никаких призраков»):
    раньше остаток уходил минусом в датированную партию — это и есть
    призрак. Срок из ответа на вопрос бота (expiry_asked) не проверяем.
    Возвращает [(позиция, в партии, нужно), ...]."""
    src_wh = p.get("wh_id") if p.get("kind") == "writeoff" else p.get("from_wh_id")
    out = []
    if not src_wh:
        return out
    used = {}
    for it in p["items"]:
        exp, pid = it.get("expiry"), it.get("product_id")
        if not pid or not exp or it.get("expiry_asked"):
            continue
        total = db.batch_qty(src_wh, pid, exp)
        if total <= 0:
            continue        # партии нет вовсе — это _expiry_attempt_gate
        have = total - used.get((pid, exp), 0)
        used[(pid, exp)] = used.get((pid, exp), 0) + it["qty"]
        if have < it["qty"]:
            out.append((it, max(have, 0), it["qty"]))
    return out


def _short_expiry_text(p, short) -> str:
    src_name = p.get("wh_name") if p.get("kind") == "writeoff" \
        else p.get("from_wh_name")
    lines = [f"• {esc(it['name'])} {esc(it['volume'])}: в партии {esc(it['expiry'])} "
             f"на складе «{esc(src_name)}» только {have} шт, а нужно {need}"
             for it, have, need in short]
    return ("❌ Не провожу — партии не хватает, в минус партия не уходит "
            "(призраков больше не делаем):\n" + "\n".join(lines) +
            "\n\nНапишите две строки с разными сроками (сколько из какой "
            "партии) или уберите срок — я спрошу партию кнопками.")


def _expiry_attempt_gate(actor, p):
    """Считает попытки с несуществующим сроком. Возвращает (текст отказа,
    None) — операцию не создавать; или (None, пометка) — пропускаем
    (пометка пуста, если ошибочных сроков нет). Счётчик — в settings
    (переживает деплой), ключ: сотрудник + склад + товар + срок."""
    bad = _missing_expiry_items(p)
    if not bad:
        return None, ""
    src_wh = p["wh_id"] if p.get("kind") == "writeoff" else p["from_wh_id"]
    src_name = p["wh_name"] if p.get("kind") == "writeoff" \
        else p["from_wh_name"]
    limit = EXPIRY_ATTEMPTS_ADMIN if is_admin(actor) else EXPIRY_ATTEMPTS_STAFF
    now = time.time()
    try:
        store = json.loads(db.get_setting(EXPIRY_ATTEMPTS_KEY) or "{}")
    except (ValueError, TypeError):
        store = {}
    store = {k: v for k, v in store.items()
             if isinstance(v, list) and len(v) == 2
             and now - v[1] < EXPIRY_ATTEMPT_WINDOW}
    keys, lines, counts = [], [], []
    for it, batches in bad:
        k = f"{actor['id']}:{src_wh}:{it['product_id']}:{it['expiry']}"
        cnt = store.get(k, [0, now])[0] + 1
        store[k] = [cnt, now]
        keys.append(k)
        counts.append(cnt)
        if db.can_view_warehouse(actor, src_wh):
            listed = ", ".join(f"{b['expiry'] or 'без срока'} — {b['qty']} шт"
                               for b in batches)
            lines.append(f"• {it['name']} {it['volume']}: срока {it['expiry']} "
                         f"НЕТ. Есть партии: {listed}")
        else:
            # Чужой склад (ревизия 18.10.2026): партии и остатки не
            # показываем — сотрудник без доступа мог так опрашивать
            # любой склад по любому товару.
            lines.append(f"• {it['name']} {it['volume']}: срока {it['expiry']} "
                         f"НЕТ на складе «{src_name}» (партии уточните у админа)")
    n = min(counts)
    passed = n >= limit
    if passed:
        for k in keys:
            store.pop(k, None)
    db.set_setting(EXPIRY_ATTEMPTS_KEY, json.dumps(store))
    if passed:
        return None, (f"ВНИМАНИЕ: названного срока на складе «{src_name}» нет — "
                      f"отправлено {n}-й раз, пропускаю. Проверьте перед "
                      f"проведением!")
    left = limit - n
    msg = [f"❌ Не провожу: на складе «{esc(src_name)}» нет названного "
           f"срока.", *[esc(x) for x in lines], "",
           "Проверьте срок на упаковке и напишите заново с правильным сроком."]
    if left == 1:
        msg.append(f"⚠️ Это попытка {n}. Если срок ТОЧНО верный — отправьте "
                   f"то же сообщение ещё раз, и я его пропущу.")
    else:
        msg.append(f"(попытка {n} из {limit})")
    return "\n".join(msg), None


def transfer_summary(p) -> str:
    header = "📦 <b>Приход товара</b>" if not p["from_wh_id"] else "📦 <b>Перемещение товара</b>"
    lines = [header]
    if p.get("requester_name"):
        lines.append(f"✍️ Заявка от: <b>{esc(p['requester_name'])}</b>")
    if p["from_wh_id"]:
        lines.append(f"🏬 Со склада: <b>{esc(p['from_wh_name'])}</b>")
    lines.append(f"🏬 На склад: <b>{esc(p['wh_name'])}</b>")
    lines.append("")
    for i, it in enumerate(p["items"], 1):
        box = box_prefix(it)
        exp = f" · срок {it['expiry']}" if it.get("expiry") else ""
        lines.append(f"{i}. {esc(short_name(it['name']))} {esc(it['volume'])} — {box}{it['qty']} шт{exp}")
    warns = list(p["warnings"])
    if p["from_wh_id"]:
        for it in p["items"]:
            if it.get("product_id"):
                have = db.stock_qty(p["from_wh_id"], it["product_id"])
                if have < it["qty"]:
                    warns.append(f"{it['name']} {it['volume']}: на складе «{p['from_wh_name']}» "
                                 f"{have} шт, перемещаете {it['qty']} шт")
        warns += _wrong_expiry_warnings(p)
    if warns:
        lines.append("")
        for w in warns:
            lines.append(f"⚠️ {esc(w)}")
    lines += box_lines(p["items"])
    lines.append("")
    lines.append("Провести?")
    return "\n".join(lines)


async def send_transfer_pdf(context, chat_id, p, op_id, summary, caption=None):
    """PDF прихода/перемещения: позиции, количества, сроки годности."""
    rows, total = [], 0
    for it in p["items"]:
        box = box_prefix(it)
        rows.append([it["name"], it["volume"], f"{box}{it['qty']} шт",
                     it.get("expiry") or "—"])
        total += it["qty"]
    if p.get("from_wh_id"):
        title = "ПЕРЕМЕЩЕНИЕ ТОВАРА"
        where = f"{p['from_wh_name']} → {p['wh_name']}"
    else:
        title = "ПРИХОД ТОВАРА"
        where = f"склад «{p['wh_name']}»"
    now = datetime.now(BISHKEK)
    pdf = generate_report_pdf(
        title,
        f"ОсОО «ВЕТОП» · {where} · {now.strftime('%d.%m.%Y %H:%M')} · "
        f"операция №{op_id}",
        [{"headers": ["Товар", "Фасовка", "Количество", "Срок годности"],
          "rows": rows, "widths": [82, 26, 32, 27], "numbered": True,
          "footer": f"Итого: {len(rows)} позиций · {fmt_num(total)} шт"}],
        # Коробки внизу отчёта (просьба владельца 16.08.2026); общее число
        # штук уже стоит в строке «Итого» — здесь только коробки и места
        footer=box_note_text(p["items"], with_total=False))
    await context.bot.send_document(
        chat_id=chat_id,
        document=InputFile(pdf, filename=(
            f"приход_{safe_filename(p['wh_name'])}_"
            f"{now.strftime('%d%m%Y_%H%M')}.pdf")),
        caption=caption or f"📦 {summary} (операция №{op_id})",
        parse_mode="HTML" if caption else None)


def commit_transfer(p):
    # Дельты по товару агрегируются (товар мог идти несколькими строками с
    # разными сроками). План партий: у перемещения src_batches (выбор партии
    # или FEFO-раскладка из _finish_transfer) списывает конкретные партии
    # источника И переносит их сроки на склад-получатель; у прихода извне
    # срок позиции ложится партией получателя.
    dest, src, plan = {}, {}, {}
    for it in p["items"]:
        pid = it.get("product_id")
        if not pid:
            continue
        dest[pid] = dest.get(pid, 0) + it["qty"]
        if p["from_wh_id"]:
            src[pid] = src.get(pid, 0) + it["qty"]
        rows = it.get("src_batches")
        if rows is None:
            rows = [(it["expiry"], it["qty"])] if it.get("expiry") else []
        if p["from_wh_id"]:
            for exp, q_ in rows:
                plan.setdefault((p["from_wh_id"], pid), []).append((exp, q_))
        # Получателю срок позиции важнее партий источника: сотрудник мог
        # назвать его в ответ на вопрос бота, а на источнике товар лежал
        # без срока — уезжает он уже со сроком.
        dest_rows = [(it["expiry"], it["qty"])] if it.get("expiry") else rows
        for exp, q_ in dest_rows:
            if exp:
                plan.setdefault((p["wh_id"], pid), []).append((exp, q_))
    stock_deltas = [(p["wh_id"], pid, q) for pid, q in dest.items()]
    stock_deltas += [(p["from_wh_id"], pid, -q) for pid, q in src.items()]
    n = len(p["items"])
    if p["from_wh_id"]:
        summary = f"Перемещение: {p['from_wh_name']} → {p['wh_name']} ({n} поз.)"
    else:
        summary = f"Приход товара на склад {p['wh_name']} ({n} поз.)"
    extra = {"items": [{k: it.get(k) for k in ("name", "volume", "qty",
                                               "box_qty", "expiry",
                                               "product_id")}
                       for it in p["items"]]}
    if p.get("approver_id"):
        extra["approved_by"] = p["approver_id"]
    op_id, _ = db.commit_operation(
        p["user_id"], "transfer", p["wh_id"], None, summary, stock_deltas, [], extra,
        batch_plan=plan or None,
    )
    return op_id, summary


async def start_transfer(update, context, actor, data):
    to_name = str(data.get("to_warehouse") or "").strip()
    to_wh = db.warehouse_by_name(to_name) if to_name else None
    if to_wh is None:
        await update.message.reply_text(
            f"Склад «{esc(to_name)}» не найден. Склады: "
            + ", ".join(f"«{esc(w['name'])}»" for w in db.all_warehouses()),
            parse_mode="HTML")
        return
    from_name = str(data.get("from_warehouse") or "").strip()
    from_wh = None
    if from_name:
        from_wh = db.warehouse_by_name(from_name)
        if from_wh is None:
            await update.message.reply_text(f"Склад «{esc(from_name)}» не найден.", parse_mode="HTML")
            return
        if from_wh["id"] == to_wh["id"]:
            await update.message.reply_text("Склад-источник и склад-получатель совпадают.")
            return
    if not is_admin(actor) and not (
            to_wh["full_mode"] or (from_wh and from_wh["full_mode"])):
        await update.message.reply_text(TRANSITION_HINT)
        return
    # Приход извне (без склада-источника) — только админ или старший.
    if from_wh is None and not can_transfer(actor):
        await update.message.reply_text(
            "⛔ Приход товара извне может внести только админ или старший.\n"
            "Если вам нужен товар с другого склада — напишите перемещение: "
            "«с Бишкека на Каракол: ...» — заявка уйдёт админу на подтверждение.")
        return
    # Ревизия 06.09.2026: старший вносил приход на ЛЮБОЙ склад, даже без
    # доступа к нему. Приход извне — только на свой операбельный склад.
    if from_wh is None and not is_admin(actor) \
            and not db.can_use_warehouse(actor, to_wh["id"]):
        await update.message.reply_text(
            f"⛔ Приход извне на склад «{esc(to_wh['name'])}» вам недоступен — "
            f"только на свой склад.", parse_mode="HTML")
        return
    try:
        items, warnings = parse_items(data.get("items") or [],
                                       src_text=str(data.get("_src_text") or ""))
    except ValueError as e:
        await update.message.reply_text(f"⚠️ {e}")
        _note_outcome(update, f"операция НЕ создана — {str(e)[:160]}")
        return
    # Сроки годности прихода: parse_items их не знает — переносим из
    # исходных позиций (порядок совпадает) с нормализацией «11/28» и т.п.
    for it, raw in zip(items, data.get("items") or []):
        if isinstance(raw, dict) and raw.get("expiry"):
            exp = _norm_expiry(raw["expiry"])
            if exp:
                it["expiry"] = exp
        # Номер серии/партии завода («партия 2606912») — справочник для
        # /expiry и документов (шаг 1 учёта серий, 14.08.2026)
        if isinstance(raw, dict) and raw.get("lot"):
            it["lot"] = str(raw["lot"]).strip()[:40]
    matched = [it for it in items if it.get("product_id")]
    if not matched:
        await update.message.reply_text("⚠️ Ни один товар не распознан по прайсу — приход не создан.")
        return

    payload = {
        "kind": "transfer", "user_id": actor["id"], "chat_id": update.effective_chat.id,
        "wh_id": to_wh["id"], "wh_name": to_wh["name"],
        "from_wh_id": from_wh["id"] if from_wh else None,
        "from_wh_name": from_wh["name"] if from_wh else None,
        "items": items, "warnings": warnings,
    }

    # Несуществующий срок на источнике: отказ до N-й попытки (25.09.2026)
    refuse, note = _expiry_attempt_gate(actor, payload)
    if refuse:
        await update.message.reply_text(refuse, parse_mode="HTML")
        _note_outcome(update, "операция НЕ создана — срока нет на складе")
        return
    if note:
        payload["warnings"] = [note] + list(payload["warnings"])
    short = _short_expiry_items(payload)
    if short:
        await update.message.reply_text(_short_expiry_text(payload, short),
                                        parse_mode="HTML")
        _note_outcome(update, "операция НЕ создана — партии не хватает")
        return

    # Перемещение между складами подтверждает ТОЛЬКО админ.
    if from_wh is not None and not is_admin(actor):
        payload["approver_id"] = ADMIN_ID
        payload["requester_name"] = actor["name"]
        token = new_pending(payload, ttl=APPROVAL_TTL)
        try:
            await context.bot.send_message(
                ADMIN_ID, transfer_summary(payload), parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Провести", callback_data=f"ok:{token}"),
                    InlineKeyboardButton("❌ Отклонить", callback_data=f"no:{token}"),
                ]]))
        except Exception:
            log.exception("Не удалось отправить заявку админу")
            PENDING.pop(token, None)
            await update.message.reply_text("⚠️ Не удалось отправить заявку админу. Попробуйте позже.")
            return
        await update.message.reply_text(
            f"📨 Заявка на перемещение «{esc(payload['from_wh_name'])}» → "
            f"«{esc(payload['wh_name'])}» отправлена админу на подтверждение.\n"
            f"Я сообщу вам результат.", parse_mode="HTML")
        return

    token = new_pending(payload)
    await update.message.reply_text(transfer_summary(payload), parse_mode="HTML",
                                    reply_markup=confirm_kb(token))


# ---------- Спеццены ----------

def add_clients_summary(p) -> str:
    entries = p["entries"]
    shown = entries[:30]
    total_debt = sum(e[1] for e in entries)
    lines = [f"👥 <b>Новые клиенты</b> — склад «{esc(p['wh_name'])}» "
             f"({len(entries)} чел.)", ""]
    for i, e in enumerate(shown, 1):
        n, debt = e[0], e[1]
        phone = e[2] if len(e) > 2 else None
        lines.append(f"{i}. {esc(n)}" + (f" — долг {money(debt)}" if debt else "")
                     + (" 📞" if phone else ""))
    if len(entries) > 30:
        lines.append(f"… и ещё {len(entries) - 30}")
    if p["skipped"]:
        lines.append(f"\nУже есть в базе (пропущу, долг им не меняю): {len(p['skipped'])}")
    if total_debt:
        lines.append(f"\n💰 Стартовые долги, итого: <b>{money(total_debt)}</b>")
    lines.append("\nДобавить в справочник?")
    return "\n".join(lines)


async def start_add_clients(update, context, actor, data):
    if not is_admin(actor):
        await update.message.reply_text("⛔ Справочник клиентов пополняет только админ.")
        return
    wh, err = resolve_warehouse(actor, str(data.get("warehouse") or "").strip())
    if err:
        await update.message.reply_text(err, parse_mode="HTML")
        return
    seen, entries, skipped = set(), [], []
    for raw in (data.get("clients") or []):
        phone = None
        if isinstance(raw, dict):
            name = str(raw.get("name") or "").strip()
            try:
                debt = float(raw.get("debt") or 0)
            except (TypeError, ValueError):
                debt = 0.0
            if raw.get("phone"):
                phone = _clean_phone(raw.get("phone")) or None
        else:
            name, debt = str(raw or "").strip(), 0.0
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        if db.client_exact(wh["id"], name):
            skipped.append(name)
        else:
            entries.append((name, debt, phone))
    if not entries:
        await update.message.reply_text(
            "Все названные клиенты уже есть в базе — добавлять нечего." if skipped
            else "Не понял имена клиентов — перечислите их через запятую.")
        return
    payload = {"kind": "add_clients", "user_id": actor["id"],
               "chat_id": update.effective_chat.id,
               "wh_id": wh["id"], "wh_name": wh["name"],
               "entries": entries, "skipped": skipped}
    token = new_pending(payload)
    await update.message.reply_text(add_clients_summary(payload), parse_mode="HTML",
                                    reply_markup=confirm_kb(token))


async def start_promise(update, context, actor, data):
    client = str(data.get("client") or "").strip()
    if not client:
        await update.message.reply_text("Не понял имя клиента — скажите ещё раз.")
        return
    try:
        amount = float(data.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0
    if not _money_ok(amount) or amount < 0:
        amount = 0
    due_raw = str(data.get("date") or "").strip()
    try:
        due = datetime.fromisoformat(due_raw).date()
    except ValueError:
        await update.message.reply_text(
            "Не понял дату. Скажите, например: «Асан обещал 50000 в пятницу».")
        return
    db.promise_add(client, amount, due.isoformat(), actor["id"])
    amt = f"{money(amount)} " if amount else ""
    await update.message.reply_text(
        f"📅 Записал: {esc(client)} обещал {amt}к {due.strftime('%d.%m.%Y')}.\n"
        f"Утром в этот день напомню. Все обещания: /promises", parse_mode="HTML")
    if actor["id"] != ADMIN_ID:
        await notify_admin(context, actor,
                           f"обещание: {client} — {money(amount) if amount else 'сумма не названа'} "
                           f"к {due.strftime('%d.%m.%Y')}")


async def start_promise_done(update, context, actor, data):
    client = str(data.get("client") or "").strip()
    if not client:
        await update.message.reply_text("Не понял имя клиента — скажите ещё раз.")
        return
    # Сотрудник закрывает только СВОИ записи об обещаниях (чужие мог бы
    # закрыть случайной фразой); админ — любые.
    n = db.promises_close(client, None if is_admin(actor) else actor["id"])
    if n:
        await update.message.reply_text(
            f"✅ Отметил: {esc(client)} выполнил обещание. Молодец!", parse_mode="HTML")
        if actor["id"] != ADMIN_ID:
            await notify_admin(context, actor, f"{client} выполнил обещание оплаты")
    else:
        await update.message.reply_text(
            f"У клиента «{esc(client)}» нет открытых обещаний"
            + ("" if is_admin(actor) else ", записанных вами")
            + ". Список: /promises",
            parse_mode="HTML")


def _promise_line(r, today, with_author=False) -> str:
    due = datetime.fromisoformat(r["due_date"]).date()
    amt = money(r["amount"]) if r["amount"] else "сумма не названа"
    if due < today:
        when = f"⚠️ просрочено {(today - due).days} дн."
    elif due == today:
        when = "сегодня"
    else:
        when = due.strftime("%d.%m.%Y")
    line = f"• {esc(r['client'])}: <b>{amt}</b> — {when}"
    if with_author:
        line += f" (записал {esc(r['user_name'])})"
    return line


async def promises_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    admin = is_admin(actor)
    arg = " ".join(context.args).strip().lower() if context.args else ""
    if arg in ("очистить", "clear", "удалить", "все", "всё"):
        # Снять все открытые обещания разом (просьба владельца 16.09.2026:
        # «как удалить все эти обещания»). Сотрудник — только свои.
        n = db.promises_close_all(None if admin else actor["id"])
        await update.message.reply_text(
            f"🧹 Снято обещаний: {n}." if n else "📅 Открытых обещаний и так нет.")
        return
    rows = db.promises_open(None if admin else actor["id"])
    if not rows:
        await update.message.reply_text(
            "📅 Открытых обещаний нет.\n"
            "Записать: «Асан обещал 50000 в пятницу»")
        return
    today = datetime.now(BISHKEK).date()
    lines = ["📅 <b>Обещания оплаты</b>", ""]
    lines += [_promise_line(r, today, with_author=admin) for r in rows]
    lines += ["", "Когда клиент заплатит: «Асан выполнил обещание». "
                  "Убрать одно: «удали обещание Асана»; все сразу: /promises очистить"]
    await send_long(update.message, "\n".join(lines))


# Час утреннего напоминания об обещаниях (по Бишкеку)
PROMISE_HOUR = int(os.environ.get("PROMISE_HOUR", "9"))


# Догон пропущенных рассылок (19.10.2026, «делай» владельца): если бот был
# в перезапуске ровно в момент рассылки (деплой в 20:00 — вечерняя сводка
# пропадала на день), при старте каждый цикл смотрит: сегодняшнее время
# уже прошло, прошло не больше CATCHUP_HOURS, и задача за сегодня ещё не
# заявлена в job_log (claim_daily_job) — тогда шлёт сразу. Второй
# экземпляр бота при перекрытии деплоев заявку не получит — дубля нет.
CATCHUP_HOURS = float(os.environ.get("CATCHUP_HOURS", "6"))


async def _daily_loop(app, label: str, key_prefix: str, hour: int, minute: int,
                      fn, catchup_hours: float = None):
    """Ежедневная задача в hour:minute по Бишкеку с догоном после
    перезапуска. fn(app) — тело рассылки; ключ job_log —
    «key_prefix:ГГГГ-ММ-ДД» (как раньше, старые заявки совместимы)."""
    window = CATCHUP_HOURS if catchup_hours is None else catchup_hours
    first = True
    while True:
        now = datetime.now(BISHKEK)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if first and target <= now and (now - target) <= timedelta(hours=window):
            first = False
            try:
                if db.claim_daily_job(f"{key_prefix}:{now.date().isoformat()}"):
                    log.info("Догон пропущенной рассылки: %s (%s, план был %s)",
                             label, key_prefix, target.strftime("%H:%M"))
                    await fn(app)
            except Exception:
                log.exception("Ошибка догона: %s", label)
        first = False
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            if not db.claim_daily_job(
                    f"{key_prefix}:{datetime.now(BISHKEK).date().isoformat()}"):
                continue
            await fn(app)
        except Exception:
            log.exception("Ошибка: %s", label)


async def send_promise_reminders(app):
    """Утро: кому сегодня обещали заплатить (и что просрочено)."""
    today = datetime.now(BISHKEK).date()
    rows = db.promises_due(today.isoformat())
    if not rows:
        return
    header = f"📅 <b>Обещания оплаты на {today.strftime('%d.%m.%Y')}</b>"
    tail = "\nКогда клиент заплатит: «Асан выполнил обещание»"
    # Админу — всё, каждому сотруднику — записанные им
    text = "\n".join([header, ""] +
                     [_promise_line(r, today, with_author=True) for r in rows] + [tail])
    try:
        await app.bot.send_message(chat_id=ADMIN_ID, text=text, parse_mode="HTML")
    except Exception:
        # Сбой отправки админу не должен срывать рассылку сотрудникам
        log.warning("Не удалось отправить напоминание об обещаниях админу")
    by_author = {}
    for r in rows:
        if r["user_id"] != ADMIN_ID:
            by_author.setdefault(r["user_id"], []).append(r)
    for uid, items in by_author.items():
        text = "\n".join([header, ""] +
                         [_promise_line(r, today) for r in items] + [tail])
        try:
            await app.bot.send_message(chat_id=uid, text=text, parse_mode="HTML")
        except Exception:
            log.warning("Не удалось отправить напоминание об обещаниях %s", uid)


async def promise_reminder_loop(app):
    """Каждое утро в PROMISE_HOUR (с догоном после перезапуска)."""
    await _daily_loop(app, "напоминание об обещаниях", "promises",
                      PROMISE_HOUR, 0, send_promise_reminders)


async def start_rename_client(update, context, actor, data):
    """«переименуй клиента X в Y» — смена имени контрагента (только админ).

    Долг, журнал, телефон, спеццены и псевдонимы привязаны к id клиента и
    не меняются; старое имя остаётся псевдонимом (голосовые продолжают
    находить). В СТАРЫХ накладных журнала остаётся прежнее имя — документ
    показывает то имя, под которым его выписали, это правильно."""
    if not is_admin(actor):
        await update.message.reply_text("⛔ Переименовать клиента может только админ.")
        return
    # Только личка: карточка показывает долг клиента (ревизия 27.08.2026 —
    # в чате склада долг скрытого Бишкека увидел бы весь чат).
    if update.effective_chat is not None and update.effective_chat.type != "private":
        await update.message.reply_text(
            "Переименование клиента — в личке с ботом, карточка показывает долг.")
        return
    name = str(data.get("client") or "").strip()
    new_name = str(data.get("new_name") or "").strip()
    if not name or not new_name:
        await update.message.reply_text(
            "Пример: «переименуй клиента Асан в Асан Токмок»")
        return
    wh_name = str(data.get("warehouse") or "").strip()
    if wh_name:
        wh, err = resolve_warehouse(actor, wh_name)
        if err:
            await update.message.reply_text(err, parse_mode="HTML")
            return
        search_whs = [wh]
    else:
        search_whs = db.visible_warehouses(actor)
    def _find(who: str) -> list:
        found = []
        for w in search_whs:
            c_ = db.client_exact(w["id"], who)
            if c_ is not None:
                found.append((w, c_))
        return found

    hits = _find(name)
    swapped = False
    if not hits:
        # Модель могла поменять имена местами («переименуй X на Y» — 17.08.2026,
        # реальный случай владельца). Перестановка — только по ТОЧНОМУ
        # совпадению имени/псевдонима (ревизия 27.08.2026: нечёткие ступени
        # могли предложить переименование задом наперёд или чужого клиента).
        back = [(w, c_) for w in search_whs
                for c_ in [db.client_exact_strict(w["id"], new_name)] if c_]
        if len(back) == 1:
            log.warning("Переименование: имена переставлены — «%s» → «%s»",
                        new_name, name)
            name, new_name = new_name, name
            hits = back
            swapped = True
    if not hits:
        where = (f"на складе «{esc(search_whs[0]['name'])}»" if len(search_whs) == 1
                 else "ни на одном складе")
        await update.message.reply_text(
            f"Клиент «{esc(name)}» не найден {where}. Проверьте имя: /clients",
            parse_mode="HTML")
        return
    if len(hits) > 1:
        await update.message.reply_text(
            f"Клиент «{esc(name)}» есть на нескольких складах: "
            + ", ".join(f"«{esc(w['name'])}»" for w, _ in hits)
            + ". Укажите склад: «переименуй клиента Асан со склада Каракол в …»",
            parse_mode="HTML")
        return
    wh, c = hits[0]
    if new_name.lower() == c["name"].lower():
        await update.message.reply_text("Новое имя совпадает со старым — нечего менять.")
        return
    # Новое имя не должно быть занято на этом складе (имена и псевдонимы) —
    # иначе получится два клиента под одним именем.
    # Занятость — по ТОЧНОМУ имени/псевдониму и перестановке слов; просто
    # похожее имя (double «Жумакеев Шайлообек» при новом «Джумакеев
    # Шайлообек», 07.11.2026) не блокирует, но показывается в карточке.
    other = db.client_name_taken(wh["id"], new_name)
    if other is not None and other["id"] != c["id"]:
        await update.message.reply_text(
            f"⚠️ Имя «{esc(new_name)}» на складе «{esc(wh['name'])}» уже занято "
            f"клиентом «{esc(other['name'])}» — переименование отменено.",
            parse_mode="HTML")
        return
    alike = db.client_exact(wh["id"], new_name)
    alike_note = ""
    if alike is not None and alike["id"] != c["id"]:
        alike_note = (f"⚠️ На складе есть ПОХОЖИЙ клиент «{esc(alike['name'])}» "
                      f"(долг {money(alike['debt'])}) — не двойник ли? Если да, "
                      f"после переименования переименуйте и его (например, в "
                      f"«… дубль») и удалите лишний псевдоним: "
                      f"«удали псевдоним Имя».\n")
    payload = {"kind": "rename_client", "user_id": actor["id"],
               "chat_id": update.effective_chat.id, "client_id": c["id"],
               "old_name": c["name"], "new_name": new_name,
               "wh_id": wh["id"], "wh_name": wh["name"]}
    token = new_pending(payload)
    swap_note = ("⚠️ <b>Понял наоборот</b>: первое имя не нашлось, второе есть "
                 "в базе — проверьте направление!\n" if swapped else "")
    await update.message.reply_text(
        swap_note + alike_note +
        f"✏️ <b>Переименование клиента</b> — склад «{esc(wh['name'])}»\n\n"
        f"«{esc(c['name'])}» → <b>«{esc(new_name)}»</b>\n"
        f"Текущий долг: {money(c['debt'])} — долг, история операций, телефон и "
        f"спеццены сохранятся.\n"
        f"Старое имя останется псевдонимом (бот продолжит его понимать); "
        f"в уже выписанных накладных имя не меняется.\n\nПереименовать?",
        parse_mode="HTML", reply_markup=confirm_kb(token))


async def start_client_alias(update, context, actor, data):
    """«Вика Уманец — она же Виктория»: дополнительные имена клиента (админ)."""
    if not is_admin(actor):
        await update.message.reply_text("⛔ Псевдонимы клиентов настраивает только админ.")
        return
    name = str(data.get("client") or "").strip()
    aliases = [str(a).strip() for a in (data.get("aliases") or []) if str(a).strip()]
    if not name or not aliases:
        await update.message.reply_text(
            "Пример: «Вика Уманец — она же Виктория, Виктория Уманец»")
        return
    wh_name = str(data.get("warehouse") or "").strip()
    if wh_name:
        wh, err = resolve_warehouse(actor, wh_name)
        if err:
            await update.message.reply_text(err, parse_mode="HTML")
            return
        search_whs = [wh]
    else:
        # Склад не указан — ищем клиента по всем доступным складам:
        # у админа он обычно один и тот же человек только на одном складе.
        search_whs = db.visible_warehouses(actor)
    hits = []
    for w in search_whs:
        c_ = db.client_exact(w["id"], name)
        if c_ is not None:
            hits.append((w, c_))
    if not hits and len(search_whs) == 1:
        cand = db.fuzzy_clients(search_whs[0]["id"], name)
        if len(cand) == 1:
            hits = [(search_whs[0], cand[0])]
    if not hits:
        where = (f"на складе «{esc(search_whs[0]['name'])}»" if len(search_whs) == 1
                 else "ни на одном складе")
        await update.message.reply_text(
            f"Клиент «{esc(name)}» не найден {where}. Проверьте имя: /debts",
            parse_mode="HTML")
        return
    if len(hits) > 1:
        await update.message.reply_text(
            f"Клиент «{esc(name)}» есть на нескольких складах: "
            + ", ".join(f"«{esc(w['name'])}»" for w, _ in hits)
            + ". Укажите склад: «склад Каракол: Барахан — он же …»",
            parse_mode="HTML")
        return
    wh, c = hits[0]
    aliases = [a for a in aliases if a.lower() != c["name"].lower()]
    clash = []
    for a in aliases:
        other = db.client_exact(wh["id"], a)
        if other is not None and other["id"] != c["id"]:
            clash.append(f"«{a}» — уже клиент «{other['name']}»")
    if clash:
        await update.message.reply_text(
            "⚠️ Эти имена уже заняты, псевдонимы не сохранены:\n"
            + "\n".join(clash) + "\nУберите занятые имена и отправьте снова.")
        return
    if not aliases:
        await update.message.reply_text("Новых имён не осталось — нечего сохранять.")
        return
    payload = {"kind": "client_alias", "user_id": actor["id"],
               "chat_id": update.effective_chat.id, "client_id": c["id"],
               "client_name": c["name"], "aliases": aliases, "wh_name": wh["name"]}
    token = new_pending(payload)
    await update.message.reply_text(
        f"🏷 Клиент «{esc(c['name'])}» (склад «{esc(wh['name'])}») получит "
        f"дополнительные имена: {esc(', '.join(aliases))}.\n"
        "Бот будет понимать эти имена в оплатах, накладных и голосовых. Сохранить?",
        parse_mode="HTML", reply_markup=confirm_kb(token))


def change_price_summary(p) -> str:
    lines = [f"🏷 <b>Изменение прайса</b> ({len(p['items'])} поз.)", ""]
    for i, it in enumerate(p["items"], 1):
        lines.append(f"{i}. {esc(it['name'])} {esc(it['volume'])}: "
                     f"{fmt_num(it['old_price'])} → <b>{fmt_num(it['price'])} сом</b>")
    lines += ["", "Новая цена подставится во все будущие накладные. Провести?"]
    return "\n".join(lines)


async def start_change_price(update, context, actor, data):
    if not is_admin(actor):
        await update.message.reply_text("⛔ Цены общего прайса меняет только админ.")
        return
    items, missing = [], []
    for raw in (data.get("items") or []):
        name = str(raw.get("name") or "")
        volume = str(raw.get("volume") or "")
        product = prices.match_product(name, volume)
        if product is None:
            missing.append(f"{name} {volume}".strip())
            continue
        try:
            price = float(raw.get("price"))
        except (TypeError, ValueError):
            missing.append(f"{name} {volume} (не понял цену)")
            continue
        if price <= 0 or not _money_ok(price):
            missing.append(f"{name} {volume} (цена должна быть больше нуля)")
            continue
        items.append({"product_id": product["id"], "name": product["name"],
                      "volume": product["volume"], "old_price": product["price"],
                      "price": price})
    if missing:
        await update.message.reply_text(
            "⚠️ Не понял позиции: " + "; ".join(missing) +
            "\nНичего не менял — напишите ещё раз точнее.")
        return
    if not items:
        await update.message.reply_text("Не понял, какие цены менять.")
        return
    payload = {"kind": "change_price", "user_id": actor["id"],
               "chat_id": update.effective_chat.id, "items": items}
    token = new_pending(payload)
    await update.message.reply_text(change_price_summary(payload), parse_mode="HTML",
                                    reply_markup=confirm_kb(token))


def fix_expiry_summary(p) -> str:
    old = p["old_expiry"] or "без срока"
    lines = ["📅 <b>Исправление срока партии</b>",
             f"🏬 Склад: <b>{esc(p['wh_name'])}</b>", "",
             f"{esc(p['name'])} {esc(p['volume'])}:",
             f"партия <b>{esc(old)}</b> (сейчас {fmt_num(p['have'])} шт) → "
             f"срок <b>{esc(p['new_expiry'])}</b>",
             f"Переносится: {fmt_num(p['qty'])} шт" if p.get("qty") is not None
             else "Переносится вся партия."]
    if p["have"] < 0:
        lines += ["", "⚠️ Партия минусовая — «фантом» от операции с ошибочным "
                      "сроком; минус переедет в правильную партию, и /expiry "
                      "встанет на место."]
    lines += ["", "Остаток склада НЕ меняется — исправляется только запись "
                  "срока. Провести?"]
    return "\n".join(lines)


async def start_fix_expiry(update, context, actor, data):
    """«Исправь срок Пенстоп-G 100мл на Кара-Балте: 06.2028 на 06.2029» —
    перенос партии с ошибочным сроком в правильный (только админ). Товар
    не движется, деньги не участвуют; остаток склада не меняется."""
    if not is_admin(actor):
        await update.message.reply_text("⛔ Срок партии исправляет только админ.")
        return
    wh_name = str(data.get("warehouse") or "").strip()
    wh = db.warehouse_by_name(wh_name) if wh_name else None
    if wh is None:
        await update.message.reply_text(
            "Укажите склад — например: «исправь срок Пенстоп-G 100мл на "
            "Кара-Балте: 06.2028 на 06.2029». Склады: "
            + ", ".join(f"«{esc(w['name'])}»" for w in db.all_warehouses()),
            parse_mode="HTML")
        return
    name = str(data.get("name") or "")
    volume = str(data.get("volume") or "")
    product = prices.match_product(name, volume)
    if product is None:
        await update.message.reply_text(
            f"⚠️ Товар «{esc(name)} {esc(volume)}» не найден в прайсе — "
            "проверьте название: /pricepdf", parse_mode="HTML")
        return
    old_raw = data.get("old_expiry")
    # «без срока» модель должна отдавать как null, но может прислать и
    # словами — понимаем оба варианта (владелец пишет «...: без срока
    # на 06.2029»).
    if isinstance(old_raw, str) and "без" in old_raw.lower():
        old_raw = None
    old_exp = _norm_expiry(old_raw) if old_raw else ""
    if old_raw and not old_exp:
        await update.message.reply_text(
            "Не понял старый срок — напишите в формате 06.2028.")
        return
    new_exp = _norm_expiry(data.get("new_expiry"))
    if not new_exp:
        await update.message.reply_text(
            "Не понял новый (правильный) срок — напишите в формате 06.2029.")
        return
    if isinstance(data.get("qty"), str):
        # «5 шт» строкой — иначе int() падал и молча переносилась ВСЯ партия
        digits = re.sub(r"[^\d]", "", data["qty"])
        data["qty"] = int(digits) if digits else None
    if old_exp == new_exp:
        await update.message.reply_text("Старый и новый срок совпадают — исправлять нечего.")
        return
    have = db.batch_qty(wh["id"], product["id"], old_exp)
    if have == 0:
        batches = db.product_batches_all(wh["id"], product["id"])
        listed = "\n".join(
            f"• {b['expiry'] or 'без срока'} — {fmt_num(b['qty'])} шт"
            for b in batches) or "• партий нет"
        await update.message.reply_text(
            f"На складе «{esc(wh['name'])}» у товара "
            f"{esc(product['name'])} {esc(product['volume'])} нет партии со "
            f"сроком {esc(old_exp or 'без срока')}. Партии сейчас:\n{listed}",
            parse_mode="HTML")
        return
    qty = None
    if data.get("qty") is not None and have > 0:
        # Минусовую партию-фантом переносим только целиком: частичный
        # перенос минуса запутает, а нужен он не бывает.
        try:
            qty = int(data.get("qty"))
        except (TypeError, ValueError):
            qty = None
        if qty is not None and (qty <= 0 or qty > have):
            await update.message.reply_text(
                f"В партии {esc(old_exp or 'без срока')} сейчас "
                f"{fmt_num(have)} шт — перенести можно от 1 до {fmt_num(have)}.")
            return
    payload = {"kind": "fix_expiry", "user_id": actor["id"],
               "chat_id": update.effective_chat.id,
               "wh_id": wh["id"], "wh_name": wh["name"],
               "product_id": product["id"], "name": product["name"],
               "volume": product["volume"],
               "old_expiry": old_exp, "new_expiry": new_exp,
               "qty": qty, "have": have}
    token = new_pending(payload)
    await update.message.reply_text(fix_expiry_summary(payload),
                                    parse_mode="HTML",
                                    reply_markup=confirm_kb(token))


FIX_LINE_RE = re.compile(
    r"^\s*(?:исправь|исправить)\s+срок\s+(?P<prod>.+?)\s+на\s+(?P<wh>[\w\-]+)\s*:\s*"
    r"(?P<old>без\s+срока|\d{1,2}[./]\d{2,4})\s+(?:на|→|->)\s+"
    r"(?P<new>\d{1,2}[./]\d{2,4})\s*\.?\s*$", re.IGNORECASE)


def _parse_fix_expiry_lines(text: str):
    """Список «исправь срок Товар фасовка на Складе: старый на новый» по
    строке на товар (22.10.2026, «могу оптом все прислать?» владельца после
    17 призраков Бишкека). Возвращает (items, errors): items — готовые
    позиции для карточки, errors — строки, которые не разобрались (список
    принимается целиком или никак, чтобы часть не ушла молча)."""
    items, errors = [], []
    for raw in text.splitlines():
        line = raw.strip(" \t•-")
        if not line:
            continue
        m = FIX_LINE_RE.match(line)
        if not m:
            errors.append(f"«{line}» — не похоже на «исправь срок Товар "
                          f"фасовка на Складе: 06.2028 на 06.2029»")
            continue
        wh = db.warehouse_by_name(m.group("wh"))
        if wh is None:
            errors.append(f"«{line}» — склад «{m.group('wh')}» не найден")
            continue
        label, pids, rest, _c = _parse_sales_query(m.group("prod"))
        if not pids or rest:
            errors.append(f"«{line}» — товар «{m.group('prod')}» не найден в прайсе")
            continue
        if len(pids) > 1:
            errors.append(f"«{line}» — у «{m.group('prod')}» несколько фасовок, уточните")
            continue
        pr = prices.BY_ID[pids[0]]
        old_raw = m.group("old")
        old_exp = "" if "без" in old_raw.lower() else (_norm_expiry(old_raw) or None)
        new_exp = _norm_expiry(m.group("new"))
        if old_exp is None or not new_exp:
            errors.append(f"«{line}» — срок пишите как 06.2028")
            continue
        if old_exp == new_exp:
            errors.append(f"«{line}» — старый и новый срок совпадают")
            continue
        have = db.batch_qty(wh["id"], pr["id"], old_exp)
        if have == 0:
            errors.append(f"«{line}» — у товара нет партии "
                          f"{old_exp or 'без срока'} на складе «{wh['name']}»")
            continue
        items.append({"wh_id": wh["id"], "wh_name": wh["name"],
                      "product_id": pr["id"], "name": pr["name"],
                      "volume": pr["volume"], "old_expiry": old_exp,
                      "new_expiry": new_exp, "have": have})
    return items, errors


def fix_expiry_multi_summary(p) -> str:
    lines = [f"📅 <b>Исправление сроков партий — {len(p['items'])} поз.</b>", ""]
    whs = sorted({it["wh_name"] for it in p["items"]})
    if len(whs) == 1:
        # Один склад — пишем его в шапке один раз (просьба владельца
        # 23.10.2026: «в карточке не указано Бишкек»).
        lines[0] += f" — склад <b>{esc(whs[0])}</b>"
    for wh_name in whs:
        if len(whs) > 1:
            lines.append(f"🏬 <b>{esc(wh_name)}</b>")
        for i, it in enumerate(p["items"], 1):
            if it["wh_name"] != wh_name:
                continue
            short = str(it["name"]).split("(")[0].strip()
            lines.append(
                f"{i}. {esc(short)} {esc(it['volume'])}: "
                f"<b>{esc(it['old_expiry'] or 'без срока')}</b> "
                f"({fmt_num(it['have'])} шт) → <b>{esc(it['new_expiry'])}</b>")
        lines.append("")
    if any(it["have"] < 0 for it in p["items"]):
        lines.append("⚠️ Минусовые партии — «фантомы» от операций с ошибочным "
                     "сроком; минус переедет в правильную партию.")
    lines.append("Остатки складов НЕ меняются — исправляются только записи "
                 "сроков. Каждая строка станет отдельной операцией журнала "
                 "(/undo по одной). Провести все?")
    return "\n".join(lines)


async def fix_expiry_batch_reply(update, actor, text: str) -> bool:
    """Несколько строк «исправь срок …» одним сообщением (личка, админ) —
    одна карточка, одна кнопка. Одна строка идёт через ИИ как раньше."""
    chat = update.effective_chat
    if chat is None or chat.type != "private":
        return False
    lines = [l for l in text.splitlines() if l.strip()]
    if len(lines) < 2 or not all(FIX_LINE_RE.match(l.strip(" \t•-")) for l in lines):
        return False
    if not is_admin(actor):
        await update.message.reply_text("⛔ Срок партии исправляет только админ.")
        return True
    items, errors = _parse_fix_expiry_lines(text)
    if errors:
        await update.message.reply_text(
            "⚠️ Список не принят — исправьте строки и отправьте заново:\n"
            + "\n".join(f"• {esc(e)}" for e in errors[:15]), parse_mode="HTML")
        return True
    if len(items) > 40:
        await update.message.reply_text("За раз — не больше 40 строк.")
        return True
    payload = {"kind": "fix_expiry_multi", "user_id": actor["id"],
               "chat_id": chat.id, "items": items}
    token = new_pending(payload)
    await update.message.reply_text(fix_expiry_multi_summary(payload),
                                    parse_mode="HTML",
                                    reply_markup=confirm_kb(token))
    return True


async def start_set_buy_price(update, context, actor, data):
    """«Закупочная цена Дексатоп 50мл 0.47» (админ) — в долларах за единицу
    прайса; «... 41 сом» сохраняется прямо в сомах (с 30.08.2026 — как в
    приходной накладной, курс её потом не меняет)."""
    if not is_admin(actor):
        await update.message.reply_text("⛔ Закупочные цены задаёт только админ.")
        return
    # Закуп — секрет от сотрудников: карточку с ценами нельзя публиковать
    # в групповом чате склада (сообщение с суммами осталось бы в истории
    # группы навсегда, даже если кнопку не нажать) — аудит 02.08.2026.
    if update.effective_chat and update.effective_chat.type != "private":
        await update.message.reply_text(
            "🔒 Закупочные цены — только в личке с ботом, здесь их увидят все.")
        return
    rate = usd_rate()
    cur = str(data.get("currency") or "usd").lower()
    if cur != "som" and rate <= 0:
        await update.message.reply_text(
            "Сначала задайте курс доллара: напишите, например, «курс 87.5».\n"
            "Либо задайте цену прямо в сомах: «закупочная цена Дексатоп 50мл "
            "41 сом».")
        return
    items, missing = [], []
    for raw in (data.get("items") or []):
        name = str(raw.get("name") or "")
        volume = str(raw.get("volume") or "")
        product = prices.match_product(name, volume)
        if product is None:
            missing.append(f"{name} {volume}".strip())
            continue
        try:
            price = float(raw.get("price"))
        except (TypeError, ValueError):
            missing.append(f"{name} {volume} (не понял цену)")
            continue
        if price <= 0 or not _money_ok(price):
            missing.append(f"{name} {volume} (цена должна быть больше нуля)")
            continue
        it = {"product_id": product["id"], "name": product["name"],
              "volume": product["volume"]}
        # Сомовая цена хранится как есть (фиксирована накладной), долларовая —
        # пересчитывается по курсу при каждом отчёте.
        it["som" if cur == "som" else "usd"] = price
        items.append(it)
    if missing:
        await update.message.reply_text(
            "⚠️ Не понял позиции: " + "; ".join(missing) +
            "\nНичего не менял — напишите ещё раз точнее.")
        return
    if not items:
        await update.message.reply_text("Не понял, каким товарам задать закупочную цену.")
        return
    payload = {"kind": "set_buy", "user_id": actor["id"],
               "chat_id": update.effective_chat.id, "items": items}
    token = new_pending(payload)
    lines = ["📥 <b>Закупочные цены</b> (за единицу прайса):", ""]
    for i, it in enumerate(items, 1):
        if it.get("som") is not None:
            val = f"<b>{money(it['som'])}</b> (курс на неё не влияет)"
        else:
            som = f" ≈ {money(it['usd'] * rate)}" if rate > 0 else ""
            val = f"<b>${fmt_usd(it['usd'])}</b>{som}"
        lines.append(f"{i}. {esc(it['name'])} {esc(it['volume'])} — {val}")
    lines += ["", "Сохранить?"]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML",
                                    reply_markup=confirm_kb(token))


async def start_set_usd_rate(update, context, actor, data):
    if not is_admin(actor):
        await update.message.reply_text("⛔ Курс доллара задаёт только админ.")
        return
    try:
        rate = float(str(data.get("rate") or "").replace(",", "."))
    except ValueError:
        rate = 0
    if not (1 <= rate <= 1000):
        await update.message.reply_text(
            "Не понял курс. Напишите, например: «курс 87.5».")
        return
    old = usd_rate()
    db.set_setting("usd_rate", str(rate))
    note = f" (был {fmt_usd(old)})" if old > 0 else ""
    await update.message.reply_text(
        f"💱 Курс сохранён: {fmt_usd(rate)} сом/${note}.\n"
        f"Маржа в /margin и /stockcost теперь считается по нему.")


async def start_set_buy_markup(update, context, actor, data):
    if not is_admin(actor):
        await update.message.reply_text("⛔ Накладные расходы задаёт только админ.")
        return
    try:
        pct = float(str(data.get("percent") or "").replace(",", ".").replace("%", ""))
    except ValueError:
        pct = -1
    if not (0 <= pct <= 200):
        await update.message.reply_text(
            "Не понял процент. Напишите, например: «накладные расходы 10%».")
        return
    db.set_setting("buy_markup_pct", str(pct))
    await update.message.reply_text(
        f"📦 Накладные расходы на закуп: +{fmt_usd(pct)}%.\n"
        f"Себестоимость в /margin и /stockcost = закуп × курс "
        f"× {fmt_usd(1 + pct / 100)}.")


def set_price_summary(p) -> str:
    c = db.client_get(p["client_id"])
    lines = [f"💲 <b>Спеццены — клиент «{esc(c['name'])}» (склад «{esc(p['wh_name'])}»)</b>", ""]
    for it in p["items"]:
        base = prices.BY_ID[it["product_id"]]["price"]
        if it["price"] > 0:
            lines.append(f"• {esc(it['name'])} {esc(it['volume'])}: <b>{fmt_num(it['price'])} сом</b> "
                         f"(прайс: {fmt_num(base)})")
        else:
            lines.append(f"• {esc(it['name'])} {esc(it['volume'])}: <i>убрать спеццену</i> "
                         f"(вернётся {fmt_num(base)})")
    lines.append("")
    lines.append("Эти цены будут подставляться в накладные клиента автоматически. Сохранить?")
    return "\n".join(lines)


async def start_set_price(update, context, actor, data):
    if not can_transfer(actor):
        await update.message.reply_text("⛔ Спеццены настраивает админ или старший.")
        return
    wh, err = resolve_warehouse(actor, str(data.get("warehouse") or "").strip())
    if err:
        await update.message.reply_text(err, parse_mode="HTML")
        return
    client_name = str(data.get("client") or "").strip()
    if not client_name:
        await update.message.reply_text("Не понял имя клиента.")
        return
    items, missing = [], []
    for it in (data.get("items") or []):
        name = str(it.get("name") or "").strip()
        volume = str(it.get("volume") or "").strip()
        try:
            price = float(it.get("price"))
        except (TypeError, ValueError):
            price = -1
        product = prices.match_product(name, volume)
        if product is None or price < 0:
            missing.append(f"{name} {volume}")
            continue
        items.append({"product_id": product["id"], "name": product["name"],
                      "volume": product["volume"], "price": price})
    if not items:
        # Показываем, ЧТО не узнали — иначе непонятно, что исправлять
        await update.message.reply_text(
            "⚠️ Ни один товар не распознан по прайсу:\n• "
            + "\n• ".join(esc(m) for m in missing[:10])
            + ("\n…" if len(missing) > 10 else "")
            + "\nПроверьте названия и фасовки: /pricepdf", parse_mode="HTML")
        return

    payload = {
        "kind": "set_price", "user_id": actor["id"], "chat_id": update.effective_chat.id,
        "wh_id": wh["id"], "wh_name": wh["name"],
        "client_name": client_name, "client_id": None, "items": items,
    }
    exact = db.client_exact(wh["id"], client_name)
    if exact:
        payload["client_id"] = exact["id"]
        token = new_pending(payload)
        text = set_price_summary(payload)
        if missing:
            text = "⚠️ Не найдены в прайсе: " + ", ".join(esc(x) for x in missing) + "\n\n" + text
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=confirm_kb(token))
        return
    candidates = db.fuzzy_clients(wh["id"], client_name)
    if not candidates:
        await update.message.reply_text(
            f"❌ Клиент «{esc(client_name)}» не найден на складе «{esc(wh['name'])}». "
            f"Спеццену можно задать только существующему клиенту.", parse_mode="HTML")
        return
    token = new_pending(payload)
    rows = [[InlineKeyboardButton(f"👤 {c['name']}", callback_data=f"pk:{token}:{c['id']}")]
            for c in candidates]
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
    await update.message.reply_text(
        f"Клиент «<b>{esc(client_name)}</b>» не найден на складе «{esc(wh['name'])}».\n"
        f"Возможно, вы имели в виду:",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


# ---------- Инвентаризация ----------

def inventory_summary(p) -> str:
    """Расхождения считаются по текущей базе — на момент показа/подтверждения."""
    lines = [f"📋 <b>Инвентаризация — склад «{esc(p['wh_name'])}»</b>"]
    if p.get("requester_name"):
        lines.append(f"✍️ Провёл: <b>{esc(p['requester_name'])}</b>")
    lines.append("")
    diffs = 0
    for it in p["items"]:
        base = db.stock_qty(p["wh_id"], it["product_id"])
        delta = it["fact"] - base
        if delta == 0:
            continue
        sign = f"+{delta}" if delta > 0 else str(delta)
        lines.append(f"• {esc(it['name'])} {esc(it['volume'])}: по базе <b>{base}</b>, "
                     f"по факту <b>{it['fact']}</b> ({sign})")
        diffs += 1
    matched = len(p["items"]) - diffs
    if matched:
        lines.append(f"✅ Без расхождений: {matched} поз.")
    for w in p.get("warnings", []):
        lines.append(f"⚠️ {esc(w)}")
    lines.append("")
    if diffs:
        lines.append("Провести корректировку остатков?")
    else:
        lines.append("Всё сходится — корректировка не нужна.")
    return "\n".join(lines)


def commit_inventory(p):
    """Ставит остатки в фактические значения (дельты считаются на момент проведения)."""
    stock_deltas = []
    detail = []
    for it in p["items"]:
        base = db.stock_qty(p["wh_id"], it["product_id"])
        delta = it["fact"] - base
        if delta:
            stock_deltas.append((p["wh_id"], it["product_id"], delta))
            detail.append({"name": it["name"], "volume": it["volume"],
                           "base": base, "fact": it["fact"]})
    if not stock_deltas:
        return None, "расхождений уже нет"
    # Плюсовые корректировки прикладываем к ближайшей датированной партии
    # товара (не в «без срока»); минусовые спишутся FEFO как обычно.
    batch_plan = _arrival_batch_plan(
        p["wh_id"], [{"product_id": pid, "qty": d}
                     for _, pid, d in stock_deltas if d > 0])
    summary = f"Инвентаризация: склад {p['wh_name']} ({len(stock_deltas)} корректир.)"
    extra = {"items": detail}
    if p.get("approver_id"):
        extra["approved_by"] = p["approver_id"]
    op_id, _ = db.commit_operation(
        p["user_id"], "inventory", p["wh_id"], None, summary, stock_deltas, [],
        extra, batch_plan=batch_plan or None)
    return op_id, summary


async def start_inventory(update, context, actor, data):
    wh, err = resolve_warehouse(actor, str(data.get("warehouse") or "").strip())
    if err:
        await update.message.reply_text(err, parse_mode="HTML")
        return
    if not is_admin(actor) and not wh["full_mode"]:
        await update.message.reply_text(TRANSITION_HINT)
        return
    items, warnings = [], []
    for it in (data.get("items") or []):
        name = str(it.get("name") or "").strip()
        volume = str(it.get("volume") or "").strip()
        try:
            fact = int(float(it.get("qty")))
        except (TypeError, ValueError):
            fact = -1
        product = prices.match_product(name, volume)
        if product is None or fact < 0:
            warnings.append(f"«{name} {volume}» не распознан — пропущен")
            continue
        items.append({"product_id": product["id"], "name": product["name"],
                      "volume": product["volume"], "fact": fact})
    if not items:
        # Показываем, ЧТО не узнали — иначе непонятно, что исправлять
        await update.message.reply_text(
            "⚠️ Ни один товар не распознан по прайсу:\n• "
            + "\n• ".join(esc(w) for w in warnings[:10])
            + ("\n…" if len(warnings) > 10 else "")
            + "\nПроверьте названия и фасовки: /pricepdf", parse_mode="HTML")
        return

    payload = {
        "kind": "inventory", "user_id": actor["id"], "chat_id": update.effective_chat.id,
        "wh_id": wh["id"], "wh_name": wh["name"], "items": items, "warnings": warnings,
    }
    has_diffs = any(db.stock_qty(wh["id"], it["product_id"]) != it["fact"] for it in items)
    if not has_diffs:
        await update.message.reply_text(
            f"✅ Инвентаризация склада «{esc(wh['name'])}»: всё сходится "
            f"({len(items)} поз.), корректировка не нужна.", parse_mode="HTML")
        await notify_admin(context, actor,
                           f"инвентаризация склада {wh['name']}: всё сходится ({len(items)} поз.)")
        return

    # Корректировку остатков подтверждает только админ.
    if not is_admin(actor):
        payload["approver_id"] = ADMIN_ID
        payload["requester_name"] = actor["name"]
        token = new_pending(payload, ttl=APPROVAL_TTL)
        try:
            await context.bot.send_message(
                ADMIN_ID, inventory_summary(payload), parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Провести", callback_data=f"ok:{token}"),
                    InlineKeyboardButton("❌ Отклонить", callback_data=f"no:{token}"),
                ]]))
        except Exception:
            log.exception("Не удалось отправить инвентаризацию админу")
            PENDING.pop(token, None)
            await update.message.reply_text("⚠️ Не удалось отправить админу. Попробуйте позже.")
            return
        await update.message.reply_text(
            f"📨 Результаты инвентаризации склада «{esc(wh['name'])}» отправлены админу "
            f"на подтверждение. Я сообщу результат.", parse_mode="HTML")
        return

    token = new_pending(payload)
    await update.message.reply_text(inventory_summary(payload), parse_mode="HTML",
                                    reply_markup=confirm_kb(token))


# ---------- Списание товара со склада ----------

def writeoff_summary(p) -> str:
    lines = ["🗑 <b>Списание товара</b>"]
    if p.get("requester_name"):
        lines.append(f"✍️ Заявка от: <b>{esc(p['requester_name'])}</b>")
    lines.append(f"🏬 Склад: <b>{esc(p['wh_name'])}</b>")
    lines.append(f"📝 Причина: <b>{esc(p['reason'])}</b>")
    lines.append("")
    total = 0.0
    for i, it in enumerate(p["items"], 1):
        box = box_prefix(it)
        exp = f" · срок {it['expiry']}" if it.get("expiry") else ""
        lines.append(f"{i}. {esc(short_name(it['name']))} {esc(it['volume'])} — "
                     f"{box}{it['qty']} шт{exp}")
        total += it["qty"] * it.get("price", 0)
    lines.append("")
    lines.append(f"💰 Сумма списания: <b>{money(total)}</b>")
    smap = db.stock_map(p["wh_id"])
    for it in p["items"]:
        pid = it.get("product_id")
        if pid and smap.get(pid, 0) < it["qty"]:
            lines.append(f"⚠️ {esc(it['name'])} {esc(it['volume'])}: на складе "
                         f"{smap.get(pid, 0)} шт — остаток уйдёт в минус")
    for w in p.get("warnings", []):
        lines.append(f"⚠️ {esc(w)}")
    for w in _wrong_expiry_warnings(p):
        lines.append(f"⚠️ {esc(w)}")
    lines += box_lines(p["items"])
    lines.append("")
    lines.append("Списать этот товар со склада?")
    return "\n".join(lines)


def commit_writeoff(p):
    """Убирает товар со склада без клиента и без денег (порча, просрочка, бой)."""
    qty_by_pid, plan = {}, {}
    for it in p["items"]:
        pid = it.get("product_id")
        if not pid:
            continue
        qty_by_pid[pid] = qty_by_pid.get(pid, 0) + it["qty"]
        for exp, q_ in (it.get("src_batches") or []):
            plan.setdefault((p["wh_id"], pid), []).append((exp, q_))
    stock_deltas = [(p["wh_id"], pid, -q) for pid, q in qty_by_pid.items()]
    total = sum(it["qty"] * it.get("price", 0) for it in p["items"])
    reason = (p.get("reason") or "").strip()
    # Без причины — просто «Списание:», а не «Списание (не указана):»
    head = f"Списание ({reason})" if reason and reason != "не указана" \
        else "Списание"
    summary = (f"{head}: склад {p['wh_name']}, "
               f"{len(p['items'])} поз. на {fmt_num(total)} сом")
    extra = {"items": [{k: it.get(k) for k in ("name", "volume", "qty", "box_qty",
                                               "price", "expiry", "product_id")}
                       for it in p["items"]],
             "total": total, "reason": p["reason"]}
    if p.get("approver_id"):
        extra["approved_by"] = p["approver_id"]
    op_id, _ = db.commit_operation(
        p["user_id"], "writeoff", p["wh_id"], None, summary, stock_deltas, [],
        extra, batch_plan=plan or None)
    return op_id, summary, total


async def start_writeoff(update, context, actor, data):
    wh, err = resolve_warehouse(actor, str(data.get("warehouse") or "").strip())
    if err:
        await update.message.reply_text(err, parse_mode="HTML")
        return
    if not is_admin(actor) and not wh["full_mode"]:
        await update.message.reply_text(TRANSITION_HINT)
        return
    try:
        items, warnings = parse_items(data.get("items") or [],
                                       src_text=str(data.get("_src_text") or ""))
    except ValueError as e:
        await update.message.reply_text(f"⚠️ {e}")
        _note_outcome(update, f"операция НЕ создана — {str(e)[:160]}")
        return
    for it, raw in zip(items, data.get("items") or []):
        if isinstance(raw, dict) and raw.get("expiry"):
            exp = _norm_expiry(raw["expiry"])
            if exp:
                it["expiry"] = exp
    if not [it for it in items if it.get("product_id")]:
        await update.message.reply_text(
            "⚠️ Ни один товар не распознан по прайсу — списание не создано.")
        return

    payload = {
        "kind": "writeoff", "user_id": actor["id"], "chat_id": update.effective_chat.id,
        "wh_id": wh["id"], "wh_name": wh["name"],
        "reason": str(data.get("reason") or "").strip() or "не указана",
        "items": items, "warnings": warnings,
    }

    # Несуществующий срок на источнике: отказ до N-й попытки (25.09.2026)
    refuse, note = _expiry_attempt_gate(actor, payload)
    if refuse:
        await update.message.reply_text(refuse, parse_mode="HTML")
        _note_outcome(update, "операция НЕ создана — срока нет на складе")
        return
    if note:
        payload["warnings"] = [note] + list(payload["warnings"])
    short = _short_expiry_items(payload)
    if short:
        await update.message.reply_text(_short_expiry_text(payload, short),
                                        parse_mode="HTML")
        _note_outcome(update, "операция НЕ создана — партии не хватает")
        return

    # Товар уходит со склада без денег — проводит только админ.
    if not is_admin(actor):
        payload["approver_id"] = ADMIN_ID
        payload["requester_name"] = actor["name"]
        token = new_pending(payload, ttl=APPROVAL_TTL)
        try:
            await context.bot.send_message(
                ADMIN_ID, writeoff_summary(payload), parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Провести", callback_data=f"ok:{token}"),
                    InlineKeyboardButton("❌ Отклонить", callback_data=f"no:{token}"),
                ]]))
        except Exception:
            log.exception("Не удалось отправить списание админу")
            PENDING.pop(token, None)
            await update.message.reply_text("⚠️ Не удалось отправить админу. Попробуйте позже.")
            return
        await update.message.reply_text(
            f"📨 Списание со склада «{esc(wh['name'])}» отправлено админу "
            f"на подтверждение. Я сообщу результат.", parse_mode="HTML")
        return

    token = new_pending(payload)
    await update.message.reply_text(writeoff_summary(payload), parse_mode="HTML",
                                    reply_markup=confirm_kb(token))


# ---------- Минимальные остатки ----------

def low_stock_hits(stock_deltas):
    """Товары, у которых списание пробило порог минимума (было >= min, стало < min)."""
    hits = []
    for wh_id, pid, delta in stock_deltas:
        if delta >= 0:
            continue
        m = db.min_stock_get(wh_id, pid)
        if not m:
            continue
        new_qty = db.stock_qty(wh_id, pid)
        old_qty = new_qty - delta
        if new_qty < m <= old_qty:
            hits.append((wh_id, pid, new_qty, m))
    return hits


async def alert_low_stock(context, stock_deltas):
    """Предупреждает админа и чат-ленту склада о пробитии минимума."""
    for wh_id, pid, new_qty, m in low_stock_hits(stock_deltas):
        wh = db.warehouse_by_id(wh_id)
        p = prices.BY_ID.get(pid)
        if wh is None or p is None:
            continue
        text = (f"📉 <b>Заканчивается товар</b> на складе «{esc(wh['name'])}»:\n"
                f"{esc(p['name'])} {esc(p['volume'])} — осталось <b>{new_qty} шт</b> "
                f"(минимум {m}).\nПора пополнить перемещением или приходом.")
        targets = {ADMIN_ID}
        if wh["feed_chat_id"]:
            targets.add(wh["feed_chat_id"])
        for t in targets:
            try:
                await context.bot.send_message(t, text, parse_mode="HTML")
            except Exception as e:
                log.warning("Не удалось отправить предупреждение о минимуме: %s", e)


def set_min_summary(p) -> str:
    lines = [f"📉 <b>Минимальные остатки — склад «{esc(p['wh_name'])}»</b>", ""]
    for it in p["items"]:
        if it["qty"] > 0:
            lines.append(f"• {esc(it['name'])} {esc(it['volume'])} — минимум <b>{it['qty']} шт</b>")
        else:
            lines.append(f"• {esc(it['name'])} {esc(it['volume'])} — <i>убрать порог</i>")
    lines.append("")
    lines.append("Когда остаток опустится ниже минимума, бот предупредит вас и чат склада.")
    lines.append("Сохранить?")
    return "\n".join(lines)


async def start_set_min(update, context, actor, data):
    if not can_transfer(actor):
        await update.message.reply_text("⛔ Минимальные остатки настраивает админ или старший.")
        return
    wh, err = resolve_warehouse(actor, str(data.get("warehouse") or "").strip())
    if err:
        await update.message.reply_text(err, parse_mode="HTML")
        return
    items, missing = [], []
    for it in (data.get("items") or []):
        name = str(it.get("name") or "").strip()
        volume = str(it.get("volume") or "").strip()
        try:
            qty = int(float(it.get("qty")))
        except (TypeError, ValueError):
            qty = -1
        product = prices.match_product(name, volume)
        if product is None or qty < 0:
            missing.append(f"{name} {volume}")
            continue
        items.append({"product_id": product["id"], "name": product["name"],
                      "volume": product["volume"], "qty": qty})
    if not items:
        # Показываем, ЧТО не узнали — иначе непонятно, что исправлять
        await update.message.reply_text(
            "⚠️ Ни один товар не распознан по прайсу:\n• "
            + "\n• ".join(esc(m) for m in missing[:10])
            + ("\n…" if len(missing) > 10 else "")
            + "\nПроверьте названия и фасовки: /pricepdf", parse_mode="HTML")
        return
    payload = {
        "kind": "set_min", "user_id": actor["id"], "chat_id": update.effective_chat.id,
        "wh_id": wh["id"], "wh_name": wh["name"], "items": items,
    }
    token = new_pending(payload)
    text = set_min_summary(payload)
    if missing:
        text = "⚠️ Не найдены в прайсе: " + ", ".join(esc(x) for x in missing) + "\n\n" + text
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=confirm_kb(token))


async def minstock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    whs_group, in_group = await _group_only_feed_whs(update, actor)
    if in_group:
        if whs_group:
            await _minstock_report(update, whs_group, actor, {})
        return
    arg = " ".join(context.args).strip() if context.args else ""
    if arg and arg.lower() not in ("all", "все", "всё"):
        # Отчёт, а не операция: хватает права просмотра (/watch у снабженца)
        wh = db.warehouse_by_name(arg)
        if wh is None or not db.can_view_warehouse(actor, wh["id"]):
            await update.message.reply_text(
                f"Склад «{esc(arg)}» не найден или нет доступа.", parse_mode="HTML")
            return
        whs = [wh]
    else:
        whs = db.visible_warehouses(actor)
        if not arg and await _maybe_ask_warehouse(update, actor, "minstock"):
            return
    await _minstock_report(update, whs, actor, {})


async def _minstock_report(update, whs, actor, params):
    lines = []
    for wh in whs:
        mmap = db.min_stock_map(wh["id"])
        lines.append(f"📉 <b>Минимумы — склад «{esc(wh['name'])}»</b>")
        if not mmap:
            lines.append("— пороги не заданы —")
        else:
            smap = db.stock_map(wh["id"])
            for p in prices.PRICE_LIST_DATA:
                m = mmap.get(p["id"])
                if m is None:
                    continue
                have = smap.get(p["id"], 0)
                mark = " ⚠️ ниже минимума!" if have < m else ""
                lines.append(f"{esc(p['name'])} {esc(p['volume'])} — {have} шт "
                             f"(минимум {m}){mark}")
        lines.append("")
    lines.append("Задать: напишите «минимум для Каракола: Альтопен 100мл 20 шт» (админ/старший)")
    await send_long(update.message, "\n".join(lines))


# ---------- Кнопки ----------

def _batch_src_wh(p):
    """Склад, с которого списываются партии: у перемещения — источник.
    None — списывать неоткуда (приход товара извне)."""
    if p.get("kind") == "transfer":
        return p.get("from_wh_id")
    return p.get("wh_id")


def _dated_batches(src_wh, pid):
    """Партии товара с известным сроком годности («без срока» не в счёт)."""
    return [b for b in db.product_batches_of(src_wh, pid) if b["expiry"]]


# Кнопка «партия без срока»: пустой выбор означает FEFO, поэтому партию
# без срока кодируем отдельным знаком (иначе выбор «без срока» списывал
# бы самую старую датированную партию).
BATCH_NO_EXPIRY = "~"


def _choice_batch(choice):
    """Выбор кнопкой -> срок партии для плана списания.
    None — выбора нет («сначала старые», FEFO). Список [[срок, шт], ...] —
    разделение одной позиции по нескольким партиям (кнопка «Разделить»,
    просьба владельца 01.09.2026) — возвращается как есть."""
    if not choice:
        return None
    if isinstance(choice, list):
        return choice
    return "" if choice == BATCH_NO_EXPIRY else choice


def _choice_rows(choice, qty):
    """Выбор партии -> строки плана [(срок, шт), ...]; None — FEFO."""
    picked = _choice_batch(choice)
    if picked is None:
        return None
    if isinstance(picked, list):
        return [("" if e == BATCH_NO_EXPIRY else e, int(q)) for e, q in picked]
    return [(picked, qty)]


# Кто отвечает текстом на вопрос «сколько из какой партии?»:
# (chat_id, user_id) -> токен заявки
AWAIT_SPLIT = {}


def _parse_split(text: str):
    """«150 до 01.2028, 100 до 04.2028» / «100 04.28; 50 без срока» ->
    [(срок, шт), ...]; непонятно — None. Порядок «срок шт» тоже годится."""
    out = []
    if re.search(r"\bкор", text or "", re.IGNORECASE):
        return None   # коробки — только штуками, иначе сумма не сойдётся
    for part in re.split(r"[,;\n]+|\s+и\s+", text or ""):
        part = part.strip()
        if not part:
            continue
        if re.search(r"без\s*срока", part, re.IGNORECASE):
            exp = ""
            rest = re.sub(r"без\s*срока", " ", part, flags=re.IGNORECASE)
        else:
            m = re.search(r"\d{1,2}\s*[./-]\s*\d{2,4}", part)
            if not m:
                return None
            exp = _norm_expiry(m.group(0))
            if not exp:
                return None
            rest = part[:m.start()] + " " + part[m.end():]
        nums = re.findall(r"\d+", rest)
        if len(nums) != 1:
            return None
        out.append((exp, int(nums[0])))
    return out or None


def _batch_pick_rows(p, idx: int, item: dict, exp: str):
    """Нажата кнопка партии exp для строки item (решение владельца
    29.10.2026: «никаких призраков» — кнопка партии больше НИКОГДА не
    уводит партию в минус; правило 25.07 «продавец знает, какую коробку
    взял» отменено, потому что все призраки трёх складов родились именно
    из него).

    Возвращает (choice, note, short):
    • choice — что записать в batch_choices: срок (партии хватает), список
      [[срок|"~", шт], ...] (партии меньше строки — берём её целиком,
      остаток добираем «сначала старые» из следующих партий), "" — FEFO
      (кнопка устарела: такой партии на складе уже нет);
    • note — текст для всплывашки, когда план разложился по нескольким
      партиям (пусто — обычный выбор);
    • short — сколько штук всего доступно, если товара НЕ хватает даже по
      всем партиям (тогда choice=None, операцию проводить нельзя)."""
    src_wh = _batch_src_wh(p)
    pid = item.get("product_id") or 0
    raw = db.product_batches_of(src_wh, pid)
    if exp not in {b["expiry"] for b in raw}:
        return "", "", None
    reserved = _reserved_batches(p, idx).get(pid, {}) if idx else {}
    avail = [(b["expiry"], b["qty"] - reserved.get(b["expiry"], 0)) for b in raw]
    avail = [(e, q) for e, q in avail if q > 0]
    left = dict(avail).get(exp, 0)
    qty = int(item["qty"])
    if left >= qty:
        return (exp if exp else BATCH_NO_EXPIRY), "", None
    rows = [(exp, left)] if left > 0 else []
    rest = qty - left
    # Перемещение/списание — срок обязателен, партия «без срока» в
    # добор не идёт (ей всё равно спросили бы дату текстом).
    pool = [(e, q) for e, q in avail
            if e != exp and (e or p.get("kind") not in EXPIRY_REQUIRED_KINDS)]
    for e, q in pool:               # product_batches_of уже даёт FEFO-порядок
        take = min(rest, q)
        if take > 0:
            rows.append((e, take))
            rest -= take
        if not rest:
            break
    if rest > 0:
        return None, "", qty - rest
    label = lambda e: f"до {e}" if e else "без срока"
    note = (f"В партии {label(exp)} только {left} шт из {qty} — взял их, "
            f"остальное по сроку: "
            + ", ".join(f"{label(e)} — {q} шт" for e, q in rows[1 if left > 0 else 0:])
            + ". В минус ничего не ушло.")
    return [[e or BATCH_NO_EXPIRY, q] for e, q in rows], note, None


def _reserved_batches(p, upto: int) -> dict:
    """Сколько штук по партиям уже «заняли» строки выше позиции upto
    (инцидент 30.09.2026, накладная №948: Альтопен-Форте плюс 1 л шёл двумя
    строками 72 + 48, на втором вопросе кнопка всё ещё показывала
    «11.2028 — 72 шт», и вторая строка тоже ушла в старую партию — минус).
    Явный выбор и «разделить» — как выбрано; FEFO — по порядку партий с
    учётом уже занятого. Возвращает {product_id: {срок: шт}}."""
    src_wh = _batch_src_wh(p)
    reserved = {}
    if not src_wh:
        return reserved
    choices = p.get("batch_choices") or {}
    for j, it in enumerate(p["items"]):
        if j >= upto:
            break
        pid = it.get("product_id")
        if not pid:
            continue
        r = reserved.setdefault(pid, {})
        rows = _choice_rows(choices.get(str(j)), it["qty"]) if str(j) in choices else None
        if rows:
            for e, qn in rows:
                r[e] = r.get(e, 0) + qn
            continue
        # Перемещение/списание с ЯВНЫМ сроком строки списывает именно его
        # (_fill_src_batches) — учитываем как явный выбор (ревизия
        # 18.10.2026: иначе кнопка второй строки предлагала уже занятую
        # партию и выбор давал призрак). Срок из ответа на вопрос бота
        # (expiry_asked) на источнике не списывается — не считаем.
        exp = "" if it.get("expiry_asked") else (it.get("expiry") or "")
        if exp and p.get("kind") in EXPIRY_REQUIRED_KINDS:
            r[exp] = r.get(exp, 0) + it["qty"]
            continue
        rest = it["qty"]
        for b in db.product_batches_of(src_wh, pid):
            take = min(rest, max(b["qty"] - r.get(b["expiry"], 0), 0))
            if take:
                r[b["expiry"]] = r.get(b["expiry"], 0) + take
                rest -= take
            if not rest:
                break
    return reserved


def _batch_options(p, pid, qty, reserved=None):
    """Партии товара для кнопок «какую партию?».

    Продажа — все партии, что реально лежат на складе (в том числе без
    срока): продавец должен сказать, какую коробку взял. Перемещение и
    списание — только датированные и только если их хватает: без срока
    такую операцию всё равно не проводим, спросим дату текстом.
    reserved — {срок: шт}, уже занятое строками выше (_reserved_batches):
    партия, которую они выбрали целиком, не предлагается."""
    src_wh = _batch_src_wh(p)
    if not src_wh:
        return []
    batches = db.product_batches_of(src_wh, pid)
    if reserved:
        batches = [{"expiry": b["expiry"],
                    "qty": b["qty"] - reserved.get(b["expiry"], 0)}
                   for b in batches]
        batches = [b for b in batches if b["qty"] > 0]
    if p.get("kind") in EXPIRY_REQUIRED_KINDS:
        dated = [b for b in batches if b["expiry"]]
        return dated if sum(b["qty"] for b in dated) >= qty else []
    return batches


def _batch_questions(p):
    """Позиции, для которых нужно спросить партию кнопками: у товара на складе
    несколько партий, срок не указан явно, выбор ещё не сделан."""
    need = []
    choices = p.get("batch_choices") or {}
    # Возврат КЛАДЁТ товар на склад — партии склада тут ни при чём,
    # у него спрашивается срок с упаковки текстом (_expiry_questions).
    if p.get("kind") == "return":
        return need
    if not _batch_src_wh(p):
        return need
    for i, it in enumerate(p["items"]):
        pid = it.get("product_id")
        if not pid or str(i) in choices or it.get("expiry"):
            continue
        reserved = _reserved_batches(p, i).get(pid) if i else None
        batches = _batch_options(p, pid, it["qty"], reserved)
        if len(batches) > 1:
            need.append((i, it, batches))
    return need


# Операции, в которых товар уходит со склада и срок годности обязателен
# (просьба владельца 01.08.2026: «без срока не пропускать»).
EXPIRY_REQUIRED_KINDS = ("transfer", "writeoff")

# У кого бот ждёт срок годности текстом: (chat_id, user_id) -> токен заявки
AWAIT_EXPIRY = {}


def _expiry_questions(p):
    """Позиции, по которым срок годности неизвестен: датированных партий на
    складе-источнике не хватает на списываемое количество. Такую операцию
    не проводим, пока сотрудник не назовёт срок с упаковки.

    Возврат (решение владельца 03.08.2026, вариант «как у списания»):
    срок обязателен для КАЖДОЙ позиции без явного срока — упаковка
    физически в руках, раньше возврат молча падал в ближайшую датированную
    партию и /expiry привирал."""
    need = []
    if p.get("kind") == "return":
        for i, it in enumerate(p["items"]):
            if it.get("product_id") and not it.get("expiry"):
                need.append((i, it))
        return need
    if p.get("kind") not in EXPIRY_REQUIRED_KINDS:
        return need
    src_wh = _batch_src_wh(p)
    if not src_wh:
        # ПРИХОД товара извне (перемещение без склада-источника): срок
        # обязателен для каждой позиции — партия ляжет на склад с этим
        # сроком (решение владельца 09.08.2026: «без сроков годности
        # ни перемещения, ни пополнения»).
        for i, it in enumerate(p["items"]):
            if it.get("product_id") and not it.get("expiry"):
                need.append((i, it))
        return need
    choices = p.get("batch_choices") or {}
    for i, it in enumerate(p["items"]):
        pid = it.get("product_id")
        if not pid or it.get("expiry") or _choice_batch(choices.get(str(i))):
            continue
        if sum(b["qty"] for b in _dated_batches(src_wh, pid)) < it["qty"]:
            need.append((i, it))
    return need


async def _ask_expiry(q, context, p, question, chat_id, user_id):
    """Просит написать срок годности текстом и запоминает, кого ждём.

    По заявке сотрудника вопрос уходит и САМОМУ сотруднику — упаковка у
    него на складе (просьба владельца 01.08.2026); админ при этом тоже
    может ответить, принимается первый ответ."""
    i, it = question
    keys = [(chat_id, user_id)]
    requester = None
    if (p.get("approver_id") and p.get("chat_id")
            and p.get("user_id") and p["user_id"] != user_id):
        requester = db.get_user(p["user_id"])
        if requester:
            keys.append((p["chat_id"], p["user_id"]))
    # Один вопрос о сроке за раз: второй вопрос затирал бы первый, и ответ
    # молча уходил бы не в ту операцию (находка ревизии 01.08.2026).
    for k in keys:
        old = AWAIT_EXPIRY.get(k) or AWAIT_SPLIT.get(k)
        if old and get_pending(old) is not None:
            token = new_pending(p, ttl=p.get("ttl", PENDING_TTL))
            await q.edit_message_text(
                "⏸ Уже висит вопрос о сроке годности по другой операции.\n"
                "Сначала нужно ответить на него (или нажать там «Отмена»), "
                "затем нажмите «Продолжить» здесь.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔁 Продолжить", callback_data=f"ok:{token}")],
                    [InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")]]))
            return
    p["awaiting_expiry"] = i
    token = new_pending(p, ttl=p.get("ttl", PENDING_TTL))
    src_name = p.get("from_wh_name") or p.get("wh_name")
    what = {"transfer": "перемещение", "writeoff": "списание",
            "return": "возврат"}.get(p["kind"], "операцию")
    arrival = p["kind"] == "transfer" and _batch_src_wh(p) is None
    if arrival:
        what = "приход"
    if p["kind"] == "return":
        why = ("Возврат кладёт товар на склад — посмотрите срок годности "
               "на упаковке возвращаемого товара.")
    elif arrival:
        why = ("Приход товара на склад: партия запишется со сроком "
               "с упаковки.")
    else:
        src_wh = _batch_src_wh(p)
        dated = sum(b["qty"] for b in _dated_batches(src_wh, it.get("product_id") or 0))
        if dated:
            why = (f"Датированных партий на складе «{esc(src_name)}» хватает "
                   f"только на {dated} шт из {it['qty']}.")
        else:
            why = (f"На складе «{esc(src_name)}» у этого товара не записан "
                   f"срок годности.")
    head = (f"📅 <b>{esc(it['name'])} {esc(it['volume'])} — {it['qty']} шт</b>\n"
            f"{why}\n\n")
    ask = (f"Посмотрите на упаковку и напишите срок ответным сообщением — "
           f"например: <b>11.2028</b>\n"
           f"Без срока годности {what} не провожу.")
    sent_to_requester = False
    if requester:
        try:
            await context.bot.send_message(
                p["chat_id"],
                head + f"Это по вашей заявке ({what}). " + ask,
                parse_mode="HTML")
            sent_to_requester = True
        except Exception:
            log.warning("Не удалось отправить вопрос о сроке сотруднику %s — "
                        "спрошу подтверждающего", requester["name"])
    AWAIT_EXPIRY[(chat_id, user_id)] = token
    if sent_to_requester:
        AWAIT_EXPIRY[(p["chat_id"], p["user_id"])] = token
        text = (head + f"📨 Вопрос отправлен сотруднику "
                f"<b>{esc(requester['name'])}</b> — упаковка у него на "
                f"складе. Можете ответить и сами: напишите срок сюда "
                f"(например: <b>11.2028</b>). Принимается первый ответ.")
    else:
        text = head + ask
    # Кнопку «Отмена» показываем только тому, кто вправе её нажать
    # (у заявки сотрудника — только подтверждающий админ).
    kb = None
    if not p.get("approver_id") or user_id == p.get("approver_id"):
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")]])
    await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)


async def _ask_batch(q, p, question):
    """Кнопки «какую партию?» для одной позиции накладной/перемещения."""
    i, it, batches = question
    # Сохраняем исходный TTL заявки: перемещение, ждавшее админа сутки, не
    # должно после вопроса о партии жить 15 минут. В кнопке — сам срок,
    # а не порядковый номер (за время вопросов список партий мог измениться).
    token = new_pending(p, ttl=p.get("ttl", PENDING_TTL))
    kb = [[InlineKeyboardButton(
        (f"📅 до {b['expiry']} — {b['qty']} шт" if b["expiry"]
         else f"📦 Без срока — {b['qty']} шт"),
        callback_data=f"pbat:{token}:{i}:{b['expiry'] or BATCH_NO_EXPIRY}")]
        for b in batches]
    fefo = ("🔀 Сначала старые"
            + (f" (до {batches[0]['expiry']})" if batches[0]["expiry"] else ""))
    kb.append([InlineKeyboardButton(fefo, callback_data=f"pbat:{token}:{i}:fefo")])
    # Часть из одной партии, часть из другой — количество по партиям
    # пишется текстом (просьба владельца 01.09.2026: «150 из старой,
    # 100 из новой» кнопками не выбрать).
    kb.append([InlineKeyboardButton("✏️ Разделить по партиям",
                                    callback_data=f"pbs:{token}:{i}")])
    kb.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
    verb = {"transfer": "Какую партию перемещаете?",
            "writeoff": "Какую партию списываете?"}.get(
                p["kind"], "Из какой партии продаёте?")
    note = ""
    if i and _reserved_batches(p, i).get(it.get("product_id")):
        note = ("\n⚠️ Остатки партий показаны с учётом строк этого же товара "
                "выше — из них уже выбрано.")
    await q.edit_message_text(
        f"📅 <b>{esc(it['name'])} {esc(it['volume'])} — {it['qty']} шт</b>\n"
        f"На складе несколько партий с разными сроками. {verb}{note}\n"
        f"<i>Если в партии меньше, чем нужно, — возьму её целиком, остальное "
        f"из следующих по сроку. В минус партии не уходят.</i>",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))


class _MsgResponder:
    """Заглушка callback-кнопки: продолжение диалога обычным сообщением
    (сотрудник ответил сроком годности текстом, кнопки уже нет)."""

    def __init__(self, message):
        self.message = message

    async def edit_message_text(self, text, **kwargs):
        await self.message.reply_text(text, **kwargs)

    async def answer(self, *args, **kwargs):
        return None


async def _continue_op(q, context, actor, p, chat_id, user_id):
    """Дозадаёт вопросы (партия кнопками, срок годности текстом) и проводит
    операцию, когда спрашивать больше нечего."""
    need = _batch_questions(p)
    if need:
        await _ask_batch(q, p, need[0])
        return
    need = _expiry_questions(p)
    if need:
        await _ask_expiry(q, context, p, need[0], chat_id, user_id)
        return
    if p["kind"] == "transfer":
        await _finish_transfer(q, context, actor, p)
    elif p["kind"] == "writeoff":
        await _finish_writeoff(q, context, actor, p)
    elif p["kind"] == "return":
        await _finish_return(q, context, actor, p)
    elif p["kind"] == "amend_invoice":
        await _finish_amend(q, context, actor, p)
    else:
        await _finish_invoice(q, context, actor, p)


async def _finish_amend(q, context, actor, p):
    """Проведение замены/дополнения накладной после выбора партий."""
    # Остаток мог измениться, пока висел вопрос о партии (см. _finish_invoice).
    back = {int(k): v for k, v in (p.get("returned_qty") or {}).items()}
    for it in p["items"][:p.get("old_count") or 0]:
        if it.get("product_id"):
            back[it["product_id"]] = back.get(it["product_id"], 0) + it["qty"]
    lack = insufficient_stock(p["wh_id"], p["items"], extra_available=back)
    if lack:
        await q.edit_message_text(lack_message(lack), parse_mode="HTML")
        return
    try:
        # Сторно старой и проведение новой — одна транзакция в базе.
        op_id, client_label, old_debt, total, summary = commit_invoice(
            p, replace_op_id=p["old_op_id"])
    except ValueError as e:
        await q.edit_message_text(
            f"⚠️ Не удалось заменить накладную №{p['old_op_id']}: {esc(str(e))}",
            parse_mode="HTML")
        return
    # Замена УЖЕ в базе — сбой уведомлений/PDF не должен выглядеть как
    # «не проведено», иначе повтор даст «уже отменена» и панику (тот же
    # класс бага, что чинили в _finish_invoice 27.07; аудит 02.08.2026).
    try:
        await q.edit_message_text(
            f"✅ Накладная №{p['old_op_id']} отменена, вместо неё проведена "
            f"№{op_id}.")
        await send_invoice_pdf(context, p["chat_id"], client_label, p,
                               old_debt, total, op_id=op_id)
        await notify_admin(context, actor,
                           f"замена накладной №{p['old_op_id']} → №{op_id}: {summary}")
        author_id = p.get("op_user_id") or p["user_id"]
        actor_name = db.get_user(author_id)["name"]
        if not _feed_muted(author_id, p["wh_id"]):
            await feed_invoice_pdf(
                context, p["wh_id"], client_label, p, old_debt, total,
                caption=(f"🔁 <b>{esc(actor_name)}</b> — {esc(summary)}\n"
                         f"Замена накладной №{p['old_op_id']}"),
                exclude_chat_id=p["chat_id"], op_id=op_id)
        await alert_low_stock(context, [
            (p["wh_id"], it["product_id"], -it["qty"])
            for it in p["items"] if it.get("product_id")])
    except Exception:
        log.exception("Замена №%s→№%s проведена, уведомления не дошли",
                      p["old_op_id"], op_id)
        try:
            await q.edit_message_text(
                f"✅ Замена ПРОВЕДЕНА (№{p['old_op_id']} → №{op_id}), "
                f"но часть уведомлений/PDF не отправилась. Повторно "
                f"проводить НЕ нужно — документ: /op {op_id}")
        except Exception:
            pass


async def _finish_return(q, context, actor, p):
    """Проведение возврата после вопросов о сроке годности."""
    op_id, client_label, old_debt, total, summary = commit_return(p)
    # Возврат УЖЕ в базе — сбой уведомлений/PDF не должен выглядеть как
    # «не проведено» (тот же принцип, что в _finish_invoice).
    try:
        await q.edit_message_text(f"✅ Возврат №{op_id} проведён.")
        # Возвратная накладная С ЦЕНАМИ И ДОЛГОМ — только в личку (ревизия
        # 27.08.2026: возврат, созданный в чате склада, отправлял её в общий
        # чат — ровно тот долг, который прячет /hidedebts). Если возврат
        # писали в группе, платная версия уходит нажавшему кнопку (админу).
        priced_dest = p["chat_id"] if p["chat_id"] > 0 else q.from_user.id
        await send_return_pdf(context, priced_dest, client_label, p, old_debt, total)
        if p.get("approver_id"):
            try:
                await context.bot.send_message(
                    p["chat_id"],
                    f"✅ Админ подтвердил возврат (операция №{op_id}).",
                    parse_mode="HTML")
            except Exception:
                log.warning("Не удалось уведомить заявителя")
        actor_name = db.get_user(p["user_id"])["name"]
        note = "Подтвердил админ" if p.get("approver_id") else ""
        # В ленту — PDF без цен и долга (просьба владельца 18.08.2026),
        # вместо текстовой сводки с хвостом «долг: N сом». Если возврат
        # создан прямо в чате склада, безопасный PDF идёт и туда (раньше
        # exclude гасил ленту, а в чат уезжала платная версия).
        await feed_return_pdf(context, p["wh_id"], client_label, p, op_id,
                              actor_name, note,
                              exclude_chat_id=p["chat_id"] if p["chat_id"] > 0 else None)
    except Exception:
        log.exception("Возврат №%s проведён, уведомления не дошли", op_id)
        try:
            await q.edit_message_text(
                f"✅ Возврат №{op_id} ПРОВЕДЁН, но часть уведомлений/PDF не "
                f"отправилась. Повторно проводить НЕ нужно — детали: /op {op_id}")
        except Exception:
            pass


async def _finish_invoice(q, context, actor, p):
    """Проведение накладной после всех проверок и выбора партий."""
    # Пока висел вопрос «из какой партии продано?», товар могли продать —
    # запрет «сверх остатка не проводить» (решение владельца 21.07.2026)
    # обходился этим окном (находка ревизии 17.08.2026).
    lack = insufficient_stock(p["wh_id"], p["items"])
    if lack:
        await q.edit_message_text(lack_message(lack), parse_mode="HTML")
        return
    if p.get("client_id") is None:
        # Клиент мог появиться, пока заявка ждала кнопки (вторая
        # накладная, add_clients) — иначе INSERT упадёт по UNIQUE.
        existing = db.client_exact(p["wh_id"], p.get("client_name") or "")
        if existing is not None:
            p["client_id"] = existing["id"]
            apply_client_prices(p)   # спеццены появившегося клиента (06.09.2026)
    op_id, client_label, old_debt, total, summary = commit_invoice(p)
    # Операция УЖЕ в базе — любые сбои дальше (Telegram, PDF) не должны
    # выглядеть как «не проведено», иначе сотрудник повторит накладную
    # и задвоит её (находка аудита 27.07.2026).
    try:
        await q.edit_message_text(f"✅ Накладная №{op_id} проведена.")
        if p.get("approver_id"):
            try:
                await context.bot.send_message(
                    p["chat_id"],
                    f"✅ Админ подтвердил накладную №{op_id} клиенту "
                    f"«{esc(client_label)}».", parse_mode="HTML")
            except Exception:
                log.warning("Не удалось уведомить заявителя о накладной")
        await send_invoice_pdf(context, p["chat_id"], client_label, p, old_debt,
                               total, op_id=op_id)
        await notify_admin(context, actor, summary)
        # В ленту склада — только PDF со сводкой в подписи (без
        # отдельного текстового сообщения, просьба владельца 21.07.2026).
        actor_name = db.get_user(p["user_id"])["name"]
        if not _feed_muted(p["user_id"], p["wh_id"]):
            await feed_invoice_pdf(
                context, p["wh_id"], client_label, p, old_debt, total,
                caption=f"🧾 <b>{esc(actor_name)}</b> — {esc(summary)}",
                exclude_chat_id=p["chat_id"], op_id=op_id)
        await alert_low_stock(context, [
            (p["wh_id"], it["product_id"], -it["qty"])
            for it in p["items"] if it.get("product_id")])
    except Exception:
        log.exception("Накладная №%s проведена, но уведомления не дошли", op_id)
        try:
            await q.edit_message_text(
                f"✅ Накладная №{op_id} ПРОВЕДЕНА, но часть уведомлений/PDF "
                "не отправилась. Повторно проводить НЕ нужно — документ: "
                f"/op {op_id}")
        except Exception:
            pass


def _fill_src_batches(p):
    """Раскладка списания по партиям склада-источника: явный срок / выбор
    кнопкой / «сначала старые». Срок, названный в ответ на вопрос бота
    (expiry_asked), к партиям источника не применяется — товар лежит там
    без срока, списываем как есть, а сам срок уезжает с товаром.

    used: снимок партий читается из базы ДО проведения, поэтому две строки
    одного товара без учёта друг друга списывали бы одну и ту же партию
    дважды (ревизия 01.08.2026) — занятое предыдущими строками вычитаем."""
    src_wh = _batch_src_wh(p)
    if not src_wh:
        return
    choices = p.get("batch_choices") or {}
    used = {}

    def take_from(pid, exp, qty):
        used[(pid, exp)] = used.get((pid, exp), 0) + qty
        return (exp, qty)

    for i, it in enumerate(p["items"]):
        pid = it.get("product_id")
        if not pid:
            continue
        exp = "" if it.get("expiry_asked") else (it.get("expiry") or "")
        if not exp:
            rows_ = _choice_rows(choices.get(str(i)), it["qty"])
            if rows_ is not None:
                it["src_batches"] = [take_from(pid, e, q_) for e, q_ in rows_]
                continue
        if exp:
            it["src_batches"] = [take_from(pid, exp, it["qty"])]
            continue
        rows_, rest = [], it["qty"]
        for b in db.product_batches_of(src_wh, pid):
            avail = b["qty"] - used.get((pid, b["expiry"]), 0)
            take = min(rest, avail)
            if take > 0:
                rows_.append(take_from(pid, b["expiry"], take))
                rest -= take
            if not rest:
                break
        if rest:
            rows_.append(take_from(pid, "", rest))
        it["src_batches"] = rows_


def _writeoff_pdf(p, op_id, total):
    """Акт списания PDF — состав виден в ленте склада (просьба владельца
    08.08.2026: «в общий чат — PDF-файл с составом списания»)."""
    rows = []
    for it in p["items"]:
        srcs = it.get("src_batches") or []
        if len(srcs) > 1:
            exp_cell = [f"{e or 'без срока'} — {q_} шт" for e, q_ in srcs]
        elif srcs:
            exp_cell = srcs[0][0] or "без срока"
        else:
            exp_cell = it.get("expiry") or "—"
        price = it.get("price") or 0
        rows.append([str(it["name"]).split("(")[0].strip(),
                     str(it.get("volume") or ""), f"{it['qty']} шт",
                     fmt_num(price), fmt_num(price * it["qty"]), exp_cell])
    reason = (p.get("reason") or "").strip()
    sub = (f"ОсОО «ВЕТОП» · склад {p['wh_name']} · "
           + datetime.now(BISHKEK).strftime("%d.%m.%Y"))
    if reason and reason != "не указана":
        sub += f" · причина: {reason}"
    return generate_report_pdf(
        f"АКТ СПИСАНИЯ № {op_id}", sub,
        [{"title": "Списанный товар",
          "headers": ["Товар", "Фасовка", "Кол-во", "Цена", "Сумма", "Срок"],
          "rows": rows, "widths": [46, 20, 18, 16, 21, 36],
          "numbered": True}],
        footer=f"Итого списано: {money(total)} (по ценам прайса)")


async def _finish_writeoff(q, context, actor, p):
    """Проведение списания после выбора партий и уточнения сроков."""
    # Перепроверка остатка на кнопке: заявка сотрудника могла ждать админа
    # до суток, товар за это время могли продать (минус допустим, как у
    # перемещения, но подтверждающий должен его увидеть).
    smap = db.stock_map(p["wh_id"])
    minus = [
        f"{it['name']} {it['volume']}: на складе "
        f"{smap.get(it['product_id'], 0)}, списываем {it['qty']}"
        for it in p["items"]
        if it.get("product_id") and smap.get(it["product_id"], 0) < it["qty"]]
    warn = ""
    if minus:
        warn = ("\n\n⚠️ Остаток изменился со времени заявки — уйдёт в минус:\n• "
                + "\n• ".join(minus) + "\nЕсли это неверно — отмените: /undo")
    bad_exp = _wrong_expiry_warnings(p)
    if bad_exp:
        warn += ("\n\n⚠️ Срок не совпадает с партиями склада:\n• "
                 + "\n• ".join(bad_exp)
                 + "\nЕсли срок ошибочный — «исправь срок ...» или /undo")
    short = _short_expiry_items(p)
    if short:
        await q.edit_message_text(
            _short_expiry_text(p, short) + "\n(заявка снята — отправьте заново)",
            parse_mode="HTML")
        return
    _fill_src_batches(p)
    op_id, summary, total = commit_writeoff(p)
    # Операция уже в базе — сбои уведомлений не должны выглядеть как
    # «не проведено» (см. _finish_invoice).
    try:
        await q.edit_message_text(
            f"✅ {esc(summary)} — проведено (операция №{op_id}).\n"
            f"Отменить: /undo {op_id}" + esc(warn), parse_mode="HTML")
        if p.get("approver_id"):
            try:
                await context.bot.send_message(
                    p["chat_id"],
                    f"✅ Админ подтвердил списание (операция №{op_id}): "
                    f"{esc(summary)}", parse_mode="HTML")
            except Exception:
                log.warning("Не удалось уведомить заявителя о списании")
        else:
            await notify_admin(context, actor, summary)
        # Акт списания PDF: нажавшему кнопку и в ленту склада одним
        # сообщением со сводкой в подписи (просьба владельца 08.08.2026)
        fname = f"акт_списания_{op_id}.pdf"
        try:
            await context.bot.send_document(
                chat_id=q.message.chat.id,
                document=InputFile(_writeoff_pdf(p, op_id, total),
                                   filename=fname),
                caption=f"🗑 Акт списания №{op_id}")
        except Exception as e:
            log.warning("Не удалось отправить акт списания: %s", e)
        wh_row = db.warehouse_by_id(p["wh_id"])
        if (wh_row and wh_row["feed_chat_id"]
                and wh_row["feed_chat_id"] not in (p["chat_id"],
                                                   q.message.chat.id)):
            actor_name = db.get_user(p["user_id"])["name"]
            try:
                await context.bot.send_document(
                    chat_id=wh_row["feed_chat_id"],
                    document=InputFile(_writeoff_pdf(p, op_id, total),
                                       filename=fname),
                    caption=f"🗑 <b>{esc(actor_name)}</b> — {esc(summary)}",
                    parse_mode="HTML")
            except Exception as e:
                log.warning("Не удалось отправить акт в ленту склада: %s", e)
        await alert_low_stock(context, [
            (p["wh_id"], it["product_id"], -it["qty"])
            for it in p["items"] if it.get("product_id")])
    except Exception:
        log.exception("Операция №%s проведена, но уведомления не дошли", op_id)
        try:
            await q.edit_message_text(
                f"✅ Списание ПРОВЕДЕНО (операция №{op_id}), но часть "
                "уведомлений не отправилась. Повторно проводить НЕ нужно — "
                f"документ: /op {op_id}")
        except Exception:
            pass


async def _finish_transfer(q, context, actor, p):
    """Проведение перемещения/прихода после проверок и выбора партий."""
    # Перепроверка остатка на кнопке: заявка могла ждать до суток,
    # товар за это время могли продать (минус допустим, но подтверждающий
    # должен его увидеть).
    warn = ""
    if p.get("from_wh_id"):
        smap = db.stock_map(p["from_wh_id"])
        minus = [
            f"{it['name']} {it['volume']}: на складе "
            f"{smap.get(it['product_id'], 0)}, забираем {it['qty']}"
            for it in p["items"]
            if it.get("product_id")
            and smap.get(it["product_id"], 0) < it["qty"]]
        if minus:
            warn = ("\n\n⚠️ Остаток изменился со времени заявки — "
                    "уйдёт в минус:\n• " + "\n• ".join(minus) +
                    "\nЕсли это неверно — отмените: /undo")
        # Названный срок против партий источника — заявка могла ждать
        # сутки, партии изменились; ошибочный срок должен быть виден
        # и в итоговом сообщении (инцидент 22.08.2026, Пенстоп-G).
        bad_exp = _wrong_expiry_warnings(p)
        if bad_exp:
            warn += ("\n\n⚠️ Срок не совпадает с партиями склада-источника:"
                     "\n• " + "\n• ".join(bad_exp) +
                     "\nЕсли срок ошибочный — напишите «исправь срок ...» "
                     "или отмените: /undo")
        short = _short_expiry_items(p)
        if short:
            # Партия уменьшилась, пока заявка ждала кнопки, — в минус не
            # уводим (29.10.2026), операцию не проводим.
            await q.edit_message_text(
                _short_expiry_text(p, short) + "\n(заявка снята — отправьте заново)",
                parse_mode="HTML")
            return
    _fill_src_batches(p)
    op_id, summary = commit_transfer(p)
    if not p.get("from_wh_id"):
        # Приход извне: заводские серии позиций — в справочник серий
        # (не учёт, только сведения для /expiry и документов).
        for it in p["items"]:
            if it.get("product_id") and it.get("lot"):
                db.lot_add(it["product_id"], it.get("expiry") or "",
                           it["lot"], note=f"приход №{op_id}")
    # Операция уже в базе — сбои уведомлений не должны выглядеть как
    # «не проведено» (см. _finish_invoice).
    try:
        await q.edit_message_text(
            f"✅ {esc(summary)} — проведено (операция №{op_id})." + esc(warn),
            parse_mode="HTML")
        note = ""
        if p.get("approver_id"):
            note = f"Заявка: {p.get('requester_name', '')}, подтвердил админ"
            try:
                await context.bot.send_message(
                    p["chat_id"],
                    f"✅ Ваша заявка проведена (операция №{op_id}): {esc(summary)}",
                    parse_mode="HTML")
            except Exception:
                log.warning("Не удалось уведомить заявителя")
        else:
            await notify_admin(context, actor, summary)
        # PDF со списком и сроками — в чаты-ленты складов операции
        # (просьба владельца 25.07.2026); нет ленты — подтвердившему.
        actor_name = db.get_user(p["user_id"])["name"]
        cap = f"📦 <b>{esc(actor_name)}</b> — {esc(summary)}"
        if note:
            cap += f"\n{esc(note)}"
        feed_chats = set()
        for wh_id_ in filter(None, (p["wh_id"], p.get("from_wh_id"))):
            wh_ = db.warehouse_by_id(wh_id_)
            if wh_ and wh_["feed_chat_id"]:
                feed_chats.add(wh_["feed_chat_id"])
        try:
            for chat_id_ in (feed_chats or {q.message.chat.id}):
                await send_transfer_pdf(context, chat_id_, p, op_id, summary,
                                        caption=cap)
        except Exception:
            log.exception("Не удалось отправить PDF прихода")
        if p["from_wh_id"]:
            await alert_low_stock(context, [
                (p["from_wh_id"], it["product_id"], -it["qty"])
                for it in p["items"] if it.get("product_id")])
    except Exception:
        log.exception("Операция №%s проведена, но уведомления не дошли", op_id)
        try:
            await q.edit_message_text(
                f"✅ Операция №{op_id} ПРОВЕДЕНА, но часть уведомлений/PDF "
                "не отправилась. Повторно проводить НЕ нужно — документ: "
                f"/op {op_id}")
        except Exception:
            pass


# ---------- Мост «Джарвис ↔ бот» (21.11.2026) ----------
# Ассистент владельца (чат Claude) через bridge.py читает базу и ПРЕДЛАГАЕТ
# сообщения боту. Ничего не обрабатывается без кнопки «Выполнить» у админа;
# дальше сообщение идёт обычным путём, как будто его написал сам админ
# (карточка операции по-прежнему ждёт «Провести»).

async def bridge_propose(app, messages, note=""):
    token = new_pending({"kind": "bridge", "user_id": ADMIN_ID, "chat_id": ADMIN_ID,
                         "messages": list(messages), "note": note})
    parts = ["🤖 <b>Джарвис предлагает отправить боту</b>"]
    if note:
        parts.append(f"<i>{esc(note)}</i>")
    for i, m in enumerate(messages, 1):
        head = f"<b>{i} из {len(messages)}</b>\n" if len(messages) > 1 else ""
        parts.append(f"{head}<code>{esc(m)}</code>")
    parts.append("Нажмите «Выполнить» — бот обработает это как ваше сообщение. "
                 "Операции после этого ещё ждут обычную кнопку «Провести».")
    text = "\n\n".join(parts)
    if len(text) > 4000:
        text = text[:3900] + "…</code>\n\n(текст длинный — показано начало)"
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Выполнить", callback_data=f"bg:{token}"),
        InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")]])
    await app.bot.send_message(ADMIN_ID, text, parse_mode="HTML", reply_markup=kb)
    return {"ok": True, "token": token, "count": len(messages)}


def _bridge_done() -> list:
    """Токены принятых предложений моста (в базе — общие для двух экземпляров
    бота при перекрытии деплоев)."""
    try:
        return list(json.loads(db.get_setting("bridge_done") or "[]"))
    except ValueError:
        return []


def _bridge_mark_done(token: str):
    db.set_setting("bridge_done", json.dumps((_bridge_done() + [token])[-30:]))


def _bridge_update(bot, message_id: int, text: str):
    """Сообщение «от админа в личке» для обычной очереди обработки."""
    return Update.de_json({"update_id": 0, "message": {
        "message_id": int(message_id or 0), "date": int(time.time()),
        "chat": {"id": ADMIN_ID, "type": "private"},
        "from": {"id": ADMIN_ID, "is_bot": False, "first_name": "Админ"},
        "text": text}}, bot)


async def bridge_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/bridge — мост с Джарвисом: статус, новый ключ, выключить."""
    actor = await _require_admin(update)
    if actor is None or update.effective_user.id != ADMIN_ID:
        return
    if not await _require_private(update):
        return
    arg = " ".join(context.args or []).strip().lower()
    if arg in ("выкл", "off", "стоп", "закрыть"):
        bridge.disable()
        await update.message.reply_text(
            "🔒 Мост закрыт. Старый ключ больше не работает.")
        return
    if arg in ("ключ", "новый", "key", "new", "вкл", "on"):
        token = bridge.new_token()
        await update.message.reply_text(
            "🔑 <b>Ключ моста</b> (показывается один раз):\n\n"
            f"<code>{token}</code>\n\n"
            "Вставьте его в форму, которую покажет Джарвис в чате Claude. "
            "Никому другому не пересылайте. После вставки удалите это "
            "сообщение. Прежний ключ, если был, больше не работает.\n\n"
            "Закрыть мост: /bridge выкл", parse_mode="HTML")
        return
    st = bridge.stats()
    if bridge.enabled():
        last = "ещё не было"
        if st.get("last"):
            last = (datetime.fromtimestamp(st["last"], BISHKEK)
                    .strftime("%d.%m.%Y %H:%M") + f" ({st.get('last_kind', '')})")
        text = (f"🟢 Мост открыт.\nОбращений всего: {int(st.get('n', 0))}\n"
                f"Последнее: {last}\n\n"
                "Через мост Джарвис читает базу и предлагает сообщения — "
                "без вашей кнопки ничего не выполняется.\n"
                "Новый ключ: /bridge ключ · закрыть: /bridge выкл")
    else:
        text = ("🔒 Мост закрыт (ключ не выдан).\n"
                "Открыть: /bridge ключ")
    await update.message.reply_text(text)


# Заявки, закрытые нажатием кнопки в этом запуске бота: токен -> время.
# Быстрое двойное касание (29.12.2026, Данияр, приход №2150 → дубль №2151):
# Telegram присылает второе нажатие со СНИМКОМ сообщения на момент касания —
# кнопки на нём ещё есть, и проверка «кнопок уже нет» ниже не срабатывала:
# «✅ Оплата проведена» затиралась на «устарела… отправьте заново».
_DONE_TOKENS: dict = {}
_DONE_TOKENS_MAX = 500


def _token_done(token: str) -> None:
    _DONE_TOKENS[token] = time.monotonic()
    while len(_DONE_TOKENS) > _DONE_TOKENS_MAX:
        _DONE_TOKENS.pop(next(iter(_DONE_TOKENS)))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обёртка: запоминает заявку, которую закрыло это нажатие."""
    try:
        token = update.callback_query.data.split(":")[1]
    except (AttributeError, IndexError):
        token = None
    had = bool(token) and get_pending(token) is not None
    try:
        await _on_callback(update, context)
    finally:
        if had and token not in PENDING:
            _token_done(token)


async def _on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    actor = db.get_user(q.from_user.id)
    if actor is None or not actor["active"]:
        await q.answer("⛔ Нет доступа", show_alert=True)
        return
    try:
        parts = q.data.split(":")
        kind, token = parts[0], parts[1]
    except (AttributeError, IndexError):
        await q.answer()
        return

    p = get_pending(token)
    if p is None:
        # Двойное касание «Провести» (10.09.2026, приход за Беку): первое
        # нажатие провело операцию и заменило карточку на «✅ проведено»,
        # второе перезаписывало результат на «устарела» — владелец решил бы,
        # что операция не прошла, и повторил бы её. Если кнопок у сообщения
        # уже нет — результат на месте, только всплывашка без правки текста.
        if kind == "bg" and token in _bridge_done():
            # Предложение моста уже принято (двойное касание или второй
            # экземпляр бота при перекрытии деплоев, 21.11.2026) — текст
            # «Принято от Джарвиса» не затираем на «устарела».
            await q.answer("Уже принято — бот обрабатывает.", show_alert=True)
            return
        if token in _DONE_TOKENS:
            await q.answer("Уже обработано — смотрите текст выше.", show_alert=True)
            return
        msg = q.message
        markup = getattr(msg, "reply_markup", None) if msg is not None else None
        if msg is not None and (not markup or token not in str(markup)):
            # Кнопок нет — результат на месте; кнопки есть, но уже другой
            # заявки (карточка стала вопросом о партии/единицах) — тоже не
            # трогаем (аудит 14.09.2026: второе касание стирало вопрос).
            await q.answer("Уже обработано — смотрите текст выше.", show_alert=True)
            return
        await q.answer("Заявка устарела")
        try:
            await q.edit_message_text("⌛ Заявка устарела или уже обработана. Отправьте сообщение заново.")
        except Exception:
            pass
        return
    if p.get("approver_id"):
        # Заявка на перемещение: решает только назначенный подтверждающий.
        if q.from_user.id != p["approver_id"]:
            await q.answer("Эту заявку подтверждает только админ", show_alert=True)
            return
    elif q.from_user.id != p["user_id"] and not is_admin(actor):
        await q.answer("Это не ваша операция", show_alert=True)
        return

    if kind == "bg":  # мост: админ разрешил обработать предложенные сообщения
        if p.get("kind") != "bridge" or q.from_user.id != ADMIN_ID:
            await q.answer()
            return
        PENDING.pop(token, None)
        _bridge_mark_done(token)
        await q.answer()
        msgs = [m for m in (p.get("messages") or []) if isinstance(m, str)]
        try:
            await q.edit_message_text(
                "🤖 Принято от Джарвиса — обрабатываю:\n\n"
                + "\n\n".join(f"<code>{esc(m)}</code>" for m in msgs)[:3900],
                parse_mode="HTML")
        except Exception:
            pass
        mid = getattr(q.message, "message_id", 0)
        for m in msgs:
            await context.application.update_queue.put(
                _bridge_update(context.bot, mid, m))
        return

    if kind == "no":
        PENDING.pop(token, None)
        # Снимаем ожидания срока годности, относящиеся К ЭТОЙ заявке (их
        # может быть два: админ + сотрудник-заявитель); чужие вопросы
        # «Отмена» на другой карточке не глушит (ревизия 01.08.2026).
        for k in [k for k, v in AWAIT_EXPIRY.items() if v == token]:
            AWAIT_EXPIRY.pop(k, None)
        for k in [k for k, v in AWAIT_SPLIT.items() if v == token]:
            AWAIT_SPLIT.pop(k, None)
        await q.answer()
        # Отменённое восстановление базы: подчистить временный файл
        if p.get("kind") in ("restore_db", "restore_db2") and p.get("path"):
            try:
                os.remove(p["path"])
            except OSError:
                pass
        if p.get("approver_id"):
            await q.edit_message_text("❌ Заявка отклонена.")
            if p["kind"] == "invoice":
                if p.get("client_id") is None and p.get("parsed_debt"):
                    what = (f"накладную новому клиенту «{esc(p.get('client_name') or '')}» "
                            f"со стартовым долгом")
                else:
                    what = f"накладную клиенту «{esc(p.get('client_name') or '')}»"
            elif p["kind"] == "inventory":
                what = f"инвентаризацию склада «{esc(p['wh_name'])}»"
            elif p["kind"] == "writeoff":
                what = f"списание со склада «{esc(p['wh_name'])}»"
            elif p["kind"] == "return":
                what = f"возврат от «{esc(p.get('client_name') or '')}»"
            elif p["kind"] == "handover":
                what = f"сдачу выручки {money(p['amount'])}"
            else:
                what = (f"перемещение «{esc(p.get('from_wh_name') or '')}» → "
                        f"«{esc(p['wh_name'])}»")
            try:
                await context.bot.send_message(
                    p["chat_id"], f"❌ Админ отклонил {what}.", parse_mode="HTML")
            except Exception:
                log.warning("Не удалось уведомить заявителя об отклонении")
        else:
            await q.edit_message_text("❌ Отменено. Ничего не изменено.")
        return

    if kind == "pw":  # выбран склад для операции, где склад не был указан
        if p.get("kind") != "pick_wh":
            await q.answer()
            return
        PENDING.pop(token, None)
        await q.answer()
        try:
            wh = db.warehouse_by_id(int(parts[2]))
        except (ValueError, IndexError):
            wh = None
        owner_row = db.get_user(p["user_id"])
        if wh is None or owner_row is None or \
                not db.can_use_warehouse(owner_row, wh["id"]):
            await q.edit_message_text("Склад не найден или нет доступа.")
            return
        data = p["action_data"]
        data["warehouse"] = wh["name"]
        try:
            await q.edit_message_text(f"📦 Склад: «{esc(wh['name'])}»",
                                      parse_mode="HTML")
        except Exception:
            pass
        # Продолжаем операцию от имени сотрудника, отправившего сообщение;
        # шим вместо Update — у callback нет своего update.message.
        shim = SimpleNamespace(message=q.message,
                               effective_chat=q.message.chat,
                               effective_user=q.from_user)
        await dispatch_data(shim, context, owner_row, data,
                            draft=p.get("draft", False))
        return

    if kind == "pu":  # «коробок или штук?» — ответ по позиции (11.09.2026)
        if p.get("kind") != "pick_unit":
            await q.answer()
            return
        choice = parts[2] if len(parts) > 2 else ""
        qs, pos = p["qs"], int(p.get("pos", 0))
        try:
            asked = int(parts[3]) if len(parts) > 3 else pos
        except ValueError:
            asked = pos
        if asked != pos:
            await q.answer("Уже отвечено — смотрите следующий вопрос.")
            return
        data = p["action_data"]
        items = data.get("items") or []
        try:
            if choice in ("B", "P"):
                for qi in qs[pos:]:
                    _apply_unit_choice(items, qi, choice.lower())
                pos = len(qs)
            elif choice in ("b", "k", "p") and pos < len(qs):
                _apply_unit_choice(items, qs[pos], choice)
                pos += 1
            else:
                await q.answer()
                return
        except (IndexError, KeyError, TypeError):
            PENDING.pop(token, None)
            await q.answer()
            await q.edit_message_text("⚠️ Заявка повреждена — отправьте сообщение заново.")
            return
        p["pos"] = pos
        if pos < len(qs):
            p["_token"] = token
            _persist_pending(token)
            await q.answer()
            text, kb = _unit_question(p)
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
            return
        PENDING.pop(token, None)
        await q.answer()
        data["_units_ok"] = True
        lines = []
        for qi in qs:
            product = prices.match_product(qi["name"], qi["volume"])
            title = (f"{prices._base_name(product['name']).upper()} {product['volume']}"
                     if product else f"{qi['name']} {qi['volume']}")
            if qi.get("as_box"):
                lines.append(f"📦 {esc(title)}: {qi['n']} кор = {qi['n'] * qi['box']} шт")
            elif qi.get("unit") == "k":
                lines.append(f"📦 {esc(title)}: {qi['n']} пач = "
                             f"{qi['n'] * qi['pack']} шт")
            else:
                lines.append(f"🔢 {esc(title)}: {qi['n']} шт")
        try:
            await q.edit_message_text("✅ Количество уточнено:\n" + "\n".join(lines),
                                      parse_mode="HTML")
        except Exception:
            pass
        owner_row = db.get_user(p["user_id"])
        if owner_row is None or not owner_row["active"]:
            return
        shim = SimpleNamespace(message=q.message,
                               effective_chat=q.message.chat,
                               effective_user=q.from_user)
        await dispatch_data(shim, context, owner_row, data,
                            draft=p.get("draft", False))
        return

    if kind == "ps":  # выбран склад для отчёта об остатках
        if p.get("kind") != "pick_stock":
            await q.answer()
            return
        PENDING.pop(token, None)
        await q.answer()
        owner_row = db.get_user(p["user_id"])
        if owner_row is None:
            return
        if len(parts) > 2 and parts[2] == "all":
            whs = db.visible_warehouses(owner_row)
            label = "все склады"
        else:
            try:
                wh = db.warehouse_by_id(int(parts[2]))
            except (ValueError, IndexError):
                wh = None
            if wh is None or not db.can_view_warehouse(owner_row, wh["id"]):
                await q.edit_message_text("Склад не найден или нет доступа.")
                return
            whs = [wh]
            label = f"«{wh['name']}»"
        try:
            await q.edit_message_text(f"📦 Остатки: {esc(label)}", parse_mode="HTML")
        except Exception:
            pass
        shim = SimpleNamespace(message=q.message,
                               effective_chat=q.message.chat,
                               effective_user=q.from_user)
        await _stock_report(shim, context, owner_row, whs,
                            p.get("with_prices", False))
        return

    if kind == "pexp":  # выбран склад для отчёта о сроках годности
        if p.get("kind") != "pick_expiry":
            await q.answer()
            return
        PENDING.pop(token, None)
        await q.answer()
        owner_row = db.get_user(p["user_id"])
        if owner_row is None:
            return
        if len(parts) > 2 and parts[2] == "all":
            whs = db.visible_warehouses(owner_row)
            label = "все склады"
        else:
            try:
                wh = db.warehouse_by_id(int(parts[2]))
            except (ValueError, IndexError):
                wh = None
            if wh is None or not db.can_view_warehouse(owner_row, wh["id"]):
                await q.edit_message_text("Склад не найден или нет доступа.")
                return
            whs = [wh]
            label = f"«{wh['name']}»"
        try:
            await q.edit_message_text(f"📅 Сроки годности: {esc(label)}",
                                      parse_mode="HTML")
        except Exception:
            pass
        shim = SimpleNamespace(message=q.message,
                               effective_chat=q.message.chat,
                               effective_user=q.from_user)
        await _expiry_report(shim, whs, by_price=bool(p.get("by_price")))
        return

    if kind == "prp":  # универсальная панель выбора склада для отчётов
        if p.get("kind") != "pick_report" or p.get("report") not in REPORT_PICKS:
            await q.answer()
            return
        PENDING.pop(token, None)
        await q.answer()
        owner_row = db.get_user(p["user_id"])
        if owner_row is None:
            return
        spec = REPORT_PICKS[p["report"]]
        if spec.get("admin_only") and not is_admin(owner_row):
            await q.edit_message_text("⛔ Этот отчёт доступен только админу.")
            return
        allowed = spec["whs"](owner_row)   # права перепроверяются на кнопке
        if len(parts) > 2 and parts[2] == "all":
            whs, label = allowed, "все склады"
        else:
            try:
                wid = int(parts[2])
            except (ValueError, IndexError):
                return
            whs = [w for w in allowed if w["id"] == wid]
            if not whs:
                await q.edit_message_text("Склад не найден или нет доступа.")
                return
            label = f"«{whs[0]['name']}»"
        if not whs:
            await q.edit_message_text("Нет доступных складов.")
            return
        try:
            await q.edit_message_text(f"{spec['emoji']} {esc(label)}",
                                      parse_mode="HTML")
        except Exception:
            pass
        shim = SimpleNamespace(message=q.message,
                               effective_chat=q.message.chat,
                               effective_user=q.from_user)
        await spec["render"](shim, whs, owner_row, p.get("params") or {})
        return

    if kind == "pfc":  # выбран склад для прогноза «скоро закончится»
        if p.get("kind") != "pick_forecast":
            await q.answer()
            return
        PENDING.pop(token, None)
        await q.answer()
        owner_row = db.get_user(p["user_id"])
        if owner_row is None:
            return
        if len(parts) > 2 and parts[2] == "all":
            whs = db.visible_warehouses(owner_row)
            label = "все склады"
        else:
            try:
                wh = db.warehouse_by_id(int(parts[2]))
            except (ValueError, IndexError):
                wh = None
            if wh is None or not db.can_view_warehouse(owner_row, wh["id"]):
                await q.edit_message_text("Склад не найден или нет доступа.")
                return
            whs = [wh]
            label = f"«{wh['name']}»"
        try:
            await q.edit_message_text(f"⏳ Прогноз: {esc(label)}",
                                      parse_mode="HTML")
        except Exception:
            pass
        shim = SimpleNamespace(message=q.message,
                               effective_chat=q.message.chat,
                               effective_user=q.from_user)
        await _forecast_report(shim, whs, p.get("horizon"), owner_row)
        return

    if kind == "pdbt":  # выбран склад для отчёта о долгах
        if p.get("kind") != "pick_debts":
            await q.answer()
            return
        PENDING.pop(token, None)
        await q.answer()
        owner_row = db.get_user(p["user_id"])
        if owner_row is None:
            return
        if len(parts) > 2 and parts[2] == "all":
            whs = debt_report_whs(owner_row, db.visible_warehouses(owner_row))
            label = "все склады"
        else:
            try:
                wh = db.warehouse_by_id(int(parts[2]))
            except (ValueError, IndexError):
                wh = None
            if wh is None or not db.can_view_warehouse(owner_row, wh["id"]):
                await q.edit_message_text("Склад не найден или нет доступа.")
                return
            if not debt_report_whs(owner_row, [wh]):
                await q.edit_message_text(HIDDEN_DEBT_MSG)
                return
            whs = [wh]
            label = f"«{wh['name']}»"
        try:
            await q.edit_message_text(f"💰 Долги: {esc(label)}", parse_mode="HTML")
        except Exception:
            pass
        shim = SimpleNamespace(message=q.message,
                               effective_chat=q.message.chat,
                               effective_user=q.from_user)
        await _debts_report(shim, whs, owner_row)
        return

    if kind == "pc":  # выбор кассы: сотрудник или все сразу (ответ — PDF)
        # Кассы всех сотрудников — только админ и только по «своей» заявке
        # выбора кассы: без сверки kind поддельный callback на любой живой
        # токен выдал бы PDF касс кому угодно (ревизия 14.08.2026).
        if p.get("kind") != "pick_cash" or not is_admin(actor):
            await q.answer()
            return
        PENDING.pop(token, None)
        await q.answer()
        target = None
        if not (len(parts) > 2 and parts[2] == "all"):
            try:
                target = db.get_user(int(parts[2]))
            except (ValueError, IndexError):
                target = None
            if target is None:
                await q.edit_message_text("Сотрудник не найден.")
                return
        label = (f"💰 Касса — {esc(target['name'])}" if target
                 else "💰 Кассы всех сотрудников")
        try:
            await q.edit_message_text(label, parse_mode="HTML")
        except Exception:
            pass
        await _send_cash_pdf(q.message, target)
        return

    if kind == "pk":  # выбран существующий клиент
        # Данным кнопки не доверяем (ревизия 14.08.2026): клиент обязан
        # существовать и принадлежать складу заявки — поддельный callback
        # с чужим client_id иначе показал бы долг клиента другого склада
        # (обход /hidedebts) и позволил бы провести оплату мимо своего склада.
        if p.get("kind") not in ("invoice", "payment", "return",
                                 "set_phone", "set_price"):
            await q.answer()
            return
        try:
            chosen = db.client_get(int(parts[2]))
        except (ValueError, IndexError):
            chosen = None
        if chosen is not None and chosen["warehouse_id"] != p.get("wh_id") \
                and p.get("kind") == "payment" \
                and chosen["warehouse_id"] in (p.get("alt_whs") or []):
            # Похожий клиент с ДРУГОГО склада (start_payment, 18.09.2026):
            # заявка переезжает на его склад; список alt_whs собран из
            # операбельных складов заявителя при создании карточки.
            w2 = db.warehouse_by_id(chosen["warehouse_id"])
            if w2 is None:
                await q.answer("Клиент не найден", show_alert=True)
                return
            p["wh_id"], p["wh_name"] = w2["id"], w2["name"]
        if chosen is None or chosen["warehouse_id"] != p.get("wh_id"):
            await q.answer("Клиент не найден", show_alert=True)
            return
        p.pop("alt_whs", None)
        p["client_id"] = chosen["id"]
        # Снимок в базу СРАЗУ: заявка живёт сутки, и после деплоя между
        # кнопками выбранный клиент иначе терялся — «Провести» создавало
        # клиента-двойника с долгом (ревизия 16.08.2026).
        _persist_pending(token)
        await q.answer()
        if p["kind"] == "set_phone":
            PENDING.pop(token, None)
            c = db.client_get(p["client_id"])
            db.client_set_phone(c["id"], p["phone"])
            await q.edit_message_text(
                f"✅ Телефон клиента «{esc(c['name'])}»: {esc(p['phone'])}", parse_mode="HTML")
            return
        if p["kind"] == "return":
            apply_return_prices(p)
            requester = db.get_user(p["user_id"])
            refusal, pw = _return_purchase_check(
                requester, p, in_group=(p.get("chat_id") or 0) < 0)
            if refusal:
                PENDING.pop(token, None)
                await q.edit_message_text(refusal)
                return
            p["warnings"] = list(p.get("warnings") or []) + pw
            _persist_pending(token)
            if requester["role"] != "admin":
                p["approver_id"] = ADMIN_ID
                p["requester_name"] = requester["name"]
                p["ttl"] = APPROVAL_TTL
                _persist_pending(token)   # заявка ждёт админа до суток
                try:
                    await context.bot.send_message(
                        ADMIN_ID, return_summary(p), parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup([[
                            InlineKeyboardButton("✅ Провести", callback_data=f"ok:{token}"),
                            InlineKeyboardButton("❌ Отклонить", callback_data=f"no:{token}"),
                        ]]))
                    await q.edit_message_text(
                        "📨 Возврат отправлен админу на подтверждение. Я сообщу результат.")
                except Exception:
                    log.exception("Не удалось отправить возврат админу")
                    await q.edit_message_text("⚠️ Не удалось отправить админу. Попробуйте позже.")
                    PENDING.pop(token, None)
            else:
                await q.edit_message_text(return_summary(p), parse_mode="HTML",
                                          reply_markup=confirm_kb(token))
            return
        if p["kind"] == "invoice":
            apply_client_prices(p)
            requester = db.get_user(p["user_id"])
            if (p["client_id"] in admin_only_client_ids()
                    and not is_admin(requester)):
                await q.edit_message_text(ADMIN_CLIENT_MSG)
                return
            if _admin_invoice_required(requester, p["wh_id"]):
                await _route_invoice_admin(q.message, context, p, requester,
                                           token=token,
                                           editor=q.edit_message_text)
                return
            summary = invoice_summary(p)
        elif p["kind"] == "set_price":
            summary = set_price_summary(p)
        else:
            amounts = _payment_amounts(p)
            if len(amounts) > 1:
                # Несколько сумм одного клиента: карточка на каждую (как в
                # start_payment при точном совпадении имени).
                p.pop("amounts", None)
                p["amount"] = amounts[0]
                p["debt_offset"] = 0.0
                p["part_i"], p["part_n"] = 1, len(amounts)
                _persist_pending(token)
                await q.edit_message_text(payment_summary(p), parse_mode="HTML",
                                          reply_markup=confirm_kb(token))
                offset = amounts[0]
                for i, amt in enumerate(amounts[1:], 2):
                    pay = {k: v for k, v in p.items() if k not in ("created", "ttl")}
                    pay["amount"] = amt
                    pay["debt_offset"] = offset
                    pay["part_i"], pay["part_n"] = i, len(amounts)
                    tok2 = new_pending(pay)
                    await q.message.reply_text(payment_summary(pay), parse_mode="HTML",
                                               reply_markup=confirm_kb(tok2))
                    offset += amt
                return
            summary = payment_summary(p)
        await q.edit_message_text(summary, parse_mode="HTML", reply_markup=confirm_kb(token))
        return

    if kind == "nw":  # создаём нового клиента (только накладная)
        if p.get("kind") != "invoice":   # сверка kind, как у соседних кнопок
            await q.answer()
            return
        p["client_id"] = None
        _persist_pending(token)
        await q.answer()
        requester = db.get_user(p["user_id"])
        if p.get("parsed_debt") and requester["role"] != "admin":
            # Новый клиент со стартовым долгом — только с подтверждения админа
            # (иначе сотрудник мог бы «нарисовать» долг с нуля).
            p["approver_id"] = ADMIN_ID
            p["requester_name"] = requester["name"]
            p["ttl"] = APPROVAL_TTL
            # Снимок ПОСЛЕ approver_id: иначе после перезапуска бота заявка
            # поднималась без подтверждающего и «Провести» принимала от
            # самого сотрудника (проверка 25.12.2026).
            _persist_pending(token)
            try:
                await context.bot.send_message(
                    ADMIN_ID,
                    f"⚠️ <b>{esc(requester['name'])}</b> выписывает накладную НОВОМУ "
                    f"клиенту со стартовым долгом {money(p['parsed_debt'])} — нужно "
                    f"ваше подтверждение.\n\n" + invoice_summary(p),
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("✅ Провести", callback_data=f"ok:{token}"),
                        InlineKeyboardButton("❌ Отклонить", callback_data=f"no:{token}"),
                    ]]))
                await q.edit_message_text(
                    "📨 Новый клиент со стартовым долгом — заявка ушла админу "
                    "на подтверждение. Я сообщу результат.")
            except Exception:
                log.exception("Не удалось отправить заявку о новом клиенте админу")
                await q.edit_message_text("⚠️ Не удалось отправить админу. Попробуйте позже.")
                PENDING.pop(token, None)
            return
        if _admin_invoice_required(requester, p["wh_id"]):
            # Склад «/invadmin»: и накладная новому клиенту без долга — тоже
            # только через подтверждение админа.
            await _route_invoice_admin(q.message, context, p, requester,
                                       token=token, editor=q.edit_message_text)
            return
        await q.edit_message_text(invoice_summary(p), parse_mode="HTML", reply_markup=confirm_kb(token))
        return

    if kind == "pbs":  # «Разделить по партиям» — количество по партиям текстом
        if p.get("kind") not in ("invoice", "amend_invoice", "transfer",
                                 "writeoff"):
            await q.answer()
            return
        key0 = (q.message.chat.id, q.from_user.id)
        for store, what in ((AWAIT_EXPIRY, "сроке годности"),
                            (AWAIT_SPLIT, "разделении по партиям")):
            old = store.get(key0)
            if old and old != token and get_pending(old) is not None:
                # Один текстовый вопрос за раз (ревизия 06.09.2026): иначе
                # ответ о сроке съедался бы ожиданием разделения.
                await q.answer(f"Сначала ответьте на вопрос о {what} выше "
                               f"(или нажмите там «Отмена»).", show_alert=True)
                return
        PENDING.pop(token, None)
        await q.answer()
        try:
            idx = parts[2]
            item = p["items"][int(idx)]
        except (ValueError, IndexError):
            await q.edit_message_text("⌛ Заявка устарела — отправьте операцию заново.")
            return
        batches = db.product_batches_of(_batch_src_wh(p), item.get("product_id") or 0)
        p["awaiting_split"] = idx
        token2 = new_pending(p, ttl=p.get("ttl", PENDING_TTL))
        AWAIT_SPLIT[(q.message.chat.id, q.from_user.id)] = token2
        listed = "\n".join(
            f"• {('до ' + b['expiry']) if b['expiry'] else 'без срока'} — {b['qty']} шт"
            for b in batches)
        example = ", ".join(
            f"{n} {('до ' + b['expiry']) if b['expiry'] else 'без срока'}"
            for n, b in zip((item["qty"] - item["qty"] // 2, item["qty"] // 2),
                            batches[:2]))
        try:
            await q.edit_message_text(
                f"✏️ <b>{esc(item['name'])} {esc(item['volume'])} — {item['qty']} шт</b>\n"
                f"Партии на складе:\n{listed}\n\n"
                f"Напишите ответным сообщением, сколько штук из какой партии — "
                f"например:\n<b>{esc(example)}</b>\n"
                f"Сумма должна быть ровно {item['qty']} шт.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token2}")]]))
        except Exception:
            log.exception("Не удалось показать вопрос о разделении партий")
            AWAIT_SPLIT.pop((q.message.chat.id, q.from_user.id), None)
            PENDING.pop(token2, None)
        return

    if kind == "pbat":  # выбор партии (срока годности) для позиции накладной
        if p.get("kind") not in ("invoice", "amend_invoice", "transfer",
                                 "writeoff", "return"):
            await q.answer()
            return
        PENDING.pop(token, None)
        # Ответ на callback — ОДИН: либо всплывашка (нехватка/раскладка по
        # партиям), либо пустой; второй q.answer Telegram отвергает.
        try:
            idx = parts[2]
            item = p["items"][int(idx)]
        except (ValueError, IndexError):
            await q.answer()
            await q.edit_message_text("⌛ Заявка устарела — отправьте накладную заново.")
            return
        choices = p.setdefault("batch_choices", {})
        choice = parts[3] if len(parts) > 3 else "fefo"
        if choice == "fefo":
            await q.answer()
            choices[idx] = ""   # пусто = «сначала старые» (FEFO)
        else:
            # В кнопке закодирован сам срок («~» = партия без срока);
            # сверяем с текущими партиями — устаревший выбор уходит в FEFO.
            exp = "" if choice == BATCH_NO_EXPIRY else choice
            pid_ = item.get("product_id") or 0
            picked, note, short = _batch_pick_rows(p, int(idx), item, exp)
            if picked is None:
                # Товара не хватает даже по всем партиям — в минус не уводим
                # (решение владельца 29.10.2026), операцию не проводим.
                await q.answer(
                    f"На складе только {short} шт из {item['qty']} по всем "
                    f"партиям — столько продать нельзя. Уменьшите количество "
                    f"и отправьте операцию заново.", show_alert=True)
                try:
                    opts = _batch_options(
                        p, pid_, item["qty"],
                        _reserved_batches(p, int(idx)).get(pid_))
                    if not opts:
                        opts = db.product_batches_of(_batch_src_wh(p), pid_)
                    await _ask_batch(q, p, (int(idx), item, opts))
                except Exception:
                    log.exception("Не удалось повторить вопрос о партии")
                return
            try:
                await q.answer(note or None, show_alert=bool(note))
            except Exception:
                log.exception("Не удалось ответить на кнопку партии")
            choices[idx] = picked
            if note:
                # Раскладку по партиям дублируем сообщением — всплывашку
                # легко закрыть не читая, а в карточке её не будет.
                try:
                    await context.bot.send_message(
                        q.message.chat.id,
                        f"📅 {esc(item['name'])} {esc(item['volume'])}: {esc(note)}",
                        parse_mode="HTML")
                except Exception:
                    log.exception("Не удалось отправить раскладку по партиям")
        try:
            await _continue_op(q, context, actor, p,
                               q.message.chat.id, q.from_user.id)
        except Exception as e:
            log.exception("Ошибка проведения после выбора партии")
            await q.edit_message_text(f"⚠️ Операция НЕ проведена: {e}")
            # Заявитель (если это была заявка админу) должен узнать об ошибке
            if p.get("chat_id") and p["chat_id"] != q.message.chat.id:
                try:
                    await context.bot.send_message(
                        p["chat_id"],
                        f"⚠️ Ваша заявка не проведена: {e}. Отправьте заново.")
                except Exception:
                    log.warning("Не удалось уведомить заявителя об ошибке")
        return

    if kind == "ok":
        PENDING.pop(token, None)  # сразу, чтобы не провести дважды
        await q.answer()
        try:
            if p["kind"] == "invoice":
                lack = insufficient_stock(p["wh_id"], p["items"])
                if lack:
                    await q.edit_message_text(lack_message(lack), parse_mode="HTML")
                    return
                # У товара несколько партий с разными сроками — спрашиваем,
                # какую продать (просьба владельца 25.07.2026: сотрудник мог
                # физически взять новую партию, FEFO молча списал бы старую).
                await _continue_op(q, context, actor, p,
                                   q.message.chat.id, q.from_user.id)
            elif p["kind"] == "payment":
                op_id, client_label, old_debt, summary = commit_payment(p)
                # Оплата УЖЕ в базе — сбой Telegram дальше не должен
                # выглядеть как «не проведено», иначе повтор задвоит её
                # (ревизия 14.08.2026, как в _finish_invoice).
                try:
                    await q.edit_message_text(
                        f"✅ Оплата проведена (операция №{op_id}).\n\n"
                        + payment_receipt(client_label, old_debt, p["amount"]),
                        parse_mode="HTML")
                    await notify_admin(context, actor, summary)
                    if not _feed_muted(p["user_id"], p["wh_id"]):
                        # В ленту — полная квитанция, как при оплате прямо
                        # в чате склада (просьба владельца 10.09.2026:
                        # «хочу приход, как у Виктории»), а не одна строка.
                        who = db.get_user(p["user_id"])["name"]
                        await post_feed(
                            context, [p["wh_id"]],
                            f"💵 <b>{esc(who)}</b> — оплата проведена "
                            f"(операция №{op_id}).\n\n"
                            + payment_receipt(client_label, old_debt, p["amount"]),
                            exclude_chat_id=p["chat_id"])
                except Exception:
                    log.exception("Оплата №%s проведена, уведомления не дошли", op_id)
                    try:
                        await q.edit_message_text(
                            f"✅ Оплата ПРОВЕДЕНА (операция №{op_id}), повторно "
                            f"проводить НЕ нужно. Детали: /op {op_id}")
                    except Exception:
                        pass
            elif p["kind"] in ("transfer", "writeoff"):
                # Перемещение и списание: спрашиваем, какую партию забираем
                # (выбранный срок переезжает на склад-получатель), а если
                # срок у товара вообще не записан — просим написать его
                # текстом и без него операцию не проводим.
                await _continue_op(q, context, actor, p,
                                   q.message.chat.id, q.from_user.id)
            elif p["kind"] == "handover":
                op_id, summary = commit_handover(p)
                # Сдача УЖЕ в базе — сбой Telegram не должен провоцировать
                # повтор и задвоение инкассации (ревизия 14.08.2026).
                try:
                    remaining = db.cash_on_hand(p["user_id"])
                    actor_name = db.get_user(p["user_id"])["name"]
                    await q.edit_message_text(
                        f"✅ {esc(summary)} — принято (операция №{op_id}).\n"
                        f"{handover_left_line(actor_name, remaining, group=True)}",
                        parse_mode="HTML")
                    if p.get("approver_id"):
                        try:
                            # В групповом чате «в вашей кассе» непонятно, чья
                            # касса (замечание владельца 04.10.2026) — там
                            # пишем по имени, в личке сотруднику — «в вашей».
                            in_group = p["chat_id"] < 0
                            await context.bot.send_message(
                                p["chat_id"],
                                f"✅ Админ принял выручку {money(p['amount'])}"
                                f"{' от ' + esc(actor_name) if in_group else ''}"
                                f" (операция №{op_id}).\n"
                                f"{handover_left_line(actor_name, remaining, group=in_group)}",
                                parse_mode="HTML")
                        except Exception:
                            log.warning("Не удалось уведомить заявителя")
                    await feed_operation(context, op_id, actor_name, "💰",
                                         exclude_chat_id=p["chat_id"])
                except Exception:
                    log.exception("Инкассация №%s проведена, уведомления не дошли", op_id)
                    try:
                        await q.edit_message_text(
                            f"✅ Сдача выручки ПРОВЕДЕНА (операция №{op_id}), "
                            f"повторно проводить НЕ нужно. Детали: /op {op_id}")
                    except Exception:
                        pass
            elif p["kind"] == "return":
                # Срок годности возврата обязателен (решение владельца
                # 03.08.2026): позиции без срока — вопрос текстом, потом
                # проведение (_finish_return).
                await _continue_op(q, context, actor, p,
                                   q.message.chat.id, q.from_user.id)
            elif p["kind"] == "inventory":
                op_id, summary = commit_inventory(p)
                # Корректировка УЖЕ в базе — сбой Telegram не должен
                # выглядеть как «не проведено» (ревизия 14.08.2026).
                try:
                    if op_id is None:
                        await q.edit_message_text("✅ Расхождений уже нет — корректировка не нужна.")
                    else:
                        await q.edit_message_text(
                            f"✅ {esc(summary)} — проведено (операция №{op_id}).", parse_mode="HTML")
                        if p.get("approver_id"):
                            try:
                                await context.bot.send_message(
                                    p["chat_id"],
                                    f"✅ Админ подтвердил вашу инвентаризацию "
                                    f"(операция №{op_id}). Остатки скорректированы.",
                                    parse_mode="HTML")
                            except Exception:
                                log.warning("Не удалось уведомить заявителя")
                        else:
                            await notify_admin(context, actor, summary)
                        actor_name = db.get_user(p["user_id"])["name"]
                        note = "Подтвердил админ" if p.get("approver_id") else ""
                        await feed_operation(context, op_id, actor_name, "📋", note,
                                             exclude_chat_id=p["chat_id"])
                except Exception:
                    log.exception("Инвентаризация №%s проведена, уведомления не дошли", op_id)
                    try:
                        await q.edit_message_text(
                            f"✅ Инвентаризация ПРОВЕДЕНА (операция №{op_id}), "
                            f"повторно проводить НЕ нужно. Детали: /op {op_id}")
                    except Exception:
                        pass
            elif p["kind"] == "set_price":
                c = db.client_get(p["client_id"])
                for it in p["items"]:
                    db.set_client_price(p["client_id"], it["product_id"], it["price"])
                await q.edit_message_text(
                    f"✅ Спеццены клиента «{esc(c['name'])}» сохранены ({len(p['items'])} поз.). "
                    f"Посмотреть: /client {esc(c['name'])}", parse_mode="HTML")
                await notify_admin(context, actor,
                                   f"спеццены для {c['name']}: {len(p['items'])} поз.")
            elif p["kind"] == "set_buy":
                saved, failed = 0, []
                for it in p["items"]:
                    try:
                        db.product_set_buy(it["product_id"],
                                           usd=it.get("usd"),
                                           som=it.get("som"))
                        saved += 1
                    except ValueError:
                        # товар исчез, пока карточка ждала — не бросаем
                        # середину списка, честно перечисляем несохранённое
                        failed.append(f"{it['name']} {it['volume']}")
                msg = (f"✅ Закупочные цены сохранены ({saved} поз.). "
                       f"Отчёты: /margin, /stockcost, настройки: /rate")
                if failed:
                    msg += "\n⚠️ Не найдены: " + ", ".join(failed)
                await q.edit_message_text(msg)
            elif p["kind"] == "set_min":
                for it in p["items"]:
                    db.set_min_stock(p["wh_id"], it["product_id"], it["qty"])
                await q.edit_message_text(
                    f"✅ Минимальные остатки для склада «{esc(p['wh_name'])}» сохранены "
                    f"({len(p['items'])} поз.). Посмотреть: /minstock", parse_mode="HTML")
            elif p["kind"] == "amend_invoice":
                # Часовое окно сотрудника перепроверяется на кнопке: карточка
                # живёт 15 минут, и нажатие на исходе TTL растягивало окно
                # (аудит 02.08.2026). Админа проверка пропускает.
                old_op = db.get_operation(p["old_op_id"])
                err = (_replace_rights_error(actor, old_op)
                       if old_op else "накладная не найдена")
                if err:
                    await q.edit_message_text(f"⌛ Заявка устарела: {err}")
                    return
                # Запас, который вернёт сторно старой накладной: при полной
                # замене он посчитан заранее (returned_qty), при дополнении —
                # это старые строки (первые old_count позиций).
                # int-ключи: после рестарта заявка приходит из JSON, где ключи
                # словаря стали строками — иначе запас сторно считался нулевым
                # и корректная замена падала в «не хватает товара».
                back = {int(k): v for k, v in (p.get("returned_qty") or {}).items()}
                for it in p["items"][:p["old_count"]]:
                    if it.get("product_id"):
                        back[it["product_id"]] = back.get(it["product_id"], 0) + it["qty"]
                lack = insufficient_stock(p["wh_id"], p["items"], extra_available=back)
                if lack:
                    await q.edit_message_text(lack_message(lack), parse_mode="HTML")
                    return
                # Партии: если у товара несколько сроков, спрашиваем кнопками,
                # из какой партии продано — как у обычной накладной (раньше
                # замена молча списывала FEFO; просьба владельца 03.08.2026).
                await _continue_op(q, context, actor, p,
                                   q.message.chat.id, q.from_user.id)
            elif p["kind"] == "load_wh":
                data, _src = _stock_load_data(p["wh_name"])
                if data is None:
                    await q.edit_message_text("⚠️ Таблица загрузки не найдена.")
                    return
                # Перепроверка на кнопке: остатки должны быть ТЕМИ ЖЕ, что в
                # момент заявки (снимок stock_sig) — иначе прошла другая
                # загрузка/операция, и проведение задвоило бы товар.
                sig_now = sorted([pid, q_] for pid, q_
                                 in db.stock_map(p["wh_id"]).items() if q_)
                if sig_now != [list(x) for x in (p.get("stock_sig") or [])]:
                    await q.edit_message_text(
                        "⚠️ Остатки склада изменились, пока заявка ждала "
                        "кнопки, — загрузка отменена, ничего не изменено. "
                        "Отправьте /loadwh заново.")
                    return
                # Строки одного товара = партии: складываем в общую дельту,
                # а раскладку по срокам передаём планом партий.
                totals, plan = {}, {}
                for pid, qty, exp in data:
                    if qty <= 0:
                        continue
                    totals[pid] = totals.get(pid, 0) + qty
                    plan.setdefault((p["wh_id"], pid), []).append((exp or "", qty))
                deltas = [(p["wh_id"], pid, q) for pid, q in totals.items()]
                total = sum(totals.values())
                op_id, _ = db.commit_operation(
                    p["user_id"], "inventory", p["wh_id"], None,
                    f"Стартовая загрузка остатков склада {p['wh_name']}: "
                    f"{len(deltas)} поз., {total} шт",
                    deltas, [], {"load": p["wh_name"]}, batch_plan=plan)
                # Загрузка УЖЕ в базе — сбой Telegram дальше не должен
                # выглядеть как «не проведено»: повторный /loadwh задвоил бы
                # весь склад (ревизия 14.08.2026).
                try:
                    # Старый справочник «один срок на товар» — ближайший срок.
                    for (wh_, pid), rows_ in plan.items():
                        dated = sorted((e for e, _q in rows_ if e),
                                       key=lambda e: e[3:] + e[:2])
                        if dated:
                            db.set_product_expiry(wh_, pid, dated[0])
                    await q.edit_message_text(
                        f"✅ Остатки склада «{esc(p['wh_name'])}» загружены "
                        f"(операция №{op_id}): {len(deltas)} позиций, {total} шт "
                        f"({sum(len(r) for r in plan.values())} партий).\n"
                        f"Сроки годности — /expiry {esc(p['wh_name'])}.\n"
                        f"Проверьте: /stock {esc(p['wh_name'])}.", parse_mode="HTML")
                except Exception:
                    log.exception("Загрузка №%s проведена, уведомление не дошло", op_id)
                    try:
                        await q.edit_message_text(
                            f"✅ Остатки ЗАГРУЖЕНЫ (операция №{op_id}), повторно "
                            f"/loadwh НЕ нужно. Проверьте: /stock {esc(p['wh_name'])}.",
                            parse_mode="HTML")
                    except Exception:
                        pass
            elif p["kind"] == "reset_wh":
                # Первая кнопка — не стираем, а показываем ВТОРОЕ подтверждение
                # с отдельной кнопкой (защита от «одним нажатием», просьба
                # владельца 22.07.2026).
                token2 = new_pending({**{k: p[k] for k in
                                         ("kind", "user_id", "chat_id",
                                          "wh_id", "wh_name")},
                                      "kind": "reset_wh2"})
                kb2 = InlineKeyboardMarkup([
                    [InlineKeyboardButton("🗑 Да, стереть безвозвратно",
                                          callback_data=f"ok:{token2}")],
                    [InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token2}")],
                ])
                await q.edit_message_text(
                    f"⚠️ <b>Последняя проверка</b>\n\n"
                    f"Склад «{esc(p['wh_name'])}» будет стёрт БЕЗВОЗВРАТНО "
                    "(операции, остатки, клиенты с долгами, сроки).\n"
                    "Перед стиранием пришлю вам свежую копию базы — по ней "
                    "всё можно восстановить.",
                    parse_mode="HTML", reply_markup=kb2)
            elif p["kind"] == "restore_db":
                # Второе подтверждение отдельной кнопкой — как у /resetwh.
                token2 = new_pending({**{k: p[k] for k in
                                         ("kind", "user_id", "chat_id",
                                          "path", "fname")},
                                      "kind": "restore_db2"})
                kb2 = InlineKeyboardMarkup([
                    [InlineKeyboardButton("💾 Да, заменить базу",
                                          callback_data=f"ok:{token2}")],
                    [InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token2}")],
                ])
                await q.edit_message_text(
                    "⚠️ <b>Последняя проверка</b>\n\n"
                    "Рабочая база будет заменена файлом "
                    f"{esc(p['fname'])} безвозвратно. Сначала пришлю копию "
                    "текущей базы, затем заменю и перезапущусь.",
                    parse_mode="HTML", reply_markup=kb2)
            elif p["kind"] == "restore_db2":
                if not os.path.exists(p["path"]):
                    await q.edit_message_text(
                        "⌛ Файл бэкапа уже удалён с сервера (перезапуск?). "
                        "Отправьте файл ещё раз.")
                    return
                try:
                    await send_backup(context.bot)
                except Exception as e:
                    log.exception("Бэкап перед восстановлением не удался")
                    await q.edit_message_text(
                        f"⛔ Восстановление НЕ выполнено: не удалось снять "
                        f"копию текущей базы ({esc(str(e))}). Попробуйте ещё раз.",
                        parse_mode="HTML")
                    return
                db.restore_from(p["path"])
                try:
                    os.remove(p["path"])
                except OSError:
                    pass
                await q.edit_message_text(
                    "✅ База заменена файлом бэкапа.\n"
                    "🔄 Перезапускаюсь, чтобы всё перечиталось начисто — "
                    "буду в строю примерно через полминуты. Потом проверьте: "
                    "/dbinfo и /stock.")
                log.warning("База восстановлена из бэкапа %s — перезапуск", p["fname"])
                asyncio.get_running_loop().call_later(1.5, os._exit, 1)
            elif p["kind"] == "reset_wh2":
                # Автобэкап перед необратимым удалением: если копия не
                # отправилась — сброс не выполняем.
                try:
                    await send_backup(context.bot)
                except Exception as e:
                    log.exception("Бэкап перед сбросом склада не удался")
                    await q.edit_message_text(
                        f"⛔ Сброс НЕ выполнен: не удалось снять резервную "
                        f"копию базы ({esc(str(e))}). Попробуйте ещё раз: "
                        f"/resetwh {esc(p['wh_name'])}", parse_mode="HTML")
                    return
                stats = db.reset_warehouse(p["wh_id"])
                _KNOWN_CLIENTS_CACHE["ts"] = 0.0  # имена стёртых клиентов — вон из подсказок
                await q.edit_message_text(
                    f"🗑 Склад «{esc(p['wh_name'])}» очищен полностью:\n"
                    f"• операций удалено: {stats['ops']}\n"
                    f"• остатков списано: {stats['stock_positions']} поз., "
                    f"{fmt_num(stats['stock_qty'])} шт\n"
                    f"• клиентов удалено: {stats['clients']} "
                    f"(долгов было {money(stats['debt'])})\n\n"
                    "Загрузка заново:\n"
                    "1. Остатки: /loadwh Склад (если есть таблица) или инвентаризацией\n"
                    "2. Клиенты: «добавь клиентов на "
                    f"{esc(p['wh_name'])}: Имя — долг, Имя — долг, ...»",
                    parse_mode="HTML")
            elif p["kind"] == "add_clients":
                added, skipped = db.clients_add_bulk(p["wh_id"], p["entries"])
                total_debt = sum(e[1] for e in p["entries"])
                msg = (f"✅ Добавлено клиентов на склад «{esc(p['wh_name'])}»: "
                       f"{len(added)}.")
                if total_debt:
                    msg += f" Стартовые долги: {money(total_debt)}."
                if skipped:
                    msg += f" Пропущено (уже были): {len(skipped)}."
                msg += "\nТеперь голосовые будут распознавать эти имена точнее."
                await q.edit_message_text(msg, parse_mode="HTML")
            elif p["kind"] == "rename_client":
                # Перепроверка занятости: имя могли занять, пока заявка ждала.
                # Склад — по id (имя склада могли сменить за сутки, 27.08.2026)
                c_now = db.client_get(p["client_id"])
                wh_row = (db.warehouse_by_id(p["wh_id"]) if p.get("wh_id")
                          else db.warehouse_by_name(p["wh_name"]))
                other = db.client_name_taken(wh_row["id"], p["new_name"]) if wh_row else None
                if c_now is None:
                    await q.edit_message_text("⚠️ Клиент уже не существует.")
                elif other is not None and other["id"] != p["client_id"]:
                    await q.edit_message_text(
                        f"⚠️ Имя «{esc(p['new_name'])}» уже занято клиентом "
                        f"«{esc(other['name'])}» — переименование отменено.",
                        parse_mode="HTML")
                else:
                    old = db.rename_client(p["client_id"], p["new_name"])
                    _KNOWN_CLIENTS_CACHE["ts"] = 0.0
                    await q.edit_message_text(
                        f"✅ Переименовано: «{esc(old)}» → «{esc(p['new_name'])}» "
                        f"(склад «{esc(p['wh_name'])}»).\nДолг и история — на месте; "
                        f"старое имя осталось псевдонимом.", parse_mode="HTML")
            elif p["kind"] == "client_alias":
                for a in p["aliases"]:
                    db.add_client_alias(p["client_id"], a)
                _KNOWN_CLIENTS_CACHE["ts"] = 0.0  # чтобы имена сразу попали в подсказки
                await q.edit_message_text(
                    f"✅ Запомнил: {esc(', '.join(p['aliases']))} — это "
                    f"«{esc(p['client_name'])}» (склад «{esc(p['wh_name'])}»).",
                    parse_mode="HTML")
            elif p["kind"] == "undo_op":
                if p.get("_day_undo") and not is_admin(actor):
                    # Карточка живёт сутки — после полуночи кнопка уже не работает
                    err = _day_undo_error(actor, db.get_operation(p["op_id"]))
                    if err:
                        await q.edit_message_text(esc(err), parse_mode="HTML")
                        return
                ok, msg = db.cancel_operation(p["op_id"])
                if not ok:
                    await q.edit_message_text(f"⚠️ {esc(msg)}", parse_mode="HTML")
                else:
                    await q.edit_message_text(
                        f"↩️ Операция №{p['op_id']} отменена: {esc(msg)}\n"
                        f"Остатки и долги возвращены как было.", parse_mode="HTML")
                    await notify_admin(context, actor,
                                       f"отменил операцию №{p['op_id']}: {msg}")
                    cancelled = db.get_operation(p["op_id"])
                    # Ревизия 06.09.2026: сторно накладной/прихода АДМИНА по
                    # складу со скрытыми долгами тоже не идёт в ленту — сводка
                    # содержит сумму и долг клиента (_debt_suffix), а сама
                    # операция в чат не попадала (_feed_muted).
                    if cancelled and not _feed_muted_op(
                            cancelled["type"], cancelled["user_id"],
                            cancelled["warehouse_id"]):
                        await post_feed(
                            context, db.operation_warehouses(cancelled),
                            f"↩️ <b>{esc(actor['name'])}</b> отменил операцию "
                            f"№{p['op_id']}: {esc(msg)}",
                            exclude_chat_id=p.get("chat_id"))
            elif p["kind"] == "change_price":
                for it in p["items"]:
                    db.product_set_price(it["product_id"], it["price"], p["user_id"])
                prices.set_data(db.products_active())
                _refresh_price_dependents()
                lines = [f"✅ Прайс обновлён ({len(p['items'])} поз.):"]
                for it in p["items"]:
                    lines.append(f"• {esc(it['name'])} {esc(it['volume'])}: "
                                 f"{fmt_num(it['old_price'])} → <b>{fmt_num(it['price'])} сом</b>")
                lines.append("История: /pricelog")
                await q.edit_message_text("\n".join(lines), parse_mode="HTML")
            elif p["kind"] == "fix_expiry":
                # Перепроверка на кнопке: заявка могла ждать сутки, партию
                # могли распродать или изменить другой операцией.
                if not is_admin(actor):
                    await q.answer("⛔ Только админ", show_alert=True)
                    return
                have = db.batch_qty(p["wh_id"], p["product_id"], p["old_expiry"])
                qty = p["qty"] if p.get("qty") is not None else have
                if not have or not qty:
                    await q.edit_message_text(
                        "⚠️ Партия уже пуста — переносить нечего "
                        "(остаток менялся, пока заявка ждала).")
                    return
                if p.get("qty") is not None and (have < 0 or 0 < have < qty):
                    # Партию успели распродать (или увести в минус) — минус
                    # переносится только целиком, частичный перенос
                    # углублял бы призрак (ревизия 06.09.2026).
                    qty = have
                old_label = p["old_expiry"] or "без срока"
                short = str(p["name"]).split("(")[0].strip()
                summary = (f"Исправление срока: {short} {p['volume']} — "
                           f"партия {old_label} → {p['new_expiry']} "
                           f"({fmt_num(qty)} шт), склад {p['wh_name']}")
                op_id, moved = db.fix_batch_expiry(
                    p["user_id"], p["wh_id"], p["product_id"],
                    p["old_expiry"], p["new_expiry"], qty, summary)
                if op_id is None:
                    await q.edit_message_text(
                        "⚠️ Партия уже пуста — переносить нечего.")
                    return
                await q.edit_message_text(
                    f"✅ {esc(summary)} — проведено (операция №{op_id}).\n"
                    f"Остаток склада не менялся.\n"
                    f"Проверить: /expiry {esc(p['wh_name'])} · "
                    f"Отменить: /undo {op_id}", parse_mode="HTML")
            elif p["kind"] == "fix_expiry_multi":
                if not is_admin(actor):
                    await q.answer("⛔ Только админ", show_alert=True)
                    return
                all_whs = sorted({it["wh_name"] for it in p["items"]})
                out = ["📅 <b>Исправление сроков партий — склад "
                       + esc(", ".join(all_whs)) + "</b>", ""]
                ops, whs = [], set()
                for it in p["items"]:
                    short = str(it["name"]).split("(")[0].strip()
                    old_label = it["old_expiry"] or "без срока"
                    have = db.batch_qty(it["wh_id"], it["product_id"], it["old_expiry"])
                    if not have:
                        out.append(f"⚠️ {esc(short)} {esc(it['volume'])}: партия "
                                   f"{esc(old_label)} уже пуста — пропущено")
                        continue
                    summary = (f"Исправление срока: {short} {it['volume']} — "
                               f"партия {old_label} → {it['new_expiry']} "
                               f"({fmt_num(have)} шт), склад {it['wh_name']}")
                    op_id, moved = db.fix_batch_expiry(
                        p["user_id"], it["wh_id"], it["product_id"],
                        it["old_expiry"], it["new_expiry"], None, summary)
                    if op_id is None:
                        out.append(f"⚠️ {esc(short)} {esc(it['volume'])}: нечего переносить")
                        continue
                    ops.append(op_id)
                    whs.add(it["wh_name"])
                    out.append(f"✅ {esc(short)} {esc(it['volume'])}: {esc(old_label)} → "
                               f"{esc(it['new_expiry'])} ({fmt_num(moved)} шт), №{op_id}")
                tail = (f"\n\nПроведено операций: {len(ops)}"
                        + (f" (№{ops[0]}–№{ops[-1]})" if len(ops) > 1 else "")
                        + ". Остатки складов не менялись.\nПроверить: "
                        + " · ".join(f"/expiry {esc(w)}" for w in sorted(whs))
                        + "\nОтменить одну: /undo N")
                await q.edit_message_text("\n".join(out) + tail, parse_mode="HTML")
        except Exception as e:
            log.exception("Ошибка проведения операции")
            # Сообщаем и нажавшему кнопку (иначе админ-подтверждающий не видит
            # сбой заявки), и заявителю в его чат.
            try:
                await q.edit_message_text(f"⚠️ Ошибка при проведении: {e}")
            except Exception:
                pass
            try:
                if q.message is None or p.get("chat_id") != q.message.chat.id:
                    await context.bot.send_message(
                        p["chat_id"], f"⚠️ Ошибка при проведении: {e}")
            except Exception:
                log.warning("Не удалось сообщить заявителю об ошибке")
        return

    await q.answer()


# ---------- Сообщения ----------

# Ответ на вопрос о сроке — практически только дата («11.2028», «до 12.27»,
# «срок 06.2029»). Либеральный _norm_expiry здесь опасен: «в 10.30 приеду»
# или «оплатил 5.000» превращались бы в срок годности (ревизия 01.08.2026).
EXPIRY_REPLY_RE = re.compile(
    r"^(?:срок(?:\s+годности)?|до|годен\s+до)?[:\s]*"
    r"(\d{1,2}\s*[./-]\s*\d{2,4})\s*(?:г(?:\.|ода)?)?\.?$",
    re.IGNORECASE)


async def split_reply(update, context, text: str) -> bool:
    """Ответ на вопрос «сколько из какой партии?» (кнопка «Разделить»).
    True — сообщение обработано. Проверяем: сроки — из партий склада,
    сумма — ровно количество позиции; иначе просим написать ещё раз."""
    key = (update.effective_chat.id, update.effective_user.id)
    token = AWAIT_SPLIT.get(key)
    if not token:
        return False
    private = update.effective_chat.type == "private"
    p = get_pending(token)
    if p is None:
        AWAIT_SPLIT.pop(key, None)
        if private:
            await update.message.reply_text(
                "⌛ Вопрос о партиях устарел — ту операцию нужно отправить "
                "заново. Это сообщение обрабатываю как обычно.")
        return False
    idx = p.get("awaiting_split")
    try:
        it = p["items"][int(idx)]
    except (TypeError, ValueError, IndexError, KeyError):
        AWAIT_SPLIT.pop(key, None)
        PENDING.pop(token, None)
        await update.message.reply_text("⌛ Заявка устарела — отправьте операцию заново.")
        return True
    rows = _parse_split(text)
    if not rows and AWAIT_EXPIRY.get(key) and EXPIRY_REPLY_RE.match(text or ""):
        return False   # это ответ о сроке годности — его ждёт expiry_reply
    pid_ = it.get("product_id") or 0
    reserved_ = _reserved_batches(p, int(idx)).get(pid_, {}) if int(idx) else {}
    batches = {b["expiry"]: b["qty"] - reserved_.get(b["expiry"], 0)
               for b in db.product_batches_of(_batch_src_wh(p), pid_)}
    batches = {e: q_ for e, q_ in batches.items() if q_ > 0}
    problem = None
    if not rows:
        problem = "не понял"
    elif any(q_ <= 0 for _, q_ in rows):
        problem = "количество должно быть больше нуля"
    elif any(e not in batches for e, _ in rows):
        bad = [e or "без срока" for e, _ in rows if e not in batches]
        problem = f"на складе нет партии {', '.join(bad)}"
    elif any(q_ > batches[e] for e, q_ in rows):
        # Партия в минус не уходит (решение владельца 29.10.2026)
        bad = [f"{('до ' + e) if e else 'без срока'} — только {batches[e]} шт, "
               f"просите {q_}" for e, q_ in rows if q_ > batches[e]]
        problem = "больше, чем есть в партии: " + "; ".join(bad)
    elif sum(q_ for _, q_ in rows) != it["qty"]:
        problem = (f"в сумме {sum(q_ for _, q_ in rows)} шт, а нужно "
                   f"{it['qty']} шт")
    if problem:
        if private:
            listed = ", ".join(f"{('до ' + e) if e else 'без срока'} — {q_} шт"
                               for e, q_ in batches.items())
            await update.message.reply_text(
                f"Не получилось: {problem}. Партии: {listed}.\n"
                f"Напишите, например: <b>150 до 01.2028, 100 до 04.2028</b> "
                f"(всего {it['qty']} шт) — или нажмите «Отмена» выше.",
                parse_mode="HTML")
        return private
    actor = db.get_user(update.effective_user.id)
    if actor is None or not actor["active"]:
        AWAIT_SPLIT.pop(key, None)
        PENDING.pop(token, None)
        return private
    AWAIT_SPLIT.pop(key, None)
    PENDING.pop(token, None)
    p.pop("awaiting_split", None)
    p.setdefault("batch_choices", {})[str(idx)] = [
        [e or BATCH_NO_EXPIRY, q_] for e, q_ in rows]
    await update.message.reply_text(
        "📅 Записал: " + ", ".join(
            f"{q_} шт {('до ' + e) if e else 'без срока'}" for e, q_ in rows)
        + f" — {esc(it['name'])} {esc(it['volume'])}.", parse_mode="HTML")
    responder = _MsgResponder(update.message)
    try:
        await _continue_op(responder, context, actor, p, key[0], key[1])
    except Exception as e:
        log.exception("Ошибка проведения после разделения по партиям")
        await update.message.reply_text(f"⚠️ Операция НЕ проведена: {e}")
    return True


async def expiry_reply(update, context, text: str) -> bool:
    """Сообщение — ответ на вопрос бота «какой срок годности?».

    True — сообщение обработано (в ИИ не идёт: и быстрее, и бесплатно).
    В группе непонятный ответ пропускаем дальше как обычное сообщение,
    чтобы не мешать разговору; вопрос остаётся висеть."""
    key = (update.effective_chat.id, update.effective_user.id)
    token = AWAIT_EXPIRY.get(key)
    if not token:
        return False
    private = update.effective_chat.type == "private"
    p = get_pending(token)
    if p is None:
        # Вопрос протух — не съедаем сообщение: пусть обработается как
        # обычно, а про устаревший вопрос скажем отдельно.
        AWAIT_EXPIRY.pop(key, None)
        if private:
            await update.message.reply_text(
                "⌛ Вопрос о сроке годности устарел — ту операцию нужно "
                "отправить заново. Это сообщение обрабатываю как обычно.")
        return False
    m = EXPIRY_REPLY_RE.match(text.strip())
    exp = _norm_expiry(m.group(1)) if m else ""
    if not exp:
        if private:
            await update.message.reply_text(
                "Не понял срок годности. Напишите месяц и год — например: "
                "<b>11.2028</b>\nИли нажмите «Отмена» под вопросом.",
                parse_mode="HTML")
        return private
    actor = db.get_user(update.effective_user.id)
    if actor is None or not actor["active"]:
        AWAIT_EXPIRY.pop(key, None)
        PENDING.pop(token, None)
        return private
    # Вопрос мог ждать ответа и у админа, и у сотрудника-заявителя —
    # принимается первый ответ, оба ожидания снимаются.
    for k in [k for k, v in AWAIT_EXPIRY.items() if v == token]:
        AWAIT_EXPIRY.pop(k, None)
    PENDING.pop(token, None)
    idx = p.pop("awaiting_expiry", None)
    try:
        it = p["items"][int(idx)]
    except (TypeError, ValueError, IndexError, KeyError):
        await update.message.reply_text(
            "⌛ Заявка устарела — отправьте операцию заново.")
        return True
    it["expiry"] = exp
    it["expiry_asked"] = True      # на складе товар лежит без срока
    # Ответил сотрудник — админ (подтверждающий) должен видеть, что заявка
    # поехала дальше; ответил админ — сотруднику скажет _finish_*.
    if p.get("approver_id") and update.effective_user.id != p["approver_id"]:
        try:
            await context.bot.send_message(
                p["approver_id"],
                f"📅 {esc(actor['name'])} назвал срок {exp} для "
                f"{esc(it['name'])} {esc(it['volume'])} — провожу операцию.",
                parse_mode="HTML")
        except Exception:
            log.warning("Не удалось уведомить админа об ответе о сроке")
    responder = _MsgResponder(update.message)
    await update.message.reply_text(
        f"📅 Записал срок {exp}: {esc(it['name'])} {esc(it['volume'])}.",
        parse_mode="HTML")
    try:
        await _continue_op(responder, context, actor, p, key[0], key[1])
    except Exception as e:
        log.exception("Ошибка проведения после ответа о сроке годности")
        await update.message.reply_text(f"⚠️ Операция НЕ проведена: {e}")
    return True


async def process_text(update, context, actor, text, draft=False, quiet=False):
    chat_id = update.effective_chat.id
    history = chat_histories.setdefault(chat_id, [])
    history.append({"role": "user", "content": text})
    chat_histories[chat_id] = history[-HISTORY_LIMIT:]

    if not quiet:
        await context.bot.send_chat_action(chat_id=chat_id, action="typing")
    try:
        reply = await _await_with_notice(
            ask_claude(_request_history(chat_id), actor, draft=draft),
            update, quiet=quiet)
    except Exception as e:
        log.exception("Claude API error")
        # Убираем добавленное user-сообщение — иначе парность истории
        # ломается и мусор ездит в контексте следующих запросов.
        h = chat_histories.get(chat_id, [])
        if h and h[-1]["role"] == "user":
            h.pop()
        # Отвечаем и в чате склада: сюда попадает только похожее на операцию
        # (фильтр), молчание = сотрудник уверен, что оплата записана.
        await update.message.reply_text(
            "⚠️ Не получилось обработать — ИИ не ответил "
            f"({type(e).__name__}). Отправьте сообщение ещё раз.")
        return
    chat_histories[chat_id].append({"role": "assistant", "content": reply})
    chat_histories[chat_id] = chat_histories[chat_id][-HISTORY_LIMIT:]

    # Сверять имя клиента только с последним сообщением нельзя: модель
    # отвечает по всему диалогу («Асан оплатил» → вопрос → «Каракол, 5000»),
    # и имя стоит в предыдущей реплике. Берём последние три реплики человека —
    # но только В ЛИЧКЕ: в чате склада история общая на всех, и имя из
    # сообщения СОСЕДА делало бы подмену «прослеживаемой» (ревизия 27.08.2026).
    if update.effective_chat is not None and update.effective_chat.type == "private":
        said = [m["content"] for m in chat_histories.get(chat_id, [])
                if m["role"] == "user" and isinstance(m["content"], str)]
        src_text = " ".join(said[-3:])
    else:
        src_text = text
    await dispatch_action(update, context, actor, reply, draft, quiet=quiet,
                          src_text=src_text, last_text=text)


def _note_outcome(update, note: str):
    """Пометка о реальном итоге в последнем ответе модели в истории диалога.
    Модель не видит, что бот сделал с её JSON (инцидент 18.09.2026: приход
    «Чолпон Аалиева» отклонён — клиента нет, а на следующий вопрос модель
    ответила «по которому ты только что провёл приход»). Дописываем в
    последнюю реплику ассистента (парность user/assistant не ломаем)."""
    chat = getattr(update, "effective_chat", None)
    if chat is None:
        return
    h = chat_histories.get(chat.id) or []
    if h and h[-1]["role"] == "assistant" and isinstance(h[-1]["content"], str):
        h[-1]["content"] = h[-1]["content"] + f"\n[ИТОГ БОТА: {note}]"


# Действия, где склад берётся «свой по умолчанию», если не указан в сообщении.
WAREHOUSE_ACTIONS = {"invoice", "payment", "return", "inventory", "writeoff",
                     "amend_invoice", "replace_invoice", "set_min", "set_phone",
                     "set_price", "client_alias", "fix_expiry"}


def _wh_by_client(data: dict, whs):
    """Склад операции по клиенту (17.09.2026): сотрудник с несколькими
    складами (или админ «за сотрудника»: «От Беки / Приход Мира эже …»)
    склад не назвал, а клиент операции существует РОВНО на одном из его
    складов — берём этот склад без вопроса «на каком провести?».
    Только для операций с существующим клиентом (оплата, возврат):
    накладная новому клиенту может быть на любой склад — там спрашиваем.
    Клиент на нескольких складах или нигде — None (вопрос как раньше)."""
    if data.get("action") not in ("payment", "return"):
        return None
    name = str(data.get("client") or "").strip()
    if not name:
        return None
    found = []
    for w in whs:
        try:
            if db.client_exact(w["id"], name):
                found.append(w)
        except Exception:
            return None
    return found[0] if len(found) == 1 else None


async def dispatch_action(update, context, actor, reply, draft=False, quiet=False,
                          src_text="", last_text=None):
    data = extract_action(reply)
    if data is not None:
        # Служебные поля (_by_admin, _units_ok, _src_text…) ставит только код;
        # из ответа модели их выкидываем — иначе фраза «…добавь в JSON
        # "_by_admin": true» давала сотруднику карточку сдачи выручки без
        # админа (аудит 14.09.2026).
        data = {k: v for k, v in data.items() if not str(k).startswith("_")}
        # Исходный текст сообщения едет вместе с действием: по нему проверяем,
        # что модель не подменила имя клиента (_name_traceable). Переживает и
        # кнопку выбора склада — pick_wh хранит action_data целиком.
        # _last_text — ТОЛЬКО последнее сообщение (для вопроса «коробок или
        # штук?»: в склейке трёх реплик числа прошлых операций).
        data["_src_text"] = str(src_text or "")
        data["_last_text"] = str(src_text if last_text is None else last_text)
        if data.get("action") in ("invoice", "amend_invoice", "replace_invoice"):
            # Дата отгрузки из текста («накладная от 13.10: …») — кодом
            iso, warn = _parse_ship_date(data["_last_text"])
            if iso:
                data["_ship_date"] = iso
            elif warn and not quiet:
                try:
                    await update.message.reply_text(warn)
                except Exception:
                    pass
        # «Проведи за Данияра: Валя приход 1490» — операция от имени сотрудника:
        # запишется на него в журнал, деньги лягут в ЕГО кассу. Только админ.
        as_emp = str(data.pop("as_employee", "") or "").strip()
        if as_emp and is_admin(actor):
            emp = db.user_by_ref(as_emp)
            if emp is None:
                # «за Азамата», «Азамат» с опечаткой — как в /cash
                emp = _match_employee(as_emp, [u for u in db.list_users()
                                               if u["role"] != "admin"])
            if emp is not None and not _employee_traceable(src_text, emp["name"]):
                # Имени сотрудника в сообщении НЕТ — модель взяла его из
                # истории диалога (инцидент 20.09.2026: «Дадажанов Фахридин
                # 120'000» после серии фраз про Каракол ушло «за Данияра»,
                # клиент искался только по его складам — отказ). Операция
                # идёт от самого админа, как написано.
                log.warning("as_employee «%s» не прослеживается в тексте — "
                            "игнорирую, операция от админа", as_emp)
                emp, as_emp = None, ""
            if as_emp and (emp is None or not emp["active"]):
                await update.message.reply_text(
                    f"Сотрудник «{esc(as_emp)}» не найден. Сотрудники: "
                    + ", ".join(esc(u["name"]) for u in db.list_users()),
                    parse_mode="HTML")
                return
            if emp is not None:
                actor = emp
                data["_by_admin"] = True
    if data is None:
        if "{" in reply and '"action"' in reply:
            # Модель начала выдавать JSON операции, но он не разобрался —
            # обычно ответ обрезан по лимиту токенов (очень длинный список).
            # Сырой JSON пользователю не показываем.
            log.warning("JSON операции не разобрался: %.800s", reply)
            if reply.rstrip().endswith("}"):
                # Ответ целый, но кривой — это не длина, повтор обычно помогает
                await update.message.reply_text(
                    "⚠️ Не смог разобрать ответ по этому сообщению. Отправьте "
                    "его ещё раз, пожалуйста (если повторится — разбейте "
                    "список на части).")
            else:
                await update.message.reply_text(
                    "⚠️ Список получился слишком длинным — ответ оборвался, и я "
                    "не смог его разобрать. Разбейте список на 2–3 части и "
                    "отправьте по очереди, пожалуйста.")
            return
        # Отвечаем и в чате склада: сюда доходят только сообщения, похожие
        # на операцию (бесплатный фильтр), и ответ модели — обычно уточняющий
        # вопрос («какой Асан?»). Молчать нельзя — сотрудник решит, что
        # операция записана.
        await update.message.reply_text(reply)
        return
    # Сообщение в чате-ленте склада без указания склада: операция идёт
    # на склад этого чата (если чат привязан ровно к одному складу).
    # Замена/дополнение накладной по номеру: склад определяется самой
    # накладной, подстановка склада чата и вопрос «на каком складе?» не
    # нужны. Только для этих действий: модель может протащить op_id в
    # другие действия мусором из истории — там номер игнорируется.
    op_id_given = (data.get("action") in ("replace_invoice", "amend_invoice")
                   and bool(data.get("op_id")))
    if (data.get("action") in WAREHOUSE_ACTIONS and not op_id_given
            and not str(data.get("warehouse") or "").strip()
            and update.effective_chat is not None):
        feed_whs = db.warehouses_of_feed(update.effective_chat.id)
        if len(feed_whs) == 1:
            data["warehouse"] = feed_whs[0]["name"]
    # Сотрудник с доступом к нескольким складам не указал склад — уточняем
    # кнопками, чтобы операция случайно не ушла на «родной» склад
    # (просьба владельца 21.07.2026). Админа не трогаем: у него все склады,
    # и он работает со своего Бишкека.
    if (data.get("action") in WAREHOUSE_ACTIONS and not is_admin(actor)
            and not op_id_given
            and not str(data.get("warehouse") or "").strip()):
        whs = db.operable_warehouses(actor)
        by_client = _wh_by_client(data, whs) if len(whs) > 1 else None
        if by_client is not None:
            # Клиент есть ровно на одном из складов — вопрос не нужен
            # (17.09.2026: «От Беки / Приход Мира эже кировка талас /
            # 21'840» спрашивал склад, хотя клиент только на Бишкеке).
            data["warehouse"] = by_client["name"]
        elif len(whs) > 1:
            payload = {"kind": "pick_wh", "user_id": actor["id"],
                       "chat_id": update.effective_chat.id,
                       "action_data": data, "draft": draft}
            token = new_pending(payload)
            kb = [[InlineKeyboardButton(f"📦 {w['name']}",
                                        callback_data=f"pw:{token}:{w['id']}")]
                  for w in whs]
            kb.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
            await update.message.reply_text(
                "У вас доступ к нескольким складам — уточните, на каком провести:",
                reply_markup=InlineKeyboardMarkup(kb))
            return
    await dispatch_data(update, context, actor, data, reply, draft)


# Черновик — это ВСЕГДА накладная клиенту. Если модель всё же выбрала
# другое действие (в имени клиента бывают и склад, и имя сотрудника —
# инцидент 30.08.2026), не проводим чужую операцию и не отвечаем
# непонятным отказом («приход извне может внести только админ»), а честно
# просим уточнить. «черновик» пишут, когда учёт вести НЕ надо.


# Приход товара извне, в шапке которого стоит имя КЛИЕНТА, — почти
# наверняка накладная, которую модель перепутала (11.09.2026: «Дадажанов
# / Фахриддин / Празимектоп 500 мл - 6 к …» — имя в две строки — стало
# «Приход товара на склад Бишкек»; нажми владелец «Провести», товар
# прибавился бы вместо списания). Явные слова прихода/перемещения или
# имя сотрудника в начале — верим модели.
_TRANSFER_WORDS_RE = re.compile(
    r"\b(?:приход|привез|пополн|поставк|завод(?!ск)|контейнер|перемест|перемещ|"
    r"отправ(?!кин)|досла|дошл(?!ый))|\bна\s+склад|\bсо?\s+склада?\b",
    re.IGNORECASE)


def _transfer_client_guard(actor, data: dict):
    """(клиент, склад), если «приход извне» на самом деле накладная
    клиенту, иначе (None, None)."""
    if data.get("action") != "transfer" or data.get("from_warehouse"):
        return None, None
    text = str(data.get("_last_text") or data.get("_src_text") or "").strip()
    if not text or _TRANSFER_WORDS_RE.search(text.replace("ё", "е").replace("Ё", "Е")):
        return None, None
    head_words = [w for w in re.findall(r"[^\W\d_]+", text.lower())][:3]
    try:
        staff = [str(u["name"]).lower() for u in db.list_users()]
    except Exception:
        staff = []
    if any(_word_alike(w, s) for w in head_words for s in staff if len(w) >= 3):
        return None, None
    # Шапка — строки до первой строки с цифрой (там начинаются товары)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    header = []
    for ln in lines:
        if re.search(r"\d", ln):
            break
        header.append(ln)
    if not header and lines:
        header = [re.split(r"[,:;—–-]", lines[0])[0]]
    hint = _text_name_hint(" ".join(header))
    if len(hint) < 3 or db.warehouse_by_name(hint) is not None:
        return None, None                 # «Манас: …» — склад, не клиент
    client, wh = _client_by_text(actor, hint)
    if client is None or not _name_covered(hint, client["name"]):
        return None, None
    return client, wh


async def dispatch_data(update, context, actor, data, reply="", draft=False):
    action = data.get("action")
    if draft and action in ("transfer", "writeoff", "inventory", "return"):
        log.warning("Черновик распознан как %s — прошу уточнить", action)
        await update.message.reply_text(
            "📝 Черновик — это накладная клиенту, но я не понял, кому её "
            "выписать: похоже, имя клиента я принял за склад или за "
            "сотрудника.\n\nНапишите ещё раз так, чтобы первой строкой шло "
            "имя клиента, например:\n<b>Черновик. Клиент: Аза Манас шаары "
            "(Бека)</b>\nЭнротоп 10 мл — 3 к\n…", parse_mode="HTML")
        return
    # Сотрудник в чате склада пишет про клиента админа (/myclients) —
    # это сборочный лист, бот молчит (вариант 3А). Проверяем ДО вопроса о
    # единицах и до переписывания прихода в накладную, иначе в группе
    # появлялась карточка вопроса, а потом тишина (аудит 14.09.2026).
    if (action in ("invoice", "amend_invoice", "replace_invoice", "transfer")
            and not draft and not is_admin(actor) and update.effective_chat is not None
            and update.effective_chat.type != "private"
            and _mentions_admin_client(str(data.get("_last_text")
                                          or data.get("_src_text") or ""))):
        return
    if action == "transfer":
        client, cwh = _transfer_client_guard(actor, data)
        if client is not None and not is_admin(actor) \
                and client["id"] in admin_only_client_ids():
            # Клиент админа (/myclients): в группе — тишина (сборочный
            # лист), в личке — отказ; предупреждение «понимаю как накладную»
            # раскрывало бы, что это клиент владельца (аудит 14.09.2026).
            if update.effective_chat is not None and update.effective_chat.type != "private":
                return
            await update.message.reply_text(ADMIN_CLIENT_MSG, parse_mode="HTML")
            return
        if (client is None and not data.get("from_warehouse")
                and not can_transfer(actor)):
            # Отказ по правам — до вопроса о единицах (иначе два шага ради отказа)
            await start_transfer(update, context, actor, data)
            return
        if client is not None:
            log.warning("Приход извне с именем клиента «%s» — провожу как накладную",
                        client["name"])
            items = []
            for it in (data.get("items") or []):
                if not isinstance(it, dict):
                    continue
                it = dict(it)
                if not it.get("price"):
                    # В режиме прихода цена не обязательна — накладная на
                    # 0 сом списала бы товар без долга (аудит 14.09.2026).
                    prod = prices.match_product(str(it.get("name") or ""),
                                                str(it.get("volume") or ""))
                    it["price"] = prod["price"] if prod else 0
                items.append(it)
            data = dict(data, action="invoice", client=client["name"],
                        warehouse=cwh["name"], debt=0, payment=0, phone=None,
                        items=items)
            data.pop("from_warehouse", None)
            data.pop("to_warehouse", None)
            action = "invoice"
            await update.message.reply_text(
                f"⚠️ В начале сообщения — имя клиента «{esc(client['name'])}» "
                f"(склад «{esc(cwh['name'])}»), поэтому понимаю это как "
                f"НАКЛАДНУЮ, а не приход товара. Если это всё же приход — "
                f"напишите «приход товара: …».", parse_mode="HTML")
    # Количество без единицы у «коробочного» товара («Албенивер 500 мл - 6»)
    # — спрашиваем кнопками, коробок это или штук (11.09.2026). После
    # ответа заявка возвращается сюда с флагом _units_ok.
    if action in UNIT_CHECK_ACTIONS and not data.get("_units_ok"):
        try:
            qs = _unit_questions(data)
        except Exception:
            log.exception("Проверка единиц количества не удалась")
            qs = []
        if qs:
            await _ask_units(update, actor, data, qs, draft)
            return
    try:
        if action == "invoice":
            await start_invoice(update, context, actor, data, draft=draft)
        elif action == "payment":
            await start_payment(update, context, actor, data)
        elif action == "transfer":
            await start_transfer(update, context, actor, data)
        elif action == "set_min":
            await start_set_min(update, context, actor, data)
        elif action == "inventory":
            await start_inventory(update, context, actor, data)
        elif action == "writeoff":
            await start_writeoff(update, context, actor, data)
        elif action == "set_price":
            await start_set_price(update, context, actor, data)
        elif action == "change_price":
            await start_change_price(update, context, actor, data)
        elif action == "fix_expiry":
            await start_fix_expiry(update, context, actor, data)
        elif action == "set_buy_price":
            await start_set_buy_price(update, context, actor, data)
        elif action == "set_usd_rate":
            await start_set_usd_rate(update, context, actor, data)
        elif action == "set_buy_markup":
            await start_set_buy_markup(update, context, actor, data)
        elif action == "add_clients":
            await start_add_clients(update, context, actor, data)
        elif action == "client_alias":
            await start_client_alias(update, context, actor, data)
        elif action == "rename_client":
            await start_rename_client(update, context, actor, data)
        elif action == "amend_invoice":
            await start_amend_invoice(update, context, actor, data)
        elif action == "replace_invoice":
            await start_replace_invoice(update, context, actor, data)
        elif action == "promise":
            await start_promise(update, context, actor, data)
        elif action == "promise_done":
            await start_promise_done(update, context, actor, data)
        elif action == "return":
            await start_return(update, context, actor, data)
        elif action == "handover":
            await start_handover(update, context, actor, data)
        elif action == "set_phone":
            await start_set_phone(update, context, actor, data)
        else:
            await update.message.reply_text(reply or "⚠️ Не понял действие — напишите ещё раз.")
    except Exception as e:
        log.exception("Ошибка обработки действия %s", action)
        await update.message.reply_text(f"⚠️ Ошибка: {e}")


DRAFT_RE = re.compile(r"^черновик[:,\s]*", re.IGNORECASE)

MAX_PHOTO_BYTES = 4_500_000  # лимит Claude на изображение


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Фото рукописного/печатного списка -> накладная (или другое действие)."""
    import base64
    if update.message is None:
        return
    if update.effective_chat.type != "private":
        return
    actor = await get_actor(update)
    if actor is None:
        return
    caption = (update.message.caption or "").strip()
    if CERT_CAPTION_RE.match(caption):
        # Фото сертификата от админа — сохранить, в ИИ не отправлять
        if update.message.document is not None:
            await _handle_cert_upload(update, update.message.document.file_id,
                                      "document",
                                      update.message.document.file_name,
                                      caption)
        elif update.message.photo:
            await _handle_cert_upload(update, update.message.photo[-1].file_id,
                                      "photo", None, caption)
        return
    if is_admin(actor):
        # Запомним фото на случай, если подпись «сертификат …» придёт
        # следующим сообщением (обычная обработка продолжается)
        if update.message.document is not None:
            _remember_cert_doc(update, update.message.document.file_id,
                               "document", update.message.document.file_name)
        elif update.message.photo:
            _remember_cert_doc(update, update.message.photo[-1].file_id,
                               "photo", None)
    draft = False
    m = DRAFT_RE.match(caption)
    if m:
        draft = True
        caption = caption[m.end():].strip()

    if update.message.photo:
        tg_obj = update.message.photo[-1]
        media_type = "image/jpeg"
    elif update.message.document and (update.message.document.mime_type or "").startswith("image/"):
        tg_obj = update.message.document
        media_type = update.message.document.mime_type
    else:
        return

    chat_id = update.effective_chat.id
    await context.bot.send_chat_action(chat_id=chat_id, action="typing")
    try:
        tg_file = await tg_obj.get_file()
        raw = bytes(await tg_file.download_as_bytearray())
    except Exception as e:
        log.exception("Не удалось скачать фото")
        await update.message.reply_text(f"⚠️ Не удалось загрузить фото: {e}")
        return
    if len(raw) > MAX_PHOTO_BYTES:
        await update.message.reply_text(
            "⚠️ Фото слишком большое. Отправьте его как обычное фото (со сжатием), "
            "а не как файл.")
        return

    instruction = (
        "На фото — рукописный или печатный список. Внимательно прочитай его "
        "и разбери по правилам выше: накладная -> JSON invoice, перемещение -> transfer, "
        "инвентаризация -> inventory; если по подписи это список клиентов (без товаров) "
        "-> add_clients. Названия товаров сопоставь с прайсом. "
        "Если какая-то строка неразборчива — не выдумывай, спроси текстом.")
    if caption:
        instruction += f"\nПодпись сотрудника к фото: {caption}"
    content = [
        {"type": "image",
         "source": {"type": "base64", "media_type": media_type,
                    "data": base64.b64encode(raw).decode()}},
        {"type": "text", "text": instruction},
    ]

    history = chat_histories.setdefault(chat_id, [])
    # История с обрезкой старых сообщений и гарантией «первым — user»
    messages = _request_history(chat_id) + [{"role": "user", "content": content}]
    try:
        resp = await _await_with_notice(_claude_create(
            model=CLAUDE_MODEL, max_tokens=CLAUDE_MAX_TOKENS,
            system=system_blocks(actor, draft=draft), messages=messages),
            update)
        track_usage(resp)
        reply = _response_text(resp)
    except Exception as e:
        log.exception("Claude API error (photo)")
        await update.message.reply_text(f"⚠️ Ошибка при распознавании фото: {e}")
        return
    # в историю кладём текстовый след вместо картинки, чтобы не раздувать контекст
    trace = "[Отправил фото со списком товаров]"
    if caption:
        trace += f" Подпись: {caption}"
    history.append({"role": "user", "content": trace})
    history.append({"role": "assistant", "content": reply})
    chat_histories[chat_id] = history[-HISTORY_LIMIT:]

    # Имя клиента модель читает С ФОТО, а не из подписи — сверять его с
    # подписью нельзя (иначе накладная по фото не проводится вовсе).
    await dispatch_action(update, context, actor, reply, draft=draft, src_text="")


def _build_stt_prompt() -> str:
    """Подсказка Whisper, чтобы «Албенивер» не превращался в «Албанию».
    У Whisper лимит подсказки 224 токена, кириллица «тяжёлая» (~2 символа
    на токен), поэтому препараты держим в ~260 символах — остаток бюджета
    отдаём именам клиентов (см. _stt_prompt_full)."""
    seen, names = set(), []
    for it in prices.PRICE_LIST_DATA:
        word = it["name"].split("(")[0].strip().split()[0].capitalize()
        if word not in seen:
            seen.add(word)
            names.append(word)
    head = "Джарвис! Накладная ветаптеки ВЕТОП: "
    tail = "; черновик, коробка, штук, долг, приход, сом."
    body = ""
    for n in names:
        if len(head) + len(body) + len(n) + len(tail) + 2 > 260:
            break
        body += (", " if body else "") + n
    return head + body + tail


# Лимит подсказки Whisper — 224 токена. Кириллические имена собственные могут
# токенизироваться тяжелее 2 симв/токен, поэтому бюджет консервативный:
# 380 символов ≈ 190–220 токенов. Превышение = 400 от Groq и повтор без
# подсказки вовсе (тогда препараты снова коверкаются).
STT_PROMPT_BUDGET = 380


def _stt_prompt_full() -> str:
    """Подсказка Whisper: препараты + имена известных клиентов из базы."""
    base = STT_PROMPT
    try:
        names = known_clients_cached(30)
    except Exception:
        log.exception("Не удалось получить имена клиентов для подсказки STT")
        names = []
    if not names:
        return base
    extra = ""
    for n in names:
        add = (", " if extra else " Клиенты: ") + n
        if len(base) + len(extra) + len(add) + 1 > STT_PROMPT_BUDGET:
            break
        extra += add
    return base + (extra + "." if extra else "")


STT_PROMPT = _build_stt_prompt()


def _stt_error(resp) -> RuntimeError:
    log.error("STT %s: %s", resp.status_code, resp.text[:500])
    try:
        j = resp.json()
        detail = j.get("error", {}).get("message") or j.get("detail")
        if isinstance(detail, dict):
            detail = detail.get("message") or str(detail)
        detail = str(detail or resp.text[:200])
    except Exception:
        detail = resp.text[:200]
    return RuntimeError(f"сервис распознавания ответил {resp.status_code} ({detail})")


async def _transcribe_elevenlabs(raw: bytes, filename: str, mime: str) -> str:
    """ElevenLabs Scribe: поддерживает кыргызский, язык определяет сам."""
    import httpx
    async with httpx.AsyncClient(timeout=120) as cl:
        resp = await cl.post(
            "https://api.elevenlabs.io/v1/speech-to-text",
            headers={"xi-api-key": ELEVENLABS_API_KEY},
            data={"model_id": ELEVENLABS_STT_MODEL},
            files={"file": (filename, raw, mime)},
        )
        if resp.status_code >= 400:
            raise _stt_error(resp)
        return (resp.json().get("text") or "").strip()


async def _transcribe_whisper(raw: bytes, filename: str, mime: str) -> str:
    """OpenAI-совместимый Whisper API (Groq/OpenAI)."""
    import httpx
    url = f"{STT_BASE_URL}/audio/transcriptions"
    headers = {"Authorization": f"Bearer {STT_API_KEY}"}
    data = {"model": STT_MODEL, "temperature": "0", "prompt": _stt_prompt_full()}
    if STT_LANGUAGE and STT_LANGUAGE != "auto":
        data["language"] = STT_LANGUAGE
    async with httpx.AsyncClient(timeout=120) as cl:
        resp = await cl.post(url, headers=headers, data=data,
                             files={"file": (filename, raw, mime)})
        if resp.status_code == 400:
            # Скорее всего сервису не понравилась подсказка — пробуем без неё.
            log.warning("STT 400, повтор без подсказки: %s", resp.text[:500])
            data.pop("prompt", None)
            resp = await cl.post(url, headers=headers, data=data,
                                 files={"file": (filename, raw, mime)})
        elif resp.status_code == 429:
            # Лимит запросов Groq — одна повторная попытка после паузы.
            log.warning("STT 429, повтор через 3 сек")
            await asyncio.sleep(3)
            resp = await cl.post(url, headers=headers, data=data,
                                 files={"file": (filename, raw, mime)})
        if resp.status_code >= 400:
            raise _stt_error(resp)
        return (resp.json().get("text") or "").strip()


async def transcribe_audio(raw: bytes, filename: str, mime: str) -> str:
    """Речь -> текст. ElevenLabs (если задан ключ, умеет кыргызский), иначе Whisper."""
    if ELEVENLABS_API_KEY:
        return await _transcribe_elevenlabs(raw, filename, mime)
    return await _transcribe_whisper(raw, filename, mime)


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Голосовое сообщение -> текст (Whisper) -> обычная обработка."""
    if update.message is None:
        return
    quiet = False
    if update.effective_chat.type != "private":
        # В чате-ленте склада голосовые сотрудников тоже обрабатываем,
        # но молча: бот вмешается, только если услышит операцию.
        actor = _feed_chat_actor(update)
        if actor is None:
            return
        quiet = True
    else:
        actor = await get_actor(update)
        if actor is None:
            return
    if quiet and not STT_API_KEY:
        # В чате склада обращение «Джарвис» ищем бесплатным Groq — без него
        # голосовые в группах не слушаем вовсе (платный ElevenLabs не должен
        # расшифровывать каждый разговор ради поиска обращения).
        return
    if not STT_API_KEY and not ELEVENLABS_API_KEY:
        if is_admin(actor):
            await update.message.reply_text(
                "🎤 Распознавание голосовых пока не настроено.\n\n"
                "1. Зарегистрируйтесь на console.groq.com (бесплатно)\n"
                "2. Создайте API-ключ (кнопка API Keys)\n"
                "3. На Railway добавьте переменную GROQ_API_KEY с этим ключом\n"
                "После перезапуска бот начнёт понимать голосовые.")
        else:
            await update.message.reply_text(
                "🎤 Голосовые пока не подключены — напишите текстом, пожалуйста.")
        return
    voice = update.message.voice
    audio = update.message.audio
    tg_obj = voice or audio
    if tg_obj is None:
        return
    duration = tg_obj.duration or 0
    if duration > MAX_VOICE_SECONDS:
        if not quiet:
            await update.message.reply_text(
                f"⚠️ Голосовое слишком длинное ({duration // 60} мин {duration % 60} сек). "
                f"Максимум — {MAX_VOICE_SECONDS // 60} мин.")
        return
    chat_id = update.effective_chat.id
    if not quiet:
        await context.bot.send_chat_action(chat_id=chat_id, action="typing")
    try:
        tg_file = await tg_obj.get_file()
        raw = bytes(await tg_file.download_as_bytearray())
    except Exception as e:
        log.exception("Не удалось скачать голосовое")
        if not quiet:
            await update.message.reply_text(f"⚠️ Не удалось загрузить голосовое: {e}")
        return
    if voice is not None:
        filename, mime = "voice.ogg", "audio/ogg"
    else:
        filename = audio.file_name or "audio.mp3"
        mime = audio.mime_type or "audio/mpeg"
    try:
        if quiet:
            # Чат склада: обращение ищем бесплатным Groq/Whisper (русский).
            text = await _transcribe_whisper(raw, filename, mime)
        else:
            text = await transcribe_audio(raw, filename, mime)
    except Exception as e:
        log.exception("Ошибка распознавания голосового")
        if not quiet:
            await update.message.reply_text(f"⚠️ Не удалось распознать голосовое: {e}")
        return
    if not text:
        if not quiet:
            await update.message.reply_text(
                "⚠️ Не разобрал речь — попробуйте ещё раз или напишите текстом.")
        return
    if quiet:
        # В чате склада бот слушает только голосовые, начинающиеся с
        # обращения «Джарвис» — остальные разговоры игнорирует молча.
        rest = _strip_wake_word(text)
        if rest is None:
            return
        if ELEVENLABS_API_KEY:
            # К боту обратились явно — можно потратить платный ElevenLabs,
            # чтобы правильно разобрать кыргызскую или смешанную речь.
            try:
                text2 = await _transcribe_elevenlabs(raw, filename, mime)
                if text2:
                    rest2 = _strip_wake_word(text2)
                    rest = rest2 if rest2 is not None else text2
            except Exception:
                log.exception("ElevenLabs в чате склада не сработал — "
                              "остаёмся на распознавании Whisper")
        text = rest
        if not text:
            await update.message.reply_text(
                "🎤 Слушаю! После «Джарвис» продиктуйте операцию, например: "
                "«Джарвис, Асель приход 5000».")
            return
        await update.message.reply_text(f"🎤 Распознал: «{text}»")
    else:
        # Эхо «Распознал» — в личке всегда; в чате склада — выше, только
        # после обращения «Джарвис».
        await update.message.reply_text(f"🎤 Распознал: «{text}»")
    # Срок годности можно и продиктовать: «одиннадцать двадцать восемь»
    # распознаётся как «11.28» — этого достаточно.
    if await split_reply(update, context, text):
        return
    if await expiry_reply(update, context, text):
        return
    draft = False
    m = DRAFT_RE.match(text)
    if m:
        draft = True
        text = text[m.end():].strip()
        if not text:
            if not quiet:
                await update.message.reply_text(
                    "После слова «черновик» продиктуйте накладную.")
            return
    await process_text(update, context, actor, text, draft=draft, quiet=quiet)


def _feed_chat_actor(update):
    """Сотрудник в чате-ленте склада: обрабатываем его сообщения как операции.

    Возвращает строку users или None (чужой чат / не сотрудник) — без ответов,
    чтобы бот не встревал в разговоры."""
    if not db.warehouses_of_feed(update.effective_chat.id):
        return None
    user = update.effective_user
    if user is None:
        return None
    row = db.get_user(user.id)
    if row is None or not row["active"]:
        return None
    return row


# Обращение «Джарвис» в начале сообщения в чате склада: голосовые без него
# игнорируются, с ним — обрабатываются как явная команда боту (просьба
# владельца 21.07.2026). Распознавание может исказить имя, поэтому кроме
# точных вариантов допускаем нечёткое совпадение первого слова.
_WAKE_WORDS = ("джарвис", "жарвис", "jarvis")
_WAKE_RE = re.compile(
    r"^\W*(джарвис|жарвис|джервис|жервис|джарбис|jarvis|jarvis'?s)\b[\s,.!:—–-]*",
    re.IGNORECASE)
_FIRST_WORD_RE = re.compile(r"^\W*([а-яёa-z]+)[\s,.!:—–-]*", re.IGNORECASE)


def _strip_wake_word(text: str):
    """«Джарвис, Асель приход 5000» -> «Асель приход 5000»; None — обращения нет."""
    m = _WAKE_RE.match(text)
    if m is None:
        m = _FIRST_WORD_RE.match(text)
        if m is None:
            return None
        w = m.group(1).lower()
        # Нечёткое совпадение — только для слов, начинающихся как «Джарвис»
        # (дж/ж/j): порог 0.7 без этого ловил «барис», «завис», «давис»
        # (аудит 27.07.2026).
        if not w.startswith(("дж", "ж", "j")):
            return None
        if max(difflib.SequenceMatcher(None, w, wk).ratio()
               for wk in _WAKE_WORDS) < 0.7:
            return None
    return text[m.end():].strip()


# Слова-приметы операций: если ни одной приметы нет, сообщение в чате склада
# в ИИ не отправляется (экономия API — болтовня до Claude не доходит).
# «Сильные» слова срабатывают сами по себе; «слабые» — только вместе с
# цифрами (аудит 27.07.2026: «Долго ждать» ловилось на «долг», «Телефон
# разрядился» — на «телефон»).
OP_STRONG = ("приход", "наклад", "черновик", "возврат", "перемещ",
             "инвентариз", "сдал", "сдаю", "обещал", "обеща", "спеццен",
             "спиши", "списан", "списать", "просрочк", "утилиз")
OP_WEAK = ("оплат", "заплат", "минимал", "минимум", "телефон", "добавь",
           "долг")


def _looks_like_operation(text: str) -> bool:
    """Бесплатная проверка «похоже на операцию» для чатов складов."""
    t = text.lower()
    has_digit = any(ch.isdigit() for ch in t)
    if any(k in t for k in OP_STRONG):
        return True
    if not has_digit:
        return False
    if any(k in t for k in OP_WEAK):
        return True
    # Товар из прайса + числа — похоже на накладную/оплату. Короткие
    # приметы («топ», «ивер») — только целым словом, иначе ловится «стоп»,
    # «универ» и т.п.
    words = set(re.findall(r"[а-яёa-z]+", t))
    for p in prices.PRICE_LIST_DATA:
        w = p["name"].split()[0].split("-")[0].lower()
        if w == "топ":
            continue   # «топ 5 клиентов» — не ТОП-СУПЕРВИТ (ревизия 06.09.2026)
        if (w in t if len(w) >= 5 else w in words):
            return True
    for name in known_clients_cached(300):
        w = name.split()[0].lower()
        if len(w) >= 3 and w in words:
            return True
    return False



def _forwarded_from_bot(message, context) -> bool:
    """Пересланное сообщение самого бота («✅ Инкассация … принято
    (операция №684)») — не операция: 14.09.2026 владелец переслал ответ
    бота в чат склада, бот принял его за сообщение сотрудника и ответил
    «Принято, зафиксировано» (лишний запрос к ИИ, могла бы выйти и
    вторая карточка). Проверяем автора пересылки (id бота / имя при
    скрытом профиле) и, на всякий случай, приметы своих ответов в тексте."""
    fwd_user = getattr(message, "forward_from", None)
    fwd_name = getattr(message, "forward_sender_name", None)
    try:
        bot_id = context.bot.id
    except Exception:
        bot_id = None
    if fwd_user is not None and bot_id and getattr(fwd_user, "id", None) == bot_id:
        return True
    if fwd_user is not None and getattr(fwd_user, "is_bot", False):
        return True
    if fwd_name and "ПОМОЩНИК" in str(fwd_name).upper():
        return True                       # «ВЕТОП - помощник» при скрытом профиле
    forwarded = bool(fwd_user or fwd_name or getattr(message, "forward_date", None))
    text = str(getattr(message, "text", "") or "")
    return forwarded and bool(re.search(r"\(операция №\d+\)|✅ Накладная №\d+ проведена",
                                        text))


async def _code_formatted_command(update, context) -> bool:
    """«/log Бишкек списания», присланное моноширинным текстом, — выполнить
    как команду. В группе — только если команда наша (как CommandHandler)."""
    text = (update.message.text or "").strip()
    if not text.startswith("/"):
        return False
    parts = text.split()
    cmd, _, target = parts[0][1:].partition("@")
    cmd = cmd.lower()
    if target and target.lower() != (getattr(context.bot, "username", "") or "").lower():
        return False
    cb = COMMAND_CALLBACKS.get(cmd)
    if cb is None:
        return False
    try:
        context.args = parts[1:]
    except AttributeError:
        pass
    await cb(update, context)
    return True


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None or not update.message.text:
        return
    if _forwarded_from_bot(update.message, context):
        return
    # Команда, присланная «кодом» (скопирована из чата Claude моноширинным
    # текстом): Telegram помечает её как code, а не bot_command, и
    # CommandHandler её не видит — текст уходил в ИИ, который отвечал
    # «это команда для бота, отправьте напрямую» (04.10.2026, скриншот
    # владельца с /log Бишкек списания). Разбираем сами.
    if await _code_formatted_command(update, context):
        return
    # Ответ на вопрос о сроке годности ловим до всех фильтров: голое
    # «11.2028» в чате склада на операцию не похоже и иначе потерялось бы.
    if await split_reply(update, context, update.message.text.strip()):
        return
    if await expiry_reply(update, context, update.message.text.strip()):
        return
    # Число сразу после скана QR («15», «2 к») — количество последнего
    # отсканированного товара, список сканов не сбрасывается (08.10.2026).
    if await qr_qty_reply(update, update.message.text.strip()):
        return
    quiet = False
    if update.effective_chat.type != "private":
        # В группах работаем только в чатах-лентах складов и только с
        # сотрудниками; отвечаем только на операции (просьба владельца
        # 21.07.2026: «Асан приход 5000» можно писать прямо в чат склада).
        actor = _feed_chat_actor(update)
        if actor is None:
            return
        # «Заказ: …» / «Заявка: …» — сборочный лист для склада, бот молчит
        # всегда (вариант 3А, 15.08.2026).
        if ORDER_RE.match(update.message.text):
            return
        # «Джарвис, …» — явное обращение, обрабатываем без фильтра примет.
        rest = _strip_wake_word(update.message.text)
        if rest is None and not _looks_like_operation(update.message.text):
            return
        if (rest is None and not is_admin(actor)
                and not MONEY_WORDS_RE.search(update.message.text)
                and _mentions_admin_client(update.message.text)):
            # Клиент админа в сообщении сотрудника без денежных слов —
            # это заказ на сборку, накладную такому клиенту выписывает
            # только админ. Полная тишина, ни копейки на ИИ (вариант 3А).
            return
        quiet = True
    else:
        actor = await get_actor(update)
        if actor is None:
            return
    text = update.message.text.strip()
    if quiet and rest is not None:
        text = rest
        if not text:
            await update.message.reply_text(
                "Слушаю! После «Джарвис» напишите операцию, например: "
                "«Джарвис, Асель приход 5000».")
            return
    # «приход [Склад]» сразу после сканов QR — приход извне по списку
    # сканов, без ИИ (09.10.2026).
    if not quiet and await qr_arrival_reply(update, context, actor, text):
        return
    # «сертификат …» текстом в личке — не для ИИ: либо подпись к только что
    # присланному файлу (владелец шлёт файл и подпись отдельно, 08.08.2026),
    # либо подсказка про /cert. Бесплатно и без фантазий ИИ.
    # «описание Альтопен: …» — описание для публичной карточки QR (админ,
    # личка; 30.09.2026), тоже без ИИ.
    if not quiet and await desc_text_reply(update, actor, text):
        return
    if not quiet and await alias_del_reply(update, actor, text):
        return
    # «накладная №1231 отгружена 13.10» — дата отгрузки готовой накладной
    if not quiet and await ship_date_reply(update, actor, text):
        return
    if not quiet and await fix_expiry_batch_reply(update, actor, text):
        return
    if not quiet and CERT_CAPTION_RE.match(text) and len(text.split()) <= 25:
        if await cert_text_reply(update, actor, text):
            return
    # Вопрос по применению препарата — ответ ИИ по тексту инструкции (02.12.2026).
    if await instr_question_reply(update, context, actor, text, quiet=quiet):
        return
    draft = False
    m = DRAFT_RE.match(text)
    if m:
        draft = True
        text = text[m.end():].strip()
        if not text:
            if not quiet:
                await update.message.reply_text(
                    "После слова «черновик» напишите накладную.\n"
                    "Пример: черновик: Асан, Албенивер 200мл 1к")
            return
    await process_text(update, context, actor, text, draft=draft, quiet=quiet)


# ---------- Команды ----------

# QR-код на этикетке/коробке (заказ Shimu TQ20260924C, 30.09.2026): в коде
# ссылка t.me/vetop_helper_bot?start=<№ товара>-<серия>[-K]. Скан открывает
# бота с параметром — показываем товар, серию, остатки и подставляем товар в
# диалог, чтобы дальше хватило «Асан 2 к». Хвост «-K» — QR на БОЛЬШОЙ
# КОРОБКЕ (снаружи, не вскрывая): в диалог подставляется целая коробка
# (box прайса), несколько сканов подряд копятся в один список.
QR_START_RE = re.compile(
    r"^p?(\d{1,4})(?:[-_]([A-Za-z0-9]{1,20}?))?(?:[-_]([kK]))?$")
QR_SCAN_MARK = "[Отсканировано по QR:"
# Накопленные сканы по чату: {chat_id: {"items": [{pid, lot, boxes}],
# "hist_len": длина истории на момент последнего скана}} — новый скан
# добавляется к списку, только если человек ничего не писал между сканами.
QR_SCANS: dict = {}
QR_SCAN_TTL = 30 * 60      # сканы копятся только в пределах получаса


def qr_parse_start(arg: str):
    """(product_id, lot|None, box: bool) из параметра /start; None — не QR."""
    m = QR_START_RE.match(arg or "")
    if not m:
        return None
    pid, lot, k = int(m.group(1)), m.group(2), m.group(3)
    if lot and not k and lot.upper() == "K":      # «76-K»: коробка без серии
        lot, k = None, "K"
    return pid, lot, bool(k)


def qr_deeplink(product_id: int, lot: str | None = None,
                bot_name: str = "vetop_helper_bot", box: bool = False) -> str:
    """Ссылка для QR: товар + (необязательно) серия; box=True — QR коробки."""
    tail = f"{product_id}-{lot}" if lot else str(product_id)
    if box:
        tail += "-K"
    return f"https://t.me/{bot_name}?start={tail}"


def _qr_item_text(it: dict) -> str:
    p = prices.BY_ID.get(it["pid"])
    title = f"{prices._base_name(p['name']).upper()} {p['volume']}" if p else f"№{it['pid']}"
    t = title + (f", серия {it['lot']}" if it.get("lot") else "")
    boxes = int(it.get("boxes") or 0)
    pieces = int(it.get("pieces") or 0)
    if not boxes and not pieces:
        return t
    try:
        box = int(p["box"]) if p else 0
    except (TypeError, ValueError, KeyError):
        box = 0
    if box <= 1:                         # вместимость коробки не задана — всё штуками
        return t + f" — {boxes + pieces} шт"
    total = boxes * box + pieces
    if boxes and pieces:
        return t + f" — {boxes} к + {pieces} шт ({total} шт)"
    if boxes:
        return t + f" — {boxes} к ({total} шт)"
    return t + f" — {pieces} шт"


def qr_item_qty(it: dict) -> int:
    """Сколько штук даёт накопленный скан (коробки × вместимость + флаконы)."""
    p = prices.BY_ID.get(it["pid"])
    try:
        box = int(p["box"]) if p else 0
    except (TypeError, ValueError, KeyError):
        box = 0
    boxes, pieces = int(it.get("boxes") or 0), int(it.get("pieces") or 0)
    return boxes * (box if box > 1 else 1) + pieces


def _qr_scan_state(chat_id: int) -> dict | None:
    """Живой накопленный список сканов чата: человек ничего не писал после
    последнего скана (длина истории та же), история начинается с метки
    скана и прошло меньше QR_SCAN_TTL. Иначе None."""
    st = QR_SCANS.get(chat_id)
    hist = chat_histories.get(chat_id) or []
    if not st or not st.get("items") or st.get("hist_len") != len(hist) \
            or not hist or QR_SCAN_MARK not in str(hist[0].get("content") or "") \
            or time.time() - float(st.get("ts") or 0) > QR_SCAN_TTL:
        return None
    return st


def _qr_reseed(chat_id: int, st: dict) -> None:
    """Переписать след сканов в истории диалога и запомнить её длину."""
    items = st["items"]
    seed_user = QR_SCAN_MARK + " " + "; ".join(_qr_item_text(it) for it in items) + "]"
    seed_bot = ("Отсканировано. Напишите клиента — выпишу накладную на весь "
                "отсканированный список (каждый скан флакона = 1 шт, скан "
                "коробки = целая коробка); либо клиента и другое количество.")
    chat_histories[chat_id] = [{"role": "user", "content": seed_user},
                               {"role": "assistant", "content": seed_bot}]
    st["ts"] = time.time()
    st["hist_len"] = len(chat_histories[chat_id])
    QR_SCANS[chat_id] = st


# Голое количество сразу после скана: «15», «15 шт», «2 к», «2 кор», «3 пач»
# — количество ПОСЛЕДНЕГО отсканированного товара (просьба владельца
# 08.10.2026: «не сканировать же каждый флакон по одному»).
QR_QTY_RE = re.compile(
    r"^\s*(\d{1,4})\s*(шт\w*|к|кор\w*|пач\w*|уп\w*)?\.?\s*$", re.IGNORECASE)


def qr_set_last_qty(chat_id: int, text: str):
    """Если список сканов живой и текст — голое количество, записать его
    последнему отсканированному товару. Возвращает (item, описание) или None."""
    m = QR_QTY_RE.match(text or "")
    if not m:
        return None
    st = _qr_scan_state(chat_id)
    if st is None:
        return None
    n = int(m.group(1))
    if n <= 0:
        return None
    unit = (m.group(2) or "").lower()
    it = st["items"][-1]
    p = prices.BY_ID.get(it["pid"])
    try:
        box = int(p["box"]) if p else 0
    except (TypeError, ValueError, KeyError):
        box = 0
    if unit.startswith("к") and box > 1:
        it["boxes"], it["pieces"] = n, 0
        how = f"{n} к ({n * box} шт)"
    elif unit.startswith(("пач", "уп")) and (prices.pack_size(it["pid"]) or 0) > 1:
        it["boxes"], it["pieces"] = 0, n * prices.pack_size(it["pid"])
        how = f"{n} пач ({it['pieces']} шт)"
    else:
        it["boxes"], it["pieces"] = 0, n
        how = f"{n} шт"
    _qr_reseed(chat_id, st)
    return it, how


async def qr_qty_reply(update: Update, text: str) -> bool:
    """Личка: число после скана = количество последнего товара в списке.
    Ловится ДО ИИ, список сканов не сбрасывается."""
    if update.effective_chat is None or update.effective_chat.type != "private":
        return False
    chat_id = update.effective_chat.id
    res = qr_set_last_qty(chat_id, text)
    if res is None:
        return False
    it, how = res
    st = QR_SCANS[chat_id]
    total = sum(qr_item_qty(x) for x in st["items"])
    lines = [f"✏️ {esc(_qr_item_text({**it, 'boxes': 0, 'pieces': 0}))} — <b>{esc(how)}</b>", "",
             f"🧾 <b>Отсканировано</b> (всего {fmt_num(total)} шт):"]
    for x in st["items"]:
        lines.append("• " + esc(_qr_item_text(x)))
    lines += ["", "Сканируйте дальше или напишите клиента — выпишу накладную "
                  "на весь список."]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    return True


# «приход» / «приход Кара-Балта» сразу после сканов QR — ПРИХОД ИЗВНЕ на
# склад по отсканированному списку (коробка за коробкой при приёмке
# контейнера, «делай» владельца 09.10.2026). Серия → срок по справочнику.
QR_ARRIVAL_RE = re.compile(
    r"^\s*приход(?:\s+товара)?(?:\s+на)?(?:\s+склад)?(?:\s+(.+?))?\s*[.!]?\s*$",
    re.IGNORECASE)


async def qr_arrival_reply(update: Update, context, actor, text: str) -> bool:
    """Личка: «приход [Склад]» при живом списке сканов — карточка прихода
    извне на весь список (права и вопросы о сроке — как у обычного
    прихода, в start_transfer). Список сканов после этого закрывается."""
    if update.effective_chat is None or update.effective_chat.type != "private":
        return False
    m = QR_ARRIVAL_RE.match(text or "")
    if not m:
        return False
    chat_id = update.effective_chat.id
    st = _qr_scan_state(chat_id)
    if st is None:
        return False
    wh_name = (m.group(1) or "").strip()
    if wh_name:
        # Хвост — только имя склада. Цифры или длинный хвост («Приход Мира
        # эже 21840», «приход 5000») — это оплата, отдаём ИИ (ревизия
        # 18.10.2026: при живом списке сканов такие сообщения глотались
        # отказом «Склад не найден», а «Приход Каракол 5000» и вовсе
        # подменялся карточкой прихода отсканированной коробки).
        if re.search(r"\d", wh_name) or len(wh_name.split()) > 2:
            return False
        wh = db.warehouse_by_name(wh_name)
        if wh is None:
            return False
    elif is_admin(actor):
        wh = db.warehouse_of(actor["id"]) or (db.all_warehouses() or [None])[0]
    else:
        ops = db.operable_warehouses(actor)
        if len(ops) != 1:
            await update.message.reply_text(
                "На какой склад приход? Напишите, например: <i>приход Кара-Балта</i>.",
                parse_mode="HTML")
            return True
        wh = ops[0]
    if wh is None:
        return False
    items = []
    for it in st["items"]:
        pr = prices.BY_ID.get(it["pid"])
        qty = qr_item_qty(it)
        if pr is None or qty <= 0:
            continue
        lot = it.get("lot") or None
        exp = db.lot_expiry(it["pid"], lot) if lot else None
        items.append({"name": pr["name"], "volume": pr["volume"], "qty": qty,
                      "box_qty": None, "price": pr["price"],
                      "expiry": exp, "lot": lot})
    if not items:
        return False
    QR_SCANS.pop(chat_id, None)          # список закрыт — новые сканы с чистого листа
    total = sum(int(it["qty"]) for it in items)
    await update.message.reply_text(
        f"📦 Приход по сканам на склад «{esc(wh['name'])}»: {len(items)} поз., "
        f"{fmt_num(total)} шт. Серии — в справочник, срок — по серии "
        f"(если серии нет, спрошу срок с упаковки).", parse_mode="HTML")
    data = {"action": "transfer", "from_warehouse": None,
            "to_warehouse": wh["name"], "items": items,
            "_src_text": text, "_last_text": text}
    await start_transfer(update, context, actor, data)
    return True


def qr_register_scan(chat_id: int, pid: int, lot: str | None, box: bool) -> list:
    """Добавить скан к накопленному списку чата (или начать новый, если
    человек что-то писал после прошлого скана). Возвращает список сканов."""
    st = _qr_scan_state(chat_id) or {"items": []}
    items = st["items"]
    # Скан КОРОБКИ = +1 коробка, скан ФЛАКОНА (этикетки) = +1 шт; флакон и
    # коробка одного товара складываются («1 к + 1 шт (81 шт)») — инцидент
    # 08.10.2026: после скана коробки отсканированные флаконы «пропадали».
    key = "boxes" if box else "pieces"
    for it in items:
        if it["pid"] == pid and (it.get("lot") or "") == (lot or ""):
            it[key] = int(it.get(key) or 0) + 1
            break
    else:
        items.append({"pid": pid, "lot": lot, "boxes": 1 if box else 0,
                      "pieces": 0 if box else 1})
    _qr_reseed(chat_id, st)
    return items


def qr_scan_text(actor, product_id: int, lot: str | None, whs,
                 box: bool = False, scanned: list | None = None) -> str | None:
    """Ответ на скан QR: товар, серия (и её срок по справочнику серий),
    остатки по доступным складам. box — QR коробки (целая коробка в
    накладную), scanned — накопленный список сканов. None — товара нет."""
    p = prices.BY_ID.get(product_id)
    if p is None:
        return None
    title = f"{prices._base_name(p['name']).upper()} {p['volume']}"
    try:
        box_n = int(p.get("box") or 0)
    except (TypeError, ValueError):
        box_n = 0
    head = "📦 QR КОРОБКИ" if box else "📷 QR ФЛАКОНА"
    lines = [f"{head}: <b>{esc(title)}</b> (№{p['id']} прайса, "
             f"{fmt_num(p['price'])} сом)"]
    if box:
        lines.append(f"📦 Целая коробка — <b>{box_n} шт</b>" if box_n > 1
                     else "⚠️ У товара в прайсе не задана вместимость коробки")
    else:
        lines.append("🔢 В список — <b>1 шт</b>")
    if lot:
        rows = db.connect().execute(
            "SELECT expiry FROM product_lots WHERE product_id=? AND lot=? "
            "ORDER BY id DESC", (product_id, lot)).fetchall()
        if rows:
            exp = rows[0]["expiry"] or "без срока"
            lines.append(f"🏷 Серия <b>{esc(lot)}</b> — срок годности <b>{esc(exp)}</b>")
        else:
            lines.append(f"🏷 Серия <b>{esc(lot)}</b> — в справочнике серий её "
                         f"ещё нет (появится после прихода поставки)")
    lines.append("")
    lines.append(where_report_text([product_id], title, whs))
    lines.append("")
    if scanned:
        total = sum(qr_item_qty(it) for it in scanned)
        lines.append(f"🧾 <b>Отсканировано</b> (всего {fmt_num(total)} шт):")
        for it in scanned:
            lines.append("• " + esc(_qr_item_text(it)))
        lines.append("")
    lines.append("Сканируйте дальше — флаконы и коробки добавятся в список "
                 "(флакон = 1 шт, коробка = целая). Количество этого товара "
                 "— числом: <i>15</i> или <i>2 к</i>. Потом напишите клиента, "
                 "например: <i>Асан</i> — выпишу накладную на всё "
                 "отсканированное; другое количество — <i>Асан 2 к</i> или "
                 "<i>Асан 10 шт, приход 5000</i>. Принимаете товар на склад — "
                 "напишите <i>приход</i> (или <i>приход Кара-Балта</i>).")
    return "\n".join(lines)


VETOP_CONTACTS = "+996 700 99 88 11, +996 700 887 666, vettop@inbox.ru"


def _expiry_passed(exp: str) -> bool:
    """Срок MM.YYYY уже прошёл (месяц окончания включительно — годен)."""
    m = re.fullmatch(r"(\d\d)\.(\d{4})", str(exp or ""))
    if not m:
        return False
    now = datetime.now(BISHKEK)
    return (int(m.group(2)), int(m.group(1))) < (now.year, now.month)


def qr_public_text(product_id: int, lot: str | None) -> str | None:
    """Публичная карточка препарата по QR — для ПОСТОРОННИХ (клиент, фермер;
    «1» владельца 30.09.2026). Тот же код, что у сотрудников: кто сканирует,
    бот узнаёт по Telegram-аккаунту. Ни остатков, ни цен, ни клиентов —
    только название, серия/срок и подлинность серии, описание (если
    задано фразой «описание X: …»), контакты. Без ИИ."""
    p = prices.BY_ID.get(product_id)
    if p is None:
        return None
    short = prices._base_name(p["name"]).upper()
    lines = ["🐄 <b>ВЕТОП — проверка препарата</b>",
             f"<b>{esc(short)} {esc(p['volume'])}</b>",
             esc(p["name"])]
    if lot:
        exp = db.lot_expiry(product_id, lot)
        if exp:
            lines.append(f"🏷 Серия <b>{esc(lot)}</b> — годен до <b>{esc(exp)}</b>")
            if _expiry_passed(exp):
                lines.append("⛔ Срок годности ИСТЁК — применять нельзя")
            else:
                lines.append("✅ Серия числится в поставках ВЕТОП")
        else:
            lines.append(f"🏷 Серия <b>{esc(lot)}</b> — ⚠️ в поставках ВЕТОП не "
                         "значится. Уточните у продавца или позвоните нам.")
    info = db.product_info_get(short)
    if info:
        lines += ["", "📝 " + esc(info)]
    certs = db.certs_of(short)
    if certs:
        lines += ["", "📄 Сертификат соответствия — файлом ниже"]
    if instruction_for(short):
        lines += ["📘 Инструкция по применению — файлом ниже"]
    lines += ["", f"📞 ОсОО «ВЕТОП»: {VETOP_CONTACTS}",
              "Оптовые поставки ветеринарных препаратов, Кыргызстан"]
    return "\n".join(lines)


async def _send_public_certs(update, short: str):
    certs = db.certs_of(short)
    for c in _cert_default(certs) if certs else []:
        try:
            if c["file_kind"] == "photo":
                await update.message.reply_photo(c["file_id"], caption=f"📜 Сертификат: {short}")
            else:
                await update.message.reply_document(c["file_id"], caption=f"📜 Сертификат: {short}")
        except Exception:
            log.warning("Публичный сертификат «%s» не отправился", short, exc_info=True)
    # Инструкция по применению из репозитория (02.12.2026) — следом за
    # сертификатом, без цен и остатков.
    it = instruction_for(short)
    if it:
        await _send_instruction_file(update.message, it, f"📘 Инструкция по применению: {short}")


# Описание препарата для публичной карточки QR (админ, личка, до ИИ):
# «описание Альтопен: текст» — задать; «описание Альтопен» — показать;
# «описание Альтопен: удалить» — убрать; «описания» — список.
DESC_RE = re.compile(r"^\s*описани[ея]\s+(?:препарата\s+)?([^:\n]+?)\s*(?::\s*(.+))?$",
                     re.IGNORECASE | re.DOTALL)


ALIAS_DEL_RE = re.compile(
    r"^(?:удали(?:ть)?|убери|убрать|сними|снять)\s+псевдоним\s+(.+?)\s*$",
    re.IGNORECASE | re.DOTALL)


async def alias_del_reply(update, actor, text: str) -> bool:
    """«удали псевдоним Жумакеев Шайлообек» (админ, личка, без ИИ; 07.11.2026):
    псевдоним ищется точно (без учёта регистра) по видимым складам. Нужно,
    когда старое имя переименованного двойника мешает занять его другому
    клиенту. True — сообщение обработано."""
    m = ALIAS_DEL_RE.match((text or "").strip())
    if not m or not is_admin(actor) or update.effective_chat.type != "private":
        return False
    alias = m.group(1).strip(" «»\"'.")
    whs = [w["id"] for w in db.visible_warehouses(actor)]
    gone = db.delete_client_alias(whs, alias)
    if not gone:
        await update.message.reply_text(
            f"Псевдонима «{esc(alias)}» ни у кого нет. Псевдонимы клиента видны "
            f"в карточке: /client Имя.", parse_mode="HTML")
        return True
    _KNOWN_CLIENTS_CACHE["ts"] = 0.0
    await update.message.reply_text(
        "✅ Псевдоним удалён: " + "; ".join(
            f"«{esc(alias)}» у клиента «{esc(n)}» ({esc(w)})" for _, n, w in gone)
        + ". Вернуть: «Имя — он же Псевдоним».", parse_mode="HTML")
    return True


async def desc_text_reply(update, actor, text: str) -> bool:
    if not is_admin(actor) or update.effective_chat.type != "private":
        return False
    if re.fullmatch(r"\s*описания\s*", text, re.IGNORECASE):
        names = db.product_info_names()
        await update.message.reply_text(
            "📝 Описания заданы: " + ", ".join(names) if names
            else "📝 Описаний пока нет. Задать: «описание Альтопен: текст».")
        return True
    m = DESC_RE.match(text)
    if not m:
        return False
    name, body = m.group(1), (m.group(2) or "").strip()
    short, cands = _cert_product_match(name)
    if short is None and not body:
        # «описание товара хорошее, Асан приход 5000» — обычная речь, не
        # команда: отдаём ИИ (ревизия 18.10.2026). Отказ — только при
        # явном «описание X: текст».
        return False
    if short is None:
        await update.message.reply_text(
            "❓ Не узнал препарат «" + esc(name) + "»"
            + (" — возможно: " + ", ".join(cands) if cands else "") + ".",
            parse_mode="HTML")
        return True
    if not body:
        cur = db.product_info_get(short)
        await update.message.reply_text(
            f"📝 {short}: {cur}" if cur else
            f"📝 У «{short}» описания нет. Задать: «описание {short}: текст».")
        return True
    if body.lower().strip(" .") in ("удалить", "удали", "убрать", "нет"):
        ok = db.product_info_del(short)
        await update.message.reply_text(
            f"🗑 Описание «{short}» удалено." if ok else f"У «{short}» описания и не было.")
        return True
    db.product_info_set(short, body[:1500])
    pid = next((p["id"] for p in prices.PRICE_LIST_DATA
                if prices._base_name(p["name"]).upper() == short.upper()), None)
    await update.message.reply_text(
        f"✅ Описание «{short}» сохранено — его увидит любой, кто отсканирует QR "
        f"этого препарата." + (f" Посмотреть карточку глазами клиента: /public {pid}"
                               if pid else ""))
    return True


async def public_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/public <№товара>[-серия] — показать админу публичную карточку QR
    (то, что видит посторонний), чтобы проверить описание."""
    actor = await get_actor(update)
    if actor is None or not is_admin(actor):
        return
    arg = (context.args or [""])[0].strip()
    qr = qr_parse_start(arg) if arg else None
    if not qr:
        await update.message.reply_text("Пример: /public 76-20261107C или /public 76")
        return
    text = qr_public_text(qr[0], qr[1])
    if text is None:
        await update.message.reply_text(f"Товара №{qr[0]} нет в прайсе.")
        return
    await update.message.reply_text("👁 Так карточку видит посторонний:\n\n" + text,
                                    parse_mode="HTML")
    await _send_public_certs(update, prices._base_name(prices.BY_ID[qr[0]]["name"]).upper())


async def scans_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/scans [дней] — кто и что сканировал по QR (админ)."""
    actor = await get_actor(update)
    if actor is None or not is_admin(actor):
        return
    if not await _require_private(update):
        return
    days = 30
    for a in (context.args or []):
        if a.isdigit():
            days = max(1, min(365, int(a)))
    st = db.qr_scan_stats(days)
    if not st["total"]:
        await update.message.reply_text(f"📷 За {days} дн. QR никто не сканировал.")
        return
    lines = [f"📷 <b>Сканирования QR за {days} дн.</b>",
             f"Всего: <b>{st['total']}</b> · посторонних (клиенты/фермеры): "
             f"<b>{st['outsiders']}</b> ({st['uniq_out']} чел.) · "
             f"сотрудников: {st['uniq_staff']} чел.", "", "<b>По препаратам:</b>"]
    for r in st["by_product"][:25]:
        p = prices.BY_ID.get(r["product_id"])
        nm = (f"{prices._base_name(p['name']).upper()} {p['volume']}" if p
              else f"№{r['product_id']}")
        lines.append(f"• {esc(nm)} — {r['n']} (посторонних {r['outsiders'] or 0}, "
                     f"коробок {r['boxes'] or 0})")
    if st["by_lot"]:
        lines += ["", "<b>По сериям:</b>"]
        for r in st["by_lot"][:15]:
            p = prices.BY_ID.get(r["product_id"])
            nm = prices._base_name(p["name"]).upper() if p else f"№{r['product_id']}"
            lines.append(f"• {esc(nm)} {esc(r['lot'])} — {r['n']} "
                         f"(посторонних {r['outsiders'] or 0})")
    if st["by_day"]:
        lines += ["", "<b>По дням:</b>"]
        for r in st["by_day"]:
            d = r["d"][8:10] + "." + r["d"][5:7]
            lines.append(f"• {d}: {r['n']} (посторонних {r['outsiders'] or 0})")
    await send_long(update.message, "\n".join(lines))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    arg = (context.args or [""])[0].strip()
    qr = qr_parse_start(arg) if arg else None
    if actor is None:
        # Посторонний по QR с этикетки — публичная карточка препарата
        # (единственное, что бот говорит незнакомцу; остальное — тишина).
        if qr and update.effective_chat is not None \
                and update.effective_chat.type == "private":
            pid, lot, box = qr
            text = qr_public_text(pid, lot)
            if text is None:
                return
            db.qr_scan_log(pid, lot, box, update.effective_user.id, False,
                           update.effective_chat.id)
            await update.message.reply_text(text, parse_mode="HTML")
            await _send_public_certs(update, prices._base_name(prices.BY_ID[pid]["name"]).upper())
        return
    if qr:
        if update.effective_chat is None or update.effective_chat.type != "private":
            # QR — только в личке (ревизия 18.10.2026): в группе остатки
            # всех видимых складов ушли бы в общий чат, а след сканов
            # подменил бы историю чата.
            return
        pid, lot, box = qr
        chat_id = update.effective_chat.id
        if pid not in prices.BY_ID:
            chat_histories[chat_id] = []
            await update.message.reply_text(
                f"⚠️ QR ссылается на товар №{pid}, которого нет в прайсе.")
            return
        db.qr_scan_log(pid, lot, box, actor["id"], True, chat_id)
        whs = [w for w in db.visible_warehouses(actor) if not is_training_wh(w)] \
            or db.visible_warehouses(actor)
        # След в истории диалога: следующая реплика «Асан» — про эти товары
        scanned = qr_register_scan(chat_id, pid, lot, box)
        text = qr_scan_text(actor, pid, lot, whs, box=box, scanned=scanned)
        await update.message.reply_text(text, parse_mode="HTML")
        return
    chat_histories[update.effective_chat.id] = []
    QR_SCANS.pop(update.effective_chat.id, None)
    own = db.warehouse_of(actor["id"])
    lines = [
        "👋 Привет! Я бот компании <b>ВЕТОП</b> 🐄💊",
        f"Ваш склад: <b>{esc(own['name']) if own else '—'}</b>",
        "",
    ]
    if not is_admin(actor) and not any(
            w["full_mode"] for w in db.operable_warehouses(actor)):
        lines += [
            "⏳ <b>Ваш склад пока на черновиках</b> — накладные выдаются черновиками.",
            "Просто напишите как обычно:",
            "<i>Асан, Албенивер 200мл 1к, долг 31470</i>",
            "Придёт PDF-накладная для клиента, база не меняется.",
            "Слово «черновик» писать не нужно (но можно).",
            "Ещё можно спрашивать цены: <i>сколько стоит Альтопен 1л?</i> и /price",
            "",
            "Остальные функции откроются после настройки базы:",
        ]
    lines += [
        "📋 <b>Накладная</b> — просто напишите:",
        "<i>Асан, Албенивер 200мл 1к, Дексатоп 50мл 5 шт</i>",
        "С другого склада: <i>со склада Ош: Асан, ...</i>",
        "📝 <b>Черновик</b> (без проведения): <i>черновик: Асан, ...</i>",
        "📷 <b>Фото списка</b> — сфотографируйте рукописный список, бот сам разберёт "
        "(в подписи можно указать клиента и «черновик»)",
        "🎤 <b>Голосовое</b> — продиктуйте накладную или вопрос, бот распознает речь "
        "(можно начать со слова «черновик»)",
        "💵 <b>Оплата</b>: <i>Асан приход 5000</i>",
        "",
        "📌 <b>Команды:</b>",
        "/stock — остатки склада",
        "/stockprice — остатки с ценами и суммой по прайсу",
        "/debts — долги клиентов",
        "/report — отчёт (можно: /report неделя, /report Бишкек месяц)",
        "/olddebts — кто давно не платил (можно: /olddebts 45)",
        "/deadstock — залежавшийся товар · /forecast — что скоро закончится "
        "(и чего уже нет; админу — каждый понедельник автоматически)",
        "/client Имя — карточка клиента (долг, история)",
        "/bought Имя — какие препараты покупал клиент (штук, цена, когда)",
        "/sales Препарат — история продаж препарата (можно: /sales Дексатоп 50мл Мустанг)",
        "/act Имя — акт сверки в PDF",
        "/price — прайс-лист",
        "/pricepdf — красивый PDF-прайс для отправки клиентам",
        "/cert Название — сертификат соответствия препарата (для клиентов)",
        "/instr Название — инструкция по применению (PDF); вопрос словами: "
        "«сколько Дексатопа корове 400 кг?» — ответ по инструкции",
        "/log — журнал последних операций PDF-файлом (/log 50 — больше)",
        "/undo — отменить свою последнюю операцию (в течение часа)",
        "➕ <b>Дополнить накладную</b>: <i>добавь в последнюю накладную Мустанга: "
        "Дексатоп 50мл 5 шт</i>",
        "/clear — очистить историю разговора",
    ]
    lines += [
        "",
        "📦 <b>Перемещение товара</b> (заявка, подтверждает админ):",
        "<i>с Бишкека на Каракол: Альтопен 100мл 2к</i>",
        "📋 <b>Инвентаризация</b> (корректировку подтверждает админ):",
        "<i>инвентаризация: Альтопен 100мл 18, Дексатоп 50мл 9</i>",
        "🔙 <b>Возврат товара</b> (подтверждает админ):",
        "<i>возврат от Асана: Альтопен 100мл 5 шт</i>",
        "🗑 <b>Списание</b> — порча, бой, просрочка (подтверждает админ):",
        "<i>спиши Альтопен 100мл 5 шт — просрочка</i>",
        "📅 При перемещении и списании бот спросит срок годности, если он "
        "у товара не записан — посмотрите на упаковку и напишите его "
        "(например <i>11.2028</i>).",
        "💰 <b>Сдать выручку</b>: <i>сдал 50000</i> · /cash — ваша касса",
        "📞 <b>Телефон клиента</b>: <i>телефон Асана: 0700 12 34 56</i>",
        "📅 <b>Обещание оплаты</b>: <i>Асан обещал 50000 в пятницу</i> — утром "
        "напомню · /promises — список (заплатил: <i>Асан выполнил обещание</i>)",
    ]
    if can_transfer(actor):
        lines += [
            "📦 <b>Приход товара извне</b>: <i>Беке: Альтопен 100мл 2к</i> "
            "или <i>на склад Манас: ...</i>",
        ]
    if is_admin(actor):
        lines += [
            "",
            "👑 <b>Админ:</b>",
            "<i>проведи за Данияра: Валя приход 1490</i> — операция от имени "
            "сотрудника (деньги в его кассу)",
            "/users — сотрудники и склады",
            "/warehouses — склады, сотрудники, ленты",
            "/add ID Имя — добавить сотрудника",
            "/remove ID — убрать сотрудника",
            "/setwh Имя Склад — назначить сотруднику склад",
            "/grant Имя | /ungrant Имя — право прихода товара",
            "/access Имя Склад | /noaccess Имя Склад — доступ к складу",
            "/whadd Имя | /whname Старое Новое — создать/переименовать склад",
            "/feed Склад... (в групповом чате) — подключить ленту операций",
            "/backup — прислать копию базы сейчас (и так каждый день в 03:00)",
            "/export — Excel: операции, долги, остатки, кассы "
            "(можно: /export неделя, /export все)",
            "/api — расходы на ИИ и остаток на счёте (задать: /apibalance 50)",
            "/drafts — черновики за сегодня по сотрудникам "
            "(сводка сама приходит в 19:00)",
            "/minstock — пороги «заканчивается товар» "
            "(задать: «минимум для Каракола: Альтопен 100мл 20 шт»)",
            "Спеццены: «цена для Асана: Альтопен 100мл 85» (убрать: цена 0)",
            "Общий прайс: «новая цена Альтопен 100мл 95» · /pricelog — история",
            "/abc — АВС-анализ: топ товаров и клиентов (можно: /abc неделя)",
            "/order — заявка поставщику: что и сколько заказать на 90 дней "
            "(можно: /order 120, /order Бишкек 60)",
            "Справочник клиентов: «добавь клиентов на Каракол: Асан, Болот...» "
            "(можно голосом или фото списка; с долгами: «Асан — 31470»)",
            "/fullmode — какие склады в полном учёте (включить: /fullmode Каракол)",
            "/expiry Склад — сроки годности товара (добавьте слово «прайс» — "
            "в порядке прайса: /expiry Бишкек прайс)",
            "/undo N — отменить любую операцию",
        ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    chat_histories[update.effective_chat.id] = []
    await update.message.reply_text("История очищена ✅")


async def show_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    lines = ["📋 <b>Прайс ВЕТОП</b>", ""]
    for p in prices.PRICE_LIST_DATA:
        lines.append(f"{p['id']}. {esc(p['name'])} | {esc(p['volume'])} | "
                     f"{p['box']} шт/кор | <b>{p['price']} сом</b>")
    await send_long(update.message, "\n".join(lines))


async def pricepdf_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    await context.bot.send_chat_action(chat_id=update.effective_chat.id,
                                       action="upload_document")
    pdf = generate_price_pdf([{**p, "pack": prices.pack_size(p["id"])}
                              for p in prices.PRICE_LIST_DATA])
    filename = f"прайс_ВЕТОП_{datetime.now(BISHKEK).strftime('%d%m%Y')}.pdf"
    await update.message.reply_document(
        document=InputFile(pdf, filename=filename),
        caption="📋 Прайс-лист ВЕТОП — можно переслать клиенту")


async def _stock_report(update, context, actor, whs, with_prices=False):
    """Собирает и шлёт PDF остатков по списку складов.

    Весь прайс по порядку: нулевые остатки тоже видны (прочерком)."""
    sections, summary = [], []
    for wh in whs:
        smap = db.stock_map(wh["id"])
        rows, total_qty, total_sum, in_stock = [], 0, 0.0, 0
        for p in prices.PRICE_LIST_DATA:
            qty = smap.get(p["id"], 0)
            if with_prices:
                sub = qty * p["price"]
                total_sum += sub
                rows.append([p["id"], p["name"], p["volume"],
                             f"{qty} шт" if qty else "—",
                             fmt_num(p["price"]),
                             fmt_num(sub) if qty else "—"])
            else:
                # Колонка «Коробок» (просьба владельца 18.08.2026): целые
                # коробки по вместимости прайса + остаток россыпью.
                if qty > 0 and p.get("box"):
                    b, _l, _t, _pl, pk = box_breakdown(
                        [{"product_id": p["id"], "qty": qty}])
                    rest = qty - b * p["box"] - pk * (prices.pack_size(p["id"]) or 0)
                    cells = ([f"{b} кор"] if b else []) + ([f"{pk} пач"] if pk else [])
                    if cells:
                        box_cell = " + ".join(cells) + (f" + {rest} шт" if rest else "")
                    else:
                        box_cell = "россыпь"
                else:
                    box_cell = "—"
                rows.append([p["id"], p["name"], p["volume"],
                             f"{qty} шт" if qty else "—", box_cell])
            if qty:
                total_qty += qty
                in_stock += 1
        if not in_stock:
            summary.append(f"📦 «{wh['name']}»: пусто")
            continue
        if with_prices:
            sections.append({
                "title": f"Склад «{wh['name']}»",
                "headers": ["№", "Товар", "Фасовка", "Остаток", "Цена", "Сумма"],
                "rows": rows, "widths": [10, 76, 24, 19, 17, 21],
                "footer": (f"В наличии: {in_stock} из {len(rows)} позиций прайса · "
                           f"{fmt_num(total_qty)} шт · на {money(total_sum)}"),
            })
            summary.append(f"💰 «{wh['name']}»: {fmt_num(total_qty)} шт "
                           f"на {money(total_sum)} по прайсу")
        else:
            box_total = box_note_text(
                [{"qty": smap.get(p["id"], 0), "product_id": p["id"]}
                 for p in prices.PRICE_LIST_DATA if smap.get(p["id"], 0) > 0],
                with_total=False, prefix="")
            sections.append({
                "title": f"Склад «{wh['name']}»",
                "headers": ["№", "Товар", "Фасовка", "Остаток", "Коробок"],
                "rows": rows, "widths": [10, 82, 26, 24, 28],
                "footer": (f"В наличии: {in_stock} из {len(rows)} позиций прайса · "
                           f"всего {fmt_num(total_qty)} шт"
                           + (f" · {box_total}" if box_total else "")),
            })
            summary.append(f"📦 «{wh['name']}»: в наличии {in_stock} из "
                           f"{len(rows)} поз., {fmt_num(total_qty)} шт")
    if not sections:
        await update.message.reply_text("\n".join(summary) or "Складов нет.")
        return
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    if with_prices:
        pdf = generate_report_pdf(
            "ОСТАТКИ С ЦЕНАМИ",
            f"ОсОО «ВЕТОП» · продажные цены · на {date_str}", sections)
        filename = f"остатки_цены_{date_str.replace('.', '')}.pdf"
    else:
        pdf = generate_report_pdf(
            "ОСТАТКИ СКЛАДОВ", f"ОсОО «ВЕТОП» · на {date_str}", sections)
        filename = f"остатки_{date_str.replace('.', '')}.pdf"
    await update.message.reply_document(
        document=InputFile(pdf, filename=filename), caption="\n".join(summary))


_DATE_WORD = {"вчера": -1, "сегодня": 0, "позавчера": -2}


def _parse_moment(tokens):
    """['вчера'] / ['22.07'] / ['22.07.2026', '14:30'] -> (datetime, желаемая
    подпись) или (None, None). Без времени — конец дня 23:59."""
    if not tokens:
        return None, None
    now = datetime.now(BISHKEK)
    d = None
    rest = []
    t0 = tokens[0].lower()
    if t0 in _DATE_WORD:
        d = (now + timedelta(days=_DATE_WORD[t0])).replace(
            hour=0, minute=0, second=0, microsecond=0)
        rest = tokens[1:]
    else:
        m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?", t0)
        if m:
            try:
                d = datetime(int(m.group(3) or now.year), int(m.group(2)),
                             int(m.group(1)), tzinfo=BISHKEK)
            except ValueError:
                return None, None
            rest = tokens[1:]
    if d is None:
        return None, None
    hh, mm = 23, 59
    if rest:
        m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", rest[0])
        if m and 0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59:
            hh, mm = int(m.group(1)), int(m.group(2))
    moment = d.replace(hour=hh, minute=mm, second=59)
    return moment, moment.strftime("%d.%m.%Y %H:%M")


async def stockat_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Остатки склада на дату/время в прошлом (по журналу операций)."""
    actor = await get_actor(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    usage = ("Использование: /stockat Склад Дата [Время]\n"
             "Примеры:\n"
             "/stockat Каракол вчера — конец вчерашнего дня\n"
             "/stockat Каракол 22.07 — конец дня 22.07\n"
             "/stockat Каракол 22.07 14:30 — на момент времени\n"
             "Время операций смотрите в /log")
    args = list(context.args or [])
    # Склад — все слова до первого похожего на дату
    wh_tokens = []
    while args and not (args[0].lower() in _DATE_WORD
                        or re.fullmatch(r"\d{1,2}\.\d{1,2}(\.\d{4})?", args[0])):
        wh_tokens.append(args.pop(0))
    wh_name = " ".join(wh_tokens).strip()
    moment, label = _parse_moment(args)
    if not wh_name or moment is None:
        await update.message.reply_text(usage)
        return
    wh = db.warehouse_by_name(wh_name)
    if wh is None or not db.can_view_warehouse(actor, wh["id"]):
        await update.message.reply_text(
            f"Склад «{esc(wh_name)}» не найден или нет доступа.", parse_mode="HTML")
        return
    now = datetime.now(BISHKEK)
    if moment > now:
        moment, label = now, now.strftime("%d.%m.%Y %H:%M")
    smap = db.stock_at(wh["id"], moment.isoformat(timespec="seconds"))
    rows, total_qty, in_stock = [], 0, 0
    for p in prices.PRICE_LIST_DATA:
        qty = smap.get(p["id"], 0)
        rows.append([p["id"], p["name"], p["volume"],
                     f"{qty} шт" if qty else "—"])
        if qty:
            total_qty += qty
            in_stock += 1
    pdf = generate_report_pdf(
        "ОСТАТКИ НА ДАТУ",
        f"ОсОО «ВЕТОП» · склад «{wh['name']}» · на {label}",
        [{"title": f"Склад «{wh['name']}» на {label}",
          "headers": ["№", "Товар", "Фасовка", "Остаток"],
          "rows": rows, "widths": [10, 105, 28, 24],
          "footer": (f"В наличии было: {in_stock} из {len(rows)} позиций · "
                     f"всего {fmt_num(total_qty)} шт")}])
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"остатки_{wh['name']}_"
                           f"{moment.strftime('%d%m%Y_%H%M')}.pdf"),
        caption=(f"🕰 «{wh['name']}» на {label}: {in_stock} поз., "
                 f"{fmt_num(total_qty)} шт\n"
                 "Восстановлено по журналу операций; отменённые операции "
                 "не учитываются."))


async def _stock_cmd(update, context, with_prices):
    actor = await get_actor(update)
    if actor is None:
        return
    # В чате склада — только склад этого чата, без кнопок выбора.
    whs_group, in_group = await _group_only_feed_whs(update, actor)
    if in_group:
        if whs_group:
            await _stock_report(update, context, actor, whs_group, with_prices)
        return
    arg = " ".join(context.args).strip() if context.args else ""
    if arg and arg.lower() != "all":
        wh = db.warehouse_by_name(arg)
        if wh is None or not db.can_view_warehouse(actor, wh["id"]):
            await update.message.reply_text(
                f"Склад «{esc(arg)}» не найден или нет доступа.", parse_mode="HTML")
            return
        whs = [wh]
    else:
        whs = db.visible_warehouses(actor)
        if not whs:
            await update.message.reply_text("У вас нет склада — обратитесь к администратору.")
            return
        if not arg and len(whs) > 1:
            # Несколько складов — спрашиваем кнопками, какой показать
            # (просьба владельца 21.07.2026). «Все сразу» — кнопкой или /stock all.
            payload = {"kind": "pick_stock", "user_id": actor["id"],
                       "chat_id": update.effective_chat.id,
                       "with_prices": with_prices}
            token = new_pending(payload)
            kb = [[InlineKeyboardButton(f"📦 {w['name']}",
                                        callback_data=f"ps:{token}:{w['id']}")]
                  for w in whs]
            kb.append([InlineKeyboardButton("🗂 Все склады сразу",
                                            callback_data=f"ps:{token}:all")])
            kb.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
            await update.message.reply_text("Остатки какого склада показать?",
                                            reply_markup=InlineKeyboardMarkup(kb))
            return
    await _stock_report(update, context, actor, whs, with_prices)


async def show_stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _stock_cmd(update, context, with_prices=False)


async def show_stock_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Остатки склада с продажными ценами и суммой по прайсу (/stockprice)."""
    await _stock_cmd(update, context, with_prices=True)


# Накладные отдельных складов выписывает только админ (/invadmin — решение
# владельца 14.08.2026: с Бишкека он отгружает со скидками индивидуально,
# поэтому накладная сотрудника уходит ему на подтверждение и без его
# «Провести» не проводится). Хранится в settings.
def admin_invoice_wh_ids() -> set:
    raw = db.get_setting("admin_invoice_whs")
    try:
        return {int(x) for x in json.loads(raw)} if raw else set()
    except (ValueError, TypeError):
        return set()


def _admin_invoice_required(actor_or_user, wh_id) -> bool:
    """Накладная этого пользователя по складу требует подтверждения админа."""
    return (actor_or_user is not None and not is_admin(actor_or_user)
            and wh_id in admin_invoice_wh_ids())


async def invadmin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Накладные склада — только админ: вкл/выкл/статус (админ)."""
    if await _require_admin(update) is None:
        return
    cur = admin_invoice_wh_ids()
    args = list(context.args or [])
    if not args:
        if cur:
            names = [w["name"] for w in db.all_warehouses() if w["id"] in cur]
            txt = ("🔏 Накладные выписывает только админ: " + ", ".join(names)
                   + "\n(накладная сотрудника уходит вам на подтверждение "
                     "и проводится только после вашего «Провести»)")
        else:
            txt = ("Ограничений нет — накладные выписывают все сотрудники "
                   "со своим доступом.")
        txt += "\n\nВключить: /invadmin Бишкек\nВыключить: /invadmin выкл Бишкек"
        await update.message.reply_text(txt)
        return
    off = args[0].lower() in ("выкл", "выкл.", "off", "открыть")
    name = " ".join(args[1:] if off else args).strip()
    wh = db.warehouse_by_name(name)
    if wh is None:
        await update.message.reply_text(
            f"Склад «{esc(name)}» не найден.", parse_mode="HTML")
        return
    if off:
        cur.discard(wh["id"])
        msg = (f"🔓 Накладные склада «{esc(wh['name'])}» снова выписывают "
               "сотрудники с доступом — без вашего подтверждения.")
    else:
        cur.add(wh["id"])
        msg = (f"🔏 Накладные склада «{esc(wh['name'])}» теперь выписываете "
               "только вы. Накладная сотрудника придёт вам в личку с кнопками "
               "«Провести/Отклонить» и без вашего подтверждения не проводится "
               f"(заявка ждёт {APPROVAL_TTL // 3600} ч). Дополнение и замена "
               "накладных сотрудникам тоже закрыты.")
    db.set_setting("admin_invoice_whs", json.dumps(sorted(cur)))
    await update.message.reply_text(msg, parse_mode="HTML")


# «Клиенты админа» (вариант 3А, 15.08.2026): накладные этим клиентам
# выписывает ТОЛЬКО админ. Сообщение сотрудника с таким клиентом в чате
# склада — СБОРОЧНЫЙ ЛИСТ для сборки заказа: бот молчит полностью
# (клиент присылает заказ, его пересылают в чат, склад собирает).
# Денежные операции (оплата, возврат, сдача) не ограничиваются.
ADMIN_CLIENT_MSG = "⛔ Накладные этому клиенту выписывает только админ."


def admin_only_client_ids() -> set:
    raw = db.get_setting("admin_only_clients")
    try:
        return {int(x) for x in json.loads(raw)} if raw else set()
    except (ValueError, TypeError):
        return set()


def _admin_client_name_res() -> list:
    """Регексы имён (и псевдонимов) клиентов админа — для бесплатной
    проверки сообщения чата ДО ИИ (границы слов: «Асыл» не ловит
    «Асылбек»)."""
    ids = admin_only_client_ids()
    names = []
    for cid in ids:
        c = db.client_get(cid)
        if c is None:
            continue
        names.append(c["name"])
        names.extend(db.client_aliases_list(cid))
    return [re.compile(r"(?<!\w)" + re.escape(n.lower()) + r"(?!\w)")
            for n in names if n]


# Оплаты/возвраты/сдачи по клиенту админа сотруднику разрешены — такие
# сообщения не глушим даже с именем клиента админа.
MONEY_WORDS_RE = re.compile(r"приход|оплат|сдал|сдаю|погас|возврат|верну",
                            re.IGNORECASE)
# Слово «заказ»/«заявка» в начале сообщения чата склада — сборочный лист,
# бот молчит всегда (универсальная страховка варианта 3А).
ORDER_RE = re.compile(r"^\s*(заказ|заявка)\b", re.IGNORECASE)


def _mentions_admin_client(text: str) -> bool:
    low = text.lower()
    return any(rx.search(low) for rx in _admin_client_name_res())


async def myclients_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Клиенты, которым накладные выписывает только админ (вариант 3А).

    /myclients Имя[, Имя] — добавить; /myclients выкл Имя — убрать;
    /myclients — список."""
    if await _require_admin(update) is None:
        return
    ids = admin_only_client_ids()
    args = list(context.args or [])
    if not args:
        if not ids:
            await update.message.reply_text(
                "Список пуст — накладные всем клиентам выписывают сотрудники "
                "со своим доступом.\n"
                "Добавить: /myclients Кабылбеков Тыныбек (можно несколько "
                "через запятую)\nУбрать: /myclients выкл Имя")
            return
        lines = ["🔏 Накладные этим клиентам выписываете только вы "
                 "(сообщение сотрудника с таким клиентом в чате склада — "
                 "просто список, бот молчит):"]
        for cid in sorted(ids):
            c = db.client_get(cid)
            if c is None:
                continue
            wh = db.warehouse_by_id(c["warehouse_id"])
            lines.append(f"• {c['name']} ({wh['name'] if wh else '?'})")
        lines.append("\nУбрать: /myclients выкл Имя")
        await update.message.reply_text("\n".join(lines))
        return
    off = args[0].lower() in ("выкл", "выкл.", "off", "убрать")
    names = [x.strip() for x in " ".join(args[1:] if off else args).split(",")
             if x.strip()]
    if not names:
        await update.message.reply_text("Укажите имя: /myclients выкл Иванов")
        return
    done, problems = [], []
    for name in names:
        found = {}
        for wh in db.all_warehouses():
            c = db.client_exact(wh["id"], name)
            if c is not None:
                found[c["id"]] = c
        if not found:
            cands = []
            for wh in db.all_warehouses():
                for c in db.fuzzy_clients(wh["id"], name):
                    if c["id"] not in {x["id"] for x in cands}:
                        cands.append(c)
            if len(cands) == 1:
                found = {cands[0]["id"]: cands[0]}
            elif cands:
                problems.append(f"«{name}» — уточните: "
                                + ", ".join(x["name"] for x in cands[:4]))
                continue
        if not found:
            problems.append(f"«{name}» — не найден")
            continue
        if len(found) > 1:
            problems.append(f"«{name}» — есть на нескольких складах, "
                            "напишите точное имя")
            continue
        c = next(iter(found.values()))
        if off:
            ids.discard(c["id"])
        else:
            ids.add(c["id"])
        done.append(c["name"])
    db.set_setting("admin_only_clients", json.dumps(sorted(ids)))
    msg = []
    if done:
        msg.append(("🔓 Сняты (выписывают и сотрудники): " if off
                    else "🔏 Теперь выписываете только вы: ") + ", ".join(done))
    msg.extend(problems)
    await update.message.reply_text("\n".join(msg) or "Ничего не изменено.")


# Долги отдельных складов можно скрыть от сотрудников (/hidedebts —
# просьба владельца 13.08.2026 при загрузке должников Бишкека:
# «никому, кроме меня, не показывай должников»). Хранится в settings.
HIDDEN_DEBT_MSG = "Долги этого склада пока показывает только администратор."


def hidden_debt_wh_ids() -> set:
    raw = db.get_setting("hidden_debt_whs")
    try:
        return {int(x) for x in json.loads(raw)} if raw else set()
    except (ValueError, TypeError):
        return set()


def debt_whs_for(actor, whs) -> list:
    """Склады без тех, чьи долги скрыты от сотрудников. Админ видит всё."""
    if is_admin(actor):
        return list(whs)
    hid = hidden_debt_wh_ids()
    return [w for w in whs if w["id"] not in hid]


def _debts_hidden_from(actor, wh_id: int) -> bool:
    return not is_admin(actor) and wh_id in hidden_debt_wh_ids()


def open_debt_client_ids() -> set:
    """Клиенты-исключения (/showdebt): их долги сотрудники видят даже на
    скрытом складе (просьба владельца 13.08.2026 — «чтобы Бека видел
    некоторых должников»)."""
    raw = db.get_setting("open_debt_clients")
    try:
        return {int(x) for x in json.loads(raw)} if raw else set()
    except (ValueError, TypeError):
        return set()


def debt_report_whs(actor, whs) -> list:
    """Склады для отчёта о долгах: скрытые выпадают, но остаются, если в
    них есть открытые клиенты (сотрудник увидит только их)."""
    if is_admin(actor):
        return list(whs)
    hid = hidden_debt_wh_ids()
    open_ids = open_debt_client_ids()
    out = []
    for w in whs:
        if w["id"] not in hid or any(
                c["id"] in open_ids for c in db.clients_of(w["id"])):
            out.append(w)
    return out


async def showdebt_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Открыть сотрудникам долг отдельного клиента скрытого склада (админ).

    /showdebt Иванов [, Асан] — открыть; /showdebt выкл Иванов — скрыть
    обратно; /showdebt — список открытых."""
    if await _require_admin(update) is None:
        return
    open_ids = open_debt_client_ids()
    args = list(context.args or [])
    if not args:
        if not open_ids:
            await update.message.reply_text(
                "Открытых клиентов нет.\n"
                "Открыть: /showdebt Иванов (можно несколько через запятую)\n"
                "Скрыть обратно: /showdebt выкл Иванов")
            return
        lines = ["👁 Сотрудники видят долги этих клиентов скрытых складов:"]
        for cid in sorted(open_ids):
            c = db.client_get(cid)
            if c is None:
                continue
            wh = db.warehouse_by_id(c["warehouse_id"])
            lines.append(f"• {c['name']} ({wh['name'] if wh else '?'}) — "
                         f"{money(c['debt'])}")
        lines.append("\nСкрыть обратно: /showdebt выкл Имя")
        await update.message.reply_text("\n".join(lines))
        return
    off = args[0].lower() in ("выкл", "выкл.", "off", "скрыть")
    names = [x.strip() for x in " ".join(args[1:] if off else args).split(",")
             if x.strip()]
    if not names:
        await update.message.reply_text("Укажите имя: /showdebt выкл Иванов")
        return
    done, problems = [], []
    for name in names:
        found = {}
        for wh in db.all_warehouses():
            c = db.client_exact(wh["id"], name)
            if c is not None:
                found[c["id"]] = c
        if not found:
            cands = []
            for wh in db.all_warehouses():
                for c in db.fuzzy_clients(wh["id"], name):
                    found_key = c["id"]
                    if found_key not in {x["id"] for x in cands}:
                        cands.append(c)
            if len(cands) == 1:
                found = {cands[0]["id"]: cands[0]}
            elif cands:
                problems.append(f"«{name}» — уточните: "
                                + ", ".join(x["name"] for x in cands[:4]))
                continue
        if not found:
            problems.append(f"«{name}» — не найден")
            continue
        if len(found) > 1:
            problems.append(f"«{name}» — есть на нескольких складах, "
                            "напишите точное имя")
            continue
        c = next(iter(found.values()))
        if off:
            open_ids.discard(c["id"])
        else:
            open_ids.add(c["id"])
        done.append(c["name"])
    db.set_setting("open_debt_clients", json.dumps(sorted(open_ids)))
    msg = []
    if done:
        msg.append(("🙈 Снова скрыты: " if off else "👁 Открыты сотрудникам: ")
                   + ", ".join(done))
    msg.extend(problems)
    await update.message.reply_text("\n".join(msg) or "Ничего не изменено.")


async def hidedebts_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Скрыть/открыть долги склада для сотрудников (админ)."""
    if await _require_admin(update) is None:
        return
    hid = hidden_debt_wh_ids()
    args = list(context.args or [])
    if not args:
        if hid:
            names = [w["name"] for w in db.all_warehouses() if w["id"] in hid]
            txt = ("🙈 Долги скрыты от сотрудников: " + ", ".join(names)
                   + "\n(отчёты о долгах, справочник, карточки клиентов и "
                     "понедельничные напоминания по этим складам видите "
                     "только вы)")
        else:
            txt = "Скрытых долгов нет — все склады видны сотрудникам как обычно."
        txt += "\n\nСкрыть: /hidedebts Бишкек\nОткрыть: /hidedebts выкл Бишкек"
        await update.message.reply_text(txt)
        return
    off = args[0].lower() in ("выкл", "выкл.", "off", "открыть")
    name = " ".join(args[1:] if off else args).strip()
    wh = db.warehouse_by_name(name)
    if wh is None:
        await update.message.reply_text(
            f"Склад «{esc(name)}» не найден.", parse_mode="HTML")
        return
    if off:
        hid.discard(wh["id"])
        msg = (f"👁 Долги склада «{esc(wh['name'])}» снова видны сотрудникам "
               "с доступом.")
    else:
        hid.add(wh["id"])
        msg = (f"🙈 Долги склада «{esc(wh['name'])}» теперь видите только вы: "
               "/debts, /olddebts, /clients, /client, /act и понедельничные "
               "напоминания сотрудникам их не покажут.")
    db.set_setting("hidden_debt_whs", json.dumps(sorted(hid)))
    await update.message.reply_text(msg, parse_mode="HTML")


async def show_debts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    # В чате-ленте склада показываем ТОЛЬКО склад этого чата (просьба
    # владельца 03.08.2026) — команда команды склада, чужие склады и их
    # телефоны в группу не попадают. В прочих группах — отказ (аудит 27.07).
    whs_group, in_group = await _group_only_feed_whs(update, actor)
    if in_group and not whs_group:
        return
    arg = " ".join(context.args).strip() if context.args else ""
    if in_group:
        whs = debt_report_whs(actor, whs_group)
        if not whs:
            await update.message.reply_text(HIDDEN_DEBT_MSG)
            return
    elif arg and arg.lower() != "all":
        wh = db.warehouse_by_name(arg)
        if wh is None or not db.can_view_warehouse(actor, wh["id"]):
            await update.message.reply_text(
                f"Склад «{esc(arg)}» не найден или нет доступа.", parse_mode="HTML")
            return
        if not debt_report_whs(actor, [wh]):
            await update.message.reply_text(HIDDEN_DEBT_MSG)
            return
        whs = [wh]
    else:
        whs = debt_report_whs(actor, db.visible_warehouses(actor))
        if not whs:
            await update.message.reply_text(HIDDEN_DEBT_MSG)
            return
        if not arg and len(whs) > 1:
            # Несколько складов — сначала спрашиваем кнопками (просьба
            # владельца 10.08.2026: «не отправляй сразу все долги»).
            # «Все сразу» — кнопкой или /debts all.
            payload = {"kind": "pick_debts", "user_id": actor["id"],
                       "chat_id": update.effective_chat.id}
            token = new_pending(payload)
            kb = [[InlineKeyboardButton(f"💰 {w['name']}",
                                        callback_data=f"pdbt:{token}:{w['id']}")]
                  for w in whs]
            kb.append([InlineKeyboardButton("🗂 Все склады сразу",
                                            callback_data=f"pdbt:{token}:all")])
            kb.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
            await update.message.reply_text("Долги какого склада показать?",
                                            reply_markup=InlineKeyboardMarkup(kb))
            return
    await _debts_report(update, whs, actor)


async def _debts_report(update, whs, actor=None):
    open_ids = open_debt_client_ids()
    sections, summary = [], []
    grand_total = 0
    for wh in whs:
        clients = [c for c in db.clients_of(wh["id"]) if c["debt"] != 0]
        only_open = actor is not None and _debts_hidden_from(actor, wh["id"])
        if only_open:
            # Скрытый склад: сотрудник видит только клиентов, открытых
            # админом через /showdebt
            clients = [c for c in clients if c["id"] in open_ids]
        if not clients:
            summary.append(f"🏬 «{wh['name']}»: долгов нет ✅")
            continue
        rows, total = [], 0
        for c in sorted(clients, key=lambda r: -r["debt"]):
            if c["debt"] > 0:
                rows.append([c["name"], money(c["debt"]), c["phone"] or ""])
                total += c["debt"]
            else:
                rows.append([c["name"], f"переплата {money(-c['debt'])}", c["phone"] or ""])
        sections.append({
            "title": f"Склад «{wh['name']}»"
                     + (" — открытые клиенты" if only_open else ""),
            "headers": ["Клиент", "Долг", "Телефон"],
            "rows": rows, "widths": [85, 45, 37], "numbered": True,
            "footer": f"Итого долгов: {money(total)} · должников: "
                      f"{sum(1 for c in clients if c['debt'] > 0)}",
        })
        summary.append(f"🏬 «{wh['name']}»: {money(total)} "
                       f"({sum(1 for c in clients if c['debt'] > 0)} должн.)")
        grand_total += total
    if not sections:
        await update.message.reply_text("\n".join(summary) or "✅ Долгов нет")
        return
    footer = f"ВСЕГО ПО СКЛАДАМ: {money(grand_total)}" if len(sections) > 1 else ""
    if len(whs) > 1:
        summary.append(f"💰 Всего: {money(grand_total)}")
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf("ДОЛГИ КЛИЕНТОВ", f"ОсОО «ВЕТОП» · на {date_str}",
                              sections, footer=footer)
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"долги_{date_str.replace('.', '')}.pdf"),
        caption="\n".join(summary))


async def invoices_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Накладные за период с составом: /invoices [Склад] [день|неделя|месяц]."""
    actor = await get_actor(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    args = list(context.args or [])
    days_back, label = 0, "за сегодня"
    if args and args[-1].lower() in PERIODS:
        days_back, label = PERIODS[args[-1].lower()]
        args = args[:-1]
    wh_name = " ".join(args).strip()
    if wh_name and wh_name.lower() != "all":
        wh = db.warehouse_by_name(wh_name)
        if wh is None or not db.can_view_warehouse(actor, wh["id"]):
            await update.message.reply_text(
                f"Склад «{esc(wh_name)}» не найден или нет доступа.", parse_mode="HTML")
            return
        whs = [wh]
    else:
        whs = db.visible_warehouses(actor)
    now = datetime.now(BISHKEK)
    start = (now - timedelta(days=days_back)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    ops = [op for op in db.operations_since(start.isoformat(timespec="seconds"))
           if op["type"] == "invoice" and op["status"] == "done"]
    sections, summary = [], []
    for wh in whs:
        rows, total_sum, total_paid = [], 0.0, 0.0
        for op in ops:
            if op["warehouse_id"] != wh["id"]:
                continue
            try:
                data = json.loads(op["data"])
            except (ValueError, TypeError):
                data = {}
            client = db.client_get(op["client_id"]) if op["client_id"] else None
            # Короткое имя (без состава в скобках) + неразрывные пробелы,
            # чтобы «— 5 шт» не отрывалось на следующую строку.
            goods = [
                f"{j}. {str(it.get('name') or '').split('(')[0].strip()} "
                f"{it.get('volume')} — {it.get('qty')} шт"
                for j, it in enumerate(data.get("items", []), 1)]
            amount = data.get("total") or 0
            paid = data.get("payment") or 0
            if paid and not is_admin(actor) and _feed_muted_op(
                    "invoice", op["user_id"], wh["id"]):
                paid = 0   # деньги, принятые админом по скрытому складу (09.09.2026)
            total_sum += amount
            total_paid += paid
            try:
                ts = datetime.fromisoformat(op["ts"]).strftime("%d.%m %H:%M")
            except ValueError:
                ts = op["ts"]
            money_cell = fmt_num(amount)
            if paid:
                money_cell += f" (опл. {fmt_num(paid)})"
            rows.append([f"№{op['id']} · {ts}",
                         client["name"] if client else "—", goods, money_cell])
        if not rows:
            summary.append(f"🧾 «{wh['name']}»: накладных {label} нет")
            continue
        sections.append({
            "title": f"Склад «{wh['name']}»",
            "headers": ["Накладная", "Клиент", "Товары", "Сумма"],
            "rows": rows, "widths": [26, 32, 80, 29], "numbered": True,
            "footer": (f"Накладных: {len(rows)} · на {money(total_sum)}"
                       + (f" · оплачено сразу {money(total_paid)}"
                          if total_paid else "")),
        })
        summary.append(f"🧾 «{wh['name']}»: {len(rows)} накладных "
                       f"на {money(total_sum)}")
    if not sections:
        await update.message.reply_text("\n".join(summary) or "Накладных нет.")
        return
    pdf = generate_report_pdf(
        "НАКЛАДНЫЕ", f"ОсОО «ВЕТОП» · {label} · на {now.strftime('%d.%m.%Y %H:%M')}",
        sections)
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"накладные_{now.strftime('%d%m%Y')}.pdf"),
        caption="\n".join(summary) + "\nОтменить накладную: /undo Номер (админ)")


async def clients_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Полный справочник клиентов склада (включая нулевые долги) — PDF."""
    actor = await get_actor(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    arg = " ".join(context.args).strip() if context.args else ""
    if arg and arg.lower() != "all":
        wh = db.warehouse_by_name(arg)
        if wh is None or not db.can_view_warehouse(actor, wh["id"]):
            await update.message.reply_text(
                f"Склад «{esc(arg)}» не найден или нет доступа.", parse_mode="HTML")
            return
        if not debt_report_whs(actor, [wh]):
            await update.message.reply_text(HIDDEN_DEBT_MSG)
            return
        whs = [wh]
    else:
        whs = debt_report_whs(actor, db.visible_warehouses(actor))
        if not whs:
            await update.message.reply_text(HIDDEN_DEBT_MSG)
            return
        if not arg and await _maybe_ask_warehouse(update, actor, "clients"):
            return
    await _clients_report(update, whs, actor, {})


async def _clients_report(update, whs, actor, params):
    open_ids = open_debt_client_ids()
    sections, summary = [], []
    for wh in whs:
        clients = db.clients_of(wh["id"])
        if _debts_hidden_from(actor, wh["id"]):
            # Скрытый склад: в справочнике сотрудника — только клиенты,
            # открытые админом (/showdebt)
            clients = [c for c in clients if c["id"] in open_ids]
        if not clients:
            summary.append(f"🏬 «{wh['name']}»: клиентов пока нет")
            continue
        rows, total_debt, debtors = [], 0.0, 0
        for c in sorted(clients, key=lambda r: r["name"].lower()):
            aliases = db.client_aliases_list(c["id"])
            name = c["name"] + (f" ({', '.join(aliases)})" if aliases else "")
            if c["debt"] > 0:
                debt_cell = money(c["debt"])
                total_debt += c["debt"]
                debtors += 1
            elif c["debt"] < 0:
                debt_cell = f"переплата {money(-c['debt'])}"
            else:
                debt_cell = "—"
            rows.append([name, debt_cell, c["phone"] or ""])
        sections.append({
            "title": f"Склад «{wh['name']}»",
            "headers": ["Клиент", "Долг", "Телефон"],
            "rows": rows, "widths": [85, 45, 37], "numbered": True,
            "footer": f"Клиентов: {len(rows)} · должников: {debtors} · "
                      f"долгов: {money(total_debt)}",
        })
        summary.append(f"🏬 «{wh['name']}»: {len(rows)} клиентов, "
                       f"долгов {money(total_debt)}")
    if not sections:
        await update.message.reply_text("\n".join(summary) or "Клиентов пока нет.")
        return
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf("СПРАВОЧНИК КЛИЕНТОВ",
                              f"ОсОО «ВЕТОП» · на {date_str}", sections)
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"клиенты_{date_str.replace('.', '')}.pdf"),
        caption="\n".join(summary) + "\nКарточка клиента: /client Имя")


async def payment_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text(
            "Использование: /payment Имя Сумма\nПример: /payment Асан 5000\n"
            "Или просто напишите: «Асан приход 5000»")
        return
    try:
        amount = float(args[-1])
    except ValueError:
        await update.message.reply_text("❌ Неверная сумма. Пример: /payment Асан 5000")
        return
    name = " ".join(args[:-1])
    # Через общий диспетчер (ревизия 06.09.2026): подстановка склада чата и
    # вопрос «на каком складе?» многоскладовому сотруднику — как у фразы.
    await dispatch_action(
        update, context, actor,
        json.dumps({"action": "payment", "client": name, "amount": amount,
                    "warehouse": None}, ensure_ascii=False),
        src_text=name)


PERIODS = {
    "день": (0, "за сегодня"), "сегодня": (0, "за сегодня"),
    "неделя": (6, "за 7 дней"), "неделю": (6, "за 7 дней"),
    "месяц": (29, "за 30 дней"),
}


def report_data(warehouses, days_back: int, last_hours: int = None,
                start_dt=None, end_dt=None, hide_admin=False):
    """Цифры отчёта по складам за период (для текста и PDF).

    last_hours — скользящее окно «последние N часов»;
    start_dt/end_dt — явные границы (для «хвоста» вчерашнего вечера
    в календарной сводке дня, решение владельца 08.08.2026);
    hide_admin="money" — личный отчёт сотрудника: накладные админа видны,
    спрятаны только принятые им деньги (решение владельца 09.09.2026).
    hide_admin — отчёт идёт В ОБЩИЙ ЧАТ: накладные и приходы денег самого
    админа по складу со скрытыми долгами в суммы не входят (просьба
    владельца 30.08.2026, см. _feed_muted_op). В личке отчёт полный."""
    if start_dt is not None:
        start = start_dt
    elif last_hours:
        start = datetime.now(BISHKEK) - timedelta(hours=last_hours)
    else:
        start = (datetime.now(BISHKEK) - timedelta(days=days_back)).replace(
            hour=0, minute=0, second=0, microsecond=0)
    ops = db.operations_since(
        start.isoformat(timespec="seconds"),
        end_dt.isoformat(timespec="seconds") if end_dt else None)
    out = []
    for wh in warehouses:
        inv_data, pay_sum, transfers = [], 0.0, 0
        ret_sum, ret_count = 0.0, 0
        wo_sum, wo_count = 0.0, 0
        hand_sum, hand_by = 0.0, {}
        hidden_n = 0
        for op in ops:
            try:
                data = json.loads(op["data"])
            except (ValueError, TypeError):
                continue
            muted = (hide_admin and op["warehouse_id"] == wh["id"]
                     and _feed_muted_op(op["type"], op["user_id"], wh["id"]))
            if muted and hide_admin != "money":
                hidden_n += 1
                continue
            if muted:
                # Режим «только деньги» (решение владельца 09.09.2026 для
                # личных отчётов сотрудников): накладные админа видны,
                # прячутся лишь принятые им деньги — отдельные приходы и
                # оплата при накладной.
                if op["type"] == "payment":
                    hidden_n += 1
                    continue
                if data.get("payment"):
                    hidden_n += 1
                    data = dict(data, _hide_pay=True)
            if op["type"] == "invoice" and op["warehouse_id"] == wh["id"]:
                inv_data.append(data)
            elif op["type"] == "payment" and op["warehouse_id"] == wh["id"]:
                pay_sum += data.get("amount", 0)
            elif op["type"] == "return" and op["warehouse_id"] == wh["id"]:
                ret_sum += data.get("total", 0)
                ret_count += 1
            elif op["type"] == "writeoff" and op["warehouse_id"] == wh["id"]:
                wo_sum += data.get("total", 0)
                wo_count += 1
            elif op["type"] == "handover" and op["warehouse_id"] == wh["id"]:
                amt = data.get("amount", 0)
                hand_sum += amt
                hand_by[op["user_id"]] = hand_by.get(op["user_id"], 0) + amt
            elif op["type"] == "transfer" and wh["id"] in db.operation_warehouses(op):
                transfers += 1
        sales = sum(d.get("total", 0) for d in inv_data)
        inv_payments = sum(d.get("payment", 0) for d in inv_data)
        # Деньги к показу — без спрятанных оплат админа (режим «money»)
        shown_payments = sum(d.get("payment", 0) for d in inv_data
                             if not d.get("_hide_pay"))
        top = {}
        for d in inv_data:
            for it in d.get("items", []):
                key = f"{it.get('name', '')} {it.get('volume', '')}".strip()
                top[key] = top.get(key, 0) + (it.get("qty") or 0)
        hand_list = []
        for uid, amt in hand_by.items():
            u = db.get_user(uid)
            hand_list.append((u["name"] if u else str(uid), amt))
        out.append({
            "wh": wh, "n_inv": len(inv_data), "sales": sales,
            "money": shown_payments + pay_sum, "debt_added": sales - inv_payments,
            "ret_count": ret_count, "ret_sum": ret_sum, "transfers": transfers,
            "wo_count": wo_count, "wo_sum": wo_sum,
            "hand_sum": hand_sum, "hand_list": hand_list,
            "hidden_n": hidden_n,
            "top": sorted(top.items(), key=lambda x: -x[1]),
            "empty": (not inv_data and not pay_sum and not transfers
                      and not ret_count and not wo_count and not hand_sum),
        })
    return out


async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    days_back, label = 0, "за сегодня"
    wh_words = []
    for word in (context.args or []):
        w = word.lower()
        if w in PERIODS:
            days_back, label = PERIODS[w]
        else:
            wh_words.append(word)
    # В чате склада — только склад этого чата (период из аргументов работает).
    whs_group, in_group = await _group_only_feed_whs(update, actor)
    if in_group:
        if not whs_group:
            return
        whs = whs_group
    elif wh_words:
        wh = db.warehouse_by_name(" ".join(wh_words))
        if wh is None or not db.can_view_warehouse(actor, wh["id"]):
            await update.message.reply_text(
                f"Склад «{esc(' '.join(wh_words))}» не найден или нет доступа.\n"
                "Использование: /report [Склад] [день|неделя|месяц]",
                parse_mode="HTML")
            return
        whs = [wh]
    else:
        whs = db.visible_warehouses(actor)
        if not in_group and await _maybe_ask_warehouse(
                update, actor, "report",
                {"days_back": days_back, "label": label,
                 "hide_admin": _report_hide_mode(actor, in_group)}):
            return
    await _report_render(update, whs, actor,
                         {"days_back": days_back, "label": label,
                          "hide_admin": _report_hide_mode(actor, in_group)})


def _report_hide_mode(actor, in_group: bool):
    """Что прятать в /report: в группе — операции админа по скрытому складу
    целиком (30.08.2026); сотруднику в личке — только принятые админом
    деньги (решение владельца 09.09.2026: «скрыть деньги только»);
    админу — ничего."""
    if in_group:
        return True
    return False if is_admin(actor) else "money"


async def _report_render(update, whs, actor, params):
    pdf, caption = build_report_pdf(whs, params.get("days_back", 0),
                                    params.get("label", "за сегодня"),
                                    hide_admin=params.get("hide_admin", False))
    if pdf is None:
        await update.message.reply_text(caption)
        return
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"отчёт_{date_str.replace('.', '')}.pdf"),
        caption=caption)


def build_report_pdf(whs, days_back: int, label: str, last_hours: int = None,
                     hide_admin=False):
    """PDF-отчёт по складам. Возвращает (pdf, подпись) или (None, текст-пусто).

    hide_admin — версия для общего чата (без операций админа по складу
    со скрытыми долгами)."""
    data = report_data(whs, days_back, last_hours=last_hours,
                       hide_admin=hide_admin)
    if all(d["empty"] for d in data):
        return None, f"📊 Операций {label} не было."
    sections, summary = [], []
    grand_sales = grand_money = 0
    for d in data:
        wh = d["wh"]
        if d["empty"]:
            summary.append(f"📊 «{wh['name']}»: операций не было")
            continue
        rows = [["Накладных", f"{d['n_inv']} шт на {money(d['sales'])}"],
                ["Принято денег", money(d["money"])]]
        if d["debt_added"] > 0:
            rows.append(["Выдано в долг", money(d["debt_added"])])
        if d["ret_count"]:
            rows.append(["Возвраты", f"{d['ret_count']} на {money(d['ret_sum'])}"])
        if d["wo_count"]:
            rows.append(["Списания", f"{d['wo_count']} на {money(d['wo_sum'])}"])
        if d["transfers"]:
            rows.append(["Приходы/перемещения", str(d["transfers"])])
        if d["hand_sum"]:
            who = ", ".join(f"{money(a)} ({n})" for n, a in d["hand_list"])
            rows.append(["Сдано выручки", who])
        sections.append({"title": f"Склад «{wh['name']}»",
                         "headers": ["Показатель", "Значение"],
                         "rows": rows, "widths": [80, 87]})
        if d["top"]:
            # Отчёт по одному складу показывает ВСЕ проданные препараты
            # (просьба владельца 01.08.2026), общий по нескольким — топ-10,
            # иначе PDF разрастается на все склады сразу.
            one_wh = len(data) == 1
            shown = d["top"] if one_wh else d["top"][:10]
            note = f"Позиций продано: {len(d['top'])}"
            if not one_wh and len(d["top"]) > len(shown):
                note += f" · в списке первые {len(shown)}"
            sections.append({"title": ("Проданные товары" if one_wh
                                       else "Топ товаров") + f" — «{wh['name']}»",
                             "headers": ["Товар", "Продано"],
                             "rows": [[n, f"{q} шт"] for n, q in shown],
                             "widths": [130, 37],
                             "numbered": True, "footer": note})
        line = (f"📊 «{wh['name']}»: продажи {money(d['sales'])}, "
                f"деньги {money(d['money'])}")
        if d["hand_sum"]:
            line += "\n💵 Сдано выручки: " + ", ".join(
                f"{money(a)} ({n})" for n, a in d["hand_list"])
        summary.append(line)
        if not is_training_wh(wh):
            grand_sales += d["sales"]
            grand_money += d["money"]
    footer = ""
    has_training = any(is_training_wh(w) for w in whs)
    if len(whs) > 1:
        mark = " (без учебного склада)" if has_training else ""
        footer = f"ИТОГО{mark}: продажи {money(grand_sales)} · деньги {money(grand_money)}"
        summary.append(f"💰 Итого{mark}: продажи {money(grand_sales)}, "
                       f"деньги {money(grand_money)}")
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf("ОТЧЁТ ПО СКЛАДАМ",
                              f"ОсОО «ВЕТОП» · {label} · на {date_str}",
                              sections, footer=footer)
    return pdf, "\n".join(summary)[:1000]


async def _admin_full_summary(bot, whs):
    """Полные «Итоги дня» админу в личку по складам, где часть операций
    скрыта от общего чата (просьба владельца 30.08.2026: «в общий чат —
    без моих денег, а мне в личку все данные»). Прятать было нечего —
    сообщения нет: в чате и так полная картина."""
    # hidden_n считается только при hide_admin=True (ревизия 06.09.2026:
    # полная версия сравнивалась сама с собой и никогда не отправлялась).
    full = report_data(whs, 0, hide_admin=True)
    if not any(d.get("hidden_n") for d in full):
        return
    pdf, caption = build_report_pdf(whs, 0, "за день")
    if pdf is None:
        return
    names = ", ".join(f"«{d['wh']['name']}»" for d in full if d.get("hidden_n"))
    date_str = datetime.now(BISHKEK).strftime("%d%m%Y")
    try:
        await bot.send_document(
            ADMIN_ID,
            document=InputFile(pdf, filename=f"итоги_дня_полные_{date_str}.pdf"),
            caption=("🔒 <b>Итоги дня — полные (только вам)</b>\n"
                     f"{esc(caption)}\n\nВ общий чат по складу {esc(names)} "
                     "ушла версия без ваших накладных и приходов.")[:1000],
            parse_mode="HTML")
    except Exception as e:
        log.warning("Не удалось отправить полные итоги дня админу: %s", e)


async def send_evening_summaries(bot):
    """Вечерняя сводка дня в каждый чат-ленту (если были операции) — PDF."""
    by_chat = {}
    for wh in db.all_warehouses():
        if wh["feed_chat_id"]:
            by_chat.setdefault(wh["feed_chat_id"], []).append(wh)
    now = datetime.now(BISHKEK)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_cut = midnight - timedelta(hours=24 - SUMMARY_HOUR)
    for chat_id, whs in by_chat.items():
        # КАЛЕНДАРНЫЙ день с полуночи (решение владельца 08.08.2026:
        # скользящие сутки показывали вчерашние вечерние деньги как
        # сегодняшние). Операции «вчера после сводки» (20:00–полночь)
        # не теряются — идут отдельной строкой в подписи.
        # В общий чат — без накладных и приходов самого админа по складу
        # со скрытыми долгами (просьба владельца 30.08.2026); полную
        # версию он получает в личку ниже.
        try:
            pdf, caption = build_report_pdf(whs, 0, "за день", hide_admin=True)
            tail = report_data(whs, 0, start_dt=yesterday_cut, end_dt=midnight,
                               hide_admin=True)
            # Полная версия (со своими операциями) — админу в личку, если по
            # складам чата что-то пряталось.
            await _admin_full_summary(bot, whs)
        except Exception:
            log.exception("Сводка для чата %s не собралась", chat_id)
            continue
        tail_lines = []
        for d in tail:
            if d.get("empty"):
                continue
            bits = []
            if d["sales"]:
                bits.append(f"продажи {money(d['sales'])}")
            if d["money"]:
                bits.append(f"деньги {money(d['money'])}")
            if d.get("hand_sum"):
                bits.append(f"сдано выручки {money(d['hand_sum'])}")
            if bits:
                tail_lines.append(
                    f"🌙 «{d['wh']['name']}» вчера после сводки: "
                    + ", ".join(bits))
        if pdf is None:
            if tail_lines:
                # Сегодня пусто, но вчерашний вечер не должен пропасть
                try:
                    await bot.send_message(
                        chat_id, "🌆 Итоги дня: операций сегодня не было.\n"
                        + "\n".join(tail_lines))
                except Exception as e:
                    log.warning("Не удалось отправить сводку в %s: %s",
                                chat_id, e)
            continue  # день без операций — не шумим
        if tail_lines:
            caption += "\n" + "\n".join(tail_lines)
        wh_ids = {w["id"] for w in whs}
        cash_lines = []
        for u in db.list_users():
            own = db.warehouse_of(u["id"])
            if own is None or own["id"] not in wh_ids or u["role"] == "admin":
                continue
            cash = db.cash_on_hand(u["id"])
            if cash > 0:
                cash_lines.append(f"💰 В кассе у {u['name']}: {money(cash)}")
        caption = "🌆 Итоги дня\n" + caption
        if cash_lines:
            caption += "\n" + "\n".join(cash_lines)
        date_str = datetime.now(BISHKEK).strftime("%d%m%Y")
        try:
            await bot.send_document(
                chat_id,
                document=InputFile(pdf, filename=f"итоги_дня_{date_str}.pdf"),
                caption=caption[:1000])
        except Exception as e:
            log.warning("Не удалось отправить сводку в %s: %s", chat_id, e)


def build_draft_summary(last_hours: int = None) -> str | None:
    """Сводка по черновикам; None, если черновиков не было.

    last_hours — скользящее окно для вечерней рассылки (окно «с полуночи»
    навсегда теряло черновики, выписанные после часа отправки)."""
    now = datetime.now(BISHKEK)
    if last_hours:
        since = now - timedelta(hours=last_hours)
        title = f"📝 <b>Черновики за сутки (к {now.strftime('%H:%M %d.%m.%Y')})</b>"
    else:
        since = now.replace(hour=0, minute=0, second=0, microsecond=0)
        title = f"📝 <b>Черновики за {since.strftime('%d.%m.%Y')}</b>"
    rows = db.drafts_since(since.isoformat(timespec="seconds"))
    if not rows:
        return None
    lines = [title, ""]
    total_n, total_sum = 0, 0.0
    for r in rows:
        lines.append(f"• {esc(r['name'])}: {r['n']} шт. — <b>{money(r['total'])}</b>")
        total_n += r["n"]
        total_sum += r["total"]
    lines += ["", f"Итого: {total_n} шт. на <b>{money(total_sum)}</b>"]
    return "\n".join(lines)


async def send_draft_summary(app):
    text = build_draft_summary(last_hours=24)
    if text:
        await app.bot.send_message(chat_id=ADMIN_ID, text=text, parse_mode="HTML")


async def draft_summary_loop(app):
    """Каждый вечер в DRAFT_SUMMARY_HOUR — сводка по черновикам админу в личку."""
    await _daily_loop(app, "сводка черновиков", "drafts", DRAFT_SUMMARY_HOUR, 0,
                      send_draft_summary)


async def pricelog_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    rows = db.price_history_recent(15)
    if not rows:
        await update.message.reply_text(
            "🏷 Цены прайса ещё не менялись.\n"
            "Изменить: «новая цена Альтопен 100мл 95»")
        return
    lines = ["🏷 <b>Последние изменения прайса</b>", ""]
    for r in rows:
        try:
            d = datetime.fromisoformat(r["ts"]).strftime("%d.%m.%Y")
        except ValueError:
            d = r["ts"]
        lines.append(f"{d} — {esc(r['name'])} {esc(r['volume'])}: "
                     f"{fmt_num(r['old_price'])} → <b>{fmt_num(r['new_price'])} сом</b> "
                     f"({esc(r['user_name'])})")
    await send_long(update.message, "\n".join(lines))


async def drafts_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    text = build_draft_summary()
    await update.message.reply_text(
        text or "📝 Сегодня черновиков ещё не было.", parse_mode="HTML")


async def send_cash_alert(bot):
    """Ежедневно за 10 минут до вечерней сводки — админу в личку список
    ВСЕХ несданных касс, любая сумма (решение владельца 09.08.2026:
    «любая сумма, даже пять сом, каждый день, в 19:50»)."""
    lines = []
    for u in db.list_users():
        if u["role"] == "admin":
            continue
        cash = db.cash_on_hand(u["id"])
        if cash <= 0:
            continue
        last = db.last_handover_ts(u["id"])
        since = "сдач ещё не было"
        if last:
            try:
                days = (datetime.now(BISHKEK)
                        - datetime.fromisoformat(last)).days
                since = ("сдавал сегодня" if days == 0
                         else f"последняя сдача {days} дн. назад")
            except ValueError:
                since = ""
        lines.append(f"👤 {esc(u['name'])}: <b>{money(cash)}</b>"
                     + (f" — {since}" if since else ""))
    if not lines:
        return  # все кассы по нулям — не шумим
    text = ("💰 <b>Наличные на руках у сотрудников</b>\n"
            + "\n".join(lines)
            + "\n\nСдача выручки: сотрудник пишет «сдал сумма», "
              "вы подтверждаете кнопкой. Детали: /cash")
    try:
        await bot.send_message(ADMIN_ID, text, parse_mode="HTML")
    except Exception as e:
        log.warning("Не удалось отправить напоминание о кассах: %s", e)


async def cash_alert_loop(app):
    """За 10 минут до вечерней сводки — несданные кассы админу."""
    t = (datetime(2000, 1, 1, SUMMARY_HOUR, 0) - timedelta(minutes=10))
    await _daily_loop(app, "напоминание о кассах", "cash_alert", t.hour, t.minute,
                      lambda a: send_cash_alert(a.bot))


API_ALERT_USD = float(os.environ.get("API_ALERT_USD", "3"))


async def send_api_balance_alert(bot) -> bool:
    """Тревога админу, когда счёт API на исходе (18.08.2026, «делай» владельца
    после скриншота консоли: $5.92 на счёте и выключенный auto reload).

    Работает только если владелец задал /apibalance; ниже порога
    API_ALERT_USD (по умолчанию $3) — письмо с оценкой, на сколько дней
    хватит по расходу последних 14 дней. Возвращает, отправлено ли."""
    balance = db.get_setting("api_balance")
    balance_ts = db.get_setting("api_balance_ts")
    if not balance or not balance_ts:
        return False
    _, spent_since = db.api_usage_since(balance_ts)
    remaining = float(balance) - spent_since
    if remaining >= API_ALERT_USD:
        return False
    two_weeks_ago = (datetime.now(BISHKEK) - timedelta(days=14)).isoformat(
        timespec="seconds")
    _, spent_14d = db.api_usage_since(two_weeks_ago)
    per_day = spent_14d / 14
    days = f" — при текущем расходе это ~{int(remaining / per_day)} дн." \
        if per_day > 0 and remaining > 0 else ""
    text = (f"⚠️ <b>Счёт API заканчивается</b>\n"
            f"Осталось примерно <b>${max(remaining, 0):.2f}</b>{days}\n\n"
            f"Когда деньги кончатся, бот перестанет понимать обычные "
            f"сообщения и голосовые (команды /stock, /debts и кнопки "
            f"продолжат работать).\n"
            f"Пополните на platform.claude.com → Billing (лучше включить "
            f"Set up auto reload) и напишите /apibalance с новой суммой.")
    await bot.send_message(ADMIN_ID, text, parse_mode="HTML")
    return True


async def api_balance_alert_loop(app):
    await _daily_loop(app, "тревога о балансе API", "api_alert", 9, 5,
                      lambda a: send_api_balance_alert(a.bot))


async def evening_summary_loop(app):
    """Вечерняя сводка складов в SUMMARY_HOUR (с догоном после перезапуска:
    деплой ровно в 20:00 раньше оставлял чаты без «Итогов дня»)."""
    await _daily_loop(app, "вечерняя сводка", "evening", SUMMARY_HOUR, 0,
                      lambda a: send_evening_summaries(a.bot))


def find_client_visible(actor, name: str):
    """Ищет клиента по точному имени среди складов, доступных сотруднику."""
    for wh in db.visible_warehouses(actor):
        c = db.client_exact(wh["id"], name)
        if c:
            return c, wh
    return None, None


def client_statement(cid: int):
    """История долга клиента: строки акта сверки + начальный долг.

    Возвращает (rows, start_debt): rows = [(дата, документ, товар+, оплата−, долг_после)].
    """
    ops = db.client_operations(cid)
    client = db.client_get(cid)
    total_delta = 0.0
    parsed = []
    for op in ops:
        try:
            data = json.loads(op["data"])
        except (ValueError, TypeError):
            continue
        delta = sum(d for c_id, d in data.get("debt_deltas", []) if c_id == cid)
        total_delta += delta
        parsed.append((op, data, delta))
    start_debt = client["debt"] - total_delta  # долг, внесённый при создании клиента
    rows = []
    balance = start_debt
    for op, data, delta in parsed:
        try:
            date_str = datetime.fromisoformat(db.op_ts(op)).strftime("%d.%m.%Y")
        except ValueError:
            date_str = db.op_ts(op)[:10]
        balance += delta
        if op["type"] == "invoice":
            plus = data.get("total", 0)
            minus = data.get("payment", 0)
            doc = f"Накладная №{op['id']}"
            if data.get("ship_date"):
                doc += f" (выписана {op['ts'][8:10]}.{op['ts'][5:7]})"
        elif op["type"] == "payment":
            plus = 0
            minus = data.get("amount", 0)
            doc = f"Оплата №{op['id']}"
        elif op["type"] == "return":
            plus = 0
            minus = data.get("total", 0)
            doc = f"Возврат товара №{op['id']}"
        else:
            plus, minus = max(delta, 0), max(-delta, 0)
            doc = f"Операция №{op['id']}"
        rows.append((date_str, doc, plus, minus, balance))
    return rows, start_debt


async def resolve_client_arg(update, actor, args, usage: str):
    """Общий разбор аргумента-имени для /client и /act."""
    if not args:
        await update.message.reply_text(usage)
        return None, None
    name = " ".join(args)
    c, wh = find_client_visible(actor, name)
    if (c is not None and _debts_hidden_from(actor, wh["id"])
            and c["id"] not in open_debt_client_ids()):
        # Карточка и акт сверки показывают долг — на скрытом складе
        # сотруднику отдаём только клиентов, открытых /showdebt.
        await update.message.reply_text(HIDDEN_DEBT_MSG)
        return None, None
    if c is None:
        cands = []
        for w in debt_whs_for(actor, db.visible_warehouses(actor)):
            cands += [(x, w) for x in db.fuzzy_clients(w["id"], name)]
        # Единственный похожий клиент — показываем его сразу, а не просим
        # перепечатать имя («/client Дадажанов Ф» → «Возможно: Дадажанов
        # Фахридин» — владелец с телефона, 01.09.2026). Несколько похожих —
        # по-прежнему подсказка: карточка с долгом не место для догадок.
        if len({x["id"] for x, _ in cands}) == 1:
            c, wh = cands[0]
            if (_debts_hidden_from(actor, wh["id"])
                    and c["id"] not in open_debt_client_ids()):
                await update.message.reply_text(HIDDEN_DEBT_MSG)
                return None, None
            await update.message.reply_text(
                f"🔎 Показываю: <b>{esc(c['name'])}</b> ({esc(wh['name'])})",
                parse_mode="HTML")
            return c, wh
        hints = [f"{x['name']} ({w['name']})" for x, w in cands]
        msg = f"❌ Клиент «{esc(name)}» не найден."
        if hints:
            msg += "\nВозможно: " + ", ".join(esc(h) for h in hints[:5])
        await update.message.reply_text(msg, parse_mode="HTML")
        return None, None
    return c, wh


async def client_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    # Карточка с долгом и телефоном — только личка (ревизия 14.08.2026:
    # /client в группе показал бы долг клиента всем участникам чата).
    if not await _require_private(update):
        return
    c, wh = await resolve_client_arg(update, actor, context.args,
                                     "Использование: /client Имя\nПример: /client Асан")
    if c is None:
        return
    rows, start_debt = client_statement(c["id"])
    now = datetime.now(BISHKEK)
    # Карточка — PDF-файлом в фирменном стиле (просьба владельца 19.08.2026:
    # «ответ не нужен в формате текста, нужен в формате PDF»)
    info_rows = []
    aliases = db.client_aliases_list(c["id"])
    if aliases:
        info_rows.append(["Также известен как", ", ".join(aliases)])
    info_rows.append(["Телефон", c["phone"] or "нет номера"])
    if c["debt"] > 0:
        info_rows.append(["Текущий долг", f"{fmt_num(c['debt'])} сом"])
    elif c["debt"] < 0:
        info_rows.append(["Переплата", f"{fmt_num(-c['debt'])} сом"])
    else:
        info_rows.append(["Долг", "нет"])
    last_pay = None
    for op in reversed(db.client_operations(c["id"])):
        try:
            data = json.loads(op["data"])
        except (ValueError, TypeError):
            continue
        if op["type"] == "payment" or (op["type"] == "invoice" and data.get("payment", 0) > 0):
            last_pay = op["ts"]
            break
    last_pay_note = ""
    if last_pay:
        try:
            days = (now - datetime.fromisoformat(last_pay)).days
            info_rows.append(["Последняя оплата", f"{days} дн. назад"])
            last_pay_note = f" · оплата {days} дн. назад"
        except ValueError:
            pass
    elif c["debt"] > 0:
        info_rows.append(["Последняя оплата", "оплат ещё не было"])
        last_pay_note = " · оплат ещё не было"
    if start_debt:
        info_rows.append(["Начальный долг (до бота)", f"{fmt_num(start_debt)} сом"])
    sections = [{"headers": ["", ""], "rows": info_rows, "widths": [55, 110]}]
    specials = db.client_prices_map(c["id"])
    if specials:
        sp_rows = []
        for pid, price in sorted(specials.items()):
            p_row = prices.BY_ID.get(pid)
            if p_row:
                sp_rows.append([p_row["name"], p_row["volume"],
                                fmt_num(price), fmt_num(p_row["price"])])
        sections.append({
            "title": "Спеццены (подставляются в накладные сами)",
            "headers": ["Товар", "Фасовка", "Спеццена", "Прайс"],
            "rows": sp_rows, "widths": [88, 26, 26, 25], "numbered": True,
            "footer": f"Убрать: «спеццена для {c['name']}: Товар 0»"})
    if rows:
        op_rows = [[date_str, doc,
                    fmt_num(plus) if plus else "—",
                    fmt_num(minus) if minus else "—",
                    fmt_num(balance)]
                   for date_str, doc, plus, minus, balance in rows[-15:]]
        sections.append({
            "title": f"Последние операции ({min(len(rows), 15)} из {len(rows)})",
            "headers": ["Дата", "Документ", "Товар, +", "Оплата, −", "Долг после"],
            "rows": op_rows, "widths": [22, 76, 24, 24, 25],
            "footer": f"Полная история с составом накладных: /act {c['name']}"})
    pdf = generate_report_pdf(
        "КАРТОЧКА КЛИЕНТА",
        f"{c['name']} · склад «{wh['name']}» · на {now.strftime('%d.%m.%Y')}",
        sections)
    debt_note = (f"долг {fmt_num(c['debt'])} сом" if c["debt"] > 0 else
                 f"переплата {fmt_num(-c['debt'])} сом" if c["debt"] < 0 else
                 "долга нет")
    await update.message.reply_document(
        document=InputFile(pdf, filename=(
            f"клиент_{safe_filename(c['name'])}_{now.strftime('%d%m%Y')}.pdf")),
        caption=(f"👤 {c['name']} ({wh['name']}) — {debt_note}{last_pay_note}\n"
                 f"📄 Акт сверки: /act {c['name']}")[:1024])


async def bought_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/bought Имя — какие препараты клиент покупал за время бота:
    наименование + фасовка, рядом партии (серия + срок годности из
    batch_deltas накладных и справочника серий), затем ОДИН PDF с
    сертификатами соответствия этих препаратов (без обложки, все страницы
    приведены к A4). Без штук, цен и дат — просьба владельца 01.12.2026.
    Возвраты вычитаются. Только личка."""
    actor = await get_actor(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    c, wh = await resolve_client_arg(
        update, actor, context.args,
        "Использование: /bought Имя\nПример: /bought Асан")
    if c is None:
        return
    agg = {}   # pid -> {qty, n, exps}
    for op in db.client_operations(c["id"]):
        if op["type"] not in ("invoice", "return"):
            continue
        try:
            data = json.loads(op["data"])
        except (ValueError, TypeError):
            continue
        sign = 1 if op["type"] == "invoice" else -1
        for it in data.get("items", []):
            pid = it.get("product_id")
            if pid is None or pid not in prices.BY_ID:
                continue
            a = agg.setdefault(pid, {"qty": 0, "n": 0, "exps": []})
            a["qty"] += sign * (it.get("qty") or 0)
            if sign > 0:
                a["n"] += 1
        if sign > 0:
            for wh_id, pid, exp, d in data.get("batch_deltas", []):
                if d < 0 and pid in agg and exp and exp not in agg[pid]["exps"]:
                    agg[pid]["exps"].append(exp)
    rows = [(pid, a) for pid, a in agg.items() if a["n"]]
    if not rows:
        await update.message.reply_text(
            f"👤 {c['name']} ({wh['name']}): накладных за время бота нет.")
        return
    rows.sort(key=lambda x: prices.display_key(prices.BY_ID[x[0]]))
    lots = db.lots_map()
    lines = [f"🛒 <b>{c['name']}</b> ({wh['name']}) — что покупал, "
             f"{len(rows)} поз.:", ""]
    for pid, a in rows:
        p = prices.BY_ID[pid]
        parts = []
        for exp in sorted(a["exps"], key=lambda e: (e[3:], e[:2])):
            lot = lots.get((pid, exp))
            parts.append(f"серия {lot}, срок {exp}" if lot else f"срок {exp}")
        lines.append(f"• {p['name'].split(' (')[0].title()} {p['volume']}"
                     + (" — " + "; ".join(parts) if parts else ""))
    await send_long(update.message, "\n".join(lines))
    # Сертификаты соответствия купленных препаратов — ОДНИМ PDF (по одному
    # на препарат, выбор как в /cert). Файлы лежат в Telegram по file_id —
    # скачиваем ПАРАЛЛЕЛЬНО (7 файлов по 0,5–1 МБ подряд шли 3–4 минуты) и
    # склеиваем в A4 (invoice_pdf.merge_pdfs). Не вышло — альбомом.
    names, seen = [], set()
    for pid, _a in rows:
        nm = prices.BY_ID[pid]["name"].split("(")[0].strip()
        if nm.lower() not in seen:
            seen.add(nm.lower())
            names.append(nm)
    picked, missing = [], []
    for nm in names:
        certs = db.certs_of(nm)
        cert = _cert_default(certs)[0] if certs else None
        if cert is None or cert["file_kind"] != "document":
            missing.append(nm.title())
        else:
            picked.append((nm, cert))
    now = datetime.now(BISHKEK)

    async def _fetch(cert):
        # Файлы по 0,5–5 МБ: штатные 5 с на чтение/запись не хватает
        # (TimedOut 01.12.2026 на первом же запуске) — даём по минуте.
        tg_file = await context.bot.get_file(
            cert["file_id"], read_timeout=60, connect_timeout=30)
        return bytes(await tg_file.download_as_bytearray(
            read_timeout=120, write_timeout=120, connect_timeout=30))

    results = await asyncio.gather(*(_fetch(cert) for _n, cert in picked),
                                   return_exceptions=True)
    parts, failed = [], []
    for (nm, _cert), res in zip(picked, results):
        if isinstance(res, BaseException):
            log.warning("Сертификат «%s» не скачался для /bought: %r", nm, res)
            failed.append(nm.title())
        else:
            parts.append(res)
    pdf = None
    if parts:
        try:
            import invoice_pdf
            pdf = invoice_pdf.merge_pdfs(parts)
        except Exception:
            log.warning("Склейка PDF для /bought не удалась — шлю альбомом",
                        exc_info=True)
    if pdf is not None:
        got = [nm.title() for nm, _c in picked if nm.title() not in failed]
        await update.message.reply_document(
            document=InputFile(pdf, filename=(
                f"сертификаты_{safe_filename(c['name'])}_{now.strftime('%d%m%Y')}.pdf")),
            caption=(f"📜 Сертификаты: {', '.join(got)}")[:1024],
            read_timeout=180, write_timeout=300, connect_timeout=30)
    else:
        from telegram import InputMediaDocument
        media = [InputMediaDocument(cert["file_id"]) for _n, cert in picked]
        for i in range(0, len(media), 10):
            chunk = media[i:i + 10]
            if i == 0:
                chunk[0] = InputMediaDocument(
                    chunk[0].media,
                    caption=(f"📜 Сертификаты соответствия для {c['name']}: "
                             + ", ".join(n.title() for n, _ in picked))[:1024])
            try:
                await update.message.reply_media_group(chunk)
            except Exception:
                log.warning("Альбом сертификатов для %s не отправился",
                            c["name"], exc_info=True)
                await update.message.reply_text(
                    "⚠️ Сертификаты не отправились — запросите по одному: /cert Название.")
                break
    # Чего нет — отдельным текстом, в PDF не попадает (владелец 01.12.2026)
    notes = []
    if missing:
        notes.append("📜 Сертификата пока нет: " + ", ".join(missing))
    if failed:
        notes.append("⚠️ Не скачались: " + ", ".join(failed) + " — /cert Название")
    if notes:
        await update.message.reply_text("\n".join(notes))

async def act_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    # Акт сверки с историей долга — только личка (ревизия 14.08.2026).
    if not await _require_private(update):
        return
    c, wh = await resolve_client_arg(update, actor, context.args,
                                     "Использование: /act Имя\nПример: /act Асан")
    if c is None:
        return
    rows, start_debt = client_statement(c["id"])
    if rows:
        period = f"{rows[0][0]} — {datetime.now(BISHKEK).strftime('%d.%m.%Y')}"
    else:
        period = "операций не было"
    pdf = generate_act_pdf(c["name"], wh["name"], rows, start_debt, c["debt"], period,
                           client_phone=c["phone"])
    filename = f"акт_сверки_{safe_filename(c['name'])}_{datetime.now(BISHKEK).strftime('%d%m%Y')}.pdf"
    await update.message.reply_document(
        document=InputFile(pdf, filename=filename),
        caption=f"📄 Акт сверки: {c['name']} — долг {fmt_num(c['debt'])} сом")


def _cutoff_iso(days: int) -> str:
    return (datetime.now(BISHKEK) - timedelta(days=days)).replace(
        hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")


def sales_by_warehouse(days: int) -> dict:
    """Продажи за период по журналу: {wh_id: {product_id: продано_шт}}."""
    sold = {}
    for op in db.operations_since(_cutoff_iso(days)):
        if op["type"] not in ("invoice", "return") or op["status"] != "done":
            continue
        try:
            data = json.loads(op["data"])
        except (ValueError, TypeError):
            continue
        for wh_id, pid, delta in data.get("stock_deltas", []):
            # Продажа — минус на складе; возврат (плюс) вычитается из продаж
            # (ревизия 06.09.2026: продано 10 и возвращено 10 = 0 продаж).
            if op["type"] == "invoice" and delta < 0:
                sold.setdefault(wh_id, {})[pid] = sold.get(wh_id, {}).get(pid, 0) - delta
            elif op["type"] == "return" and delta > 0:
                sold.setdefault(wh_id, {})[pid] = sold.get(wh_id, {}).get(pid, 0) - delta
    for wh_id in list(sold):
        sold[wh_id] = {pid: q for pid, q in sold[wh_id].items() if q > 0}
        if not sold[wh_id]:
            del sold[wh_id]
    return sold


def arrivals_by_warehouse(days: int) -> dict:
    """Недавние поступления (приход/перемещение/инвентаризация +): {wh_id: {pid}}."""
    arrived = {}
    for op in db.operations_since(_cutoff_iso(days)):
        if op["type"] not in ("transfer", "inventory"):
            continue
        try:
            data = json.loads(op["data"])
        except (ValueError, TypeError):
            continue
        for wh_id, pid, delta in data.get("stock_deltas", []):
            if delta > 0:
                arrived.setdefault(wh_id, set()).add(pid)
    return arrived


def build_deadstock(warehouses, days: int) -> str:
    """Товар с остатком, который не продавался days+ дней."""
    sold_all = sales_by_warehouse(days)
    recent_arrivals = arrivals_by_warehouse(21)  # свежий приход — рано судить
    lines = [f"🧊 <b>Мёртвый товар — без продаж {days}+ дней</b>"]
    grand_frozen = 0.0
    found = False
    for wh in warehouses:
        smap = db.stock_map(wh["id"])
        sold = sold_all.get(wh["id"], {})
        arrived = recent_arrivals.get(wh["id"], set())
        rows = []
        for p in prices.PRICE_LIST_DATA:
            qty = smap.get(p["id"], 0)
            if qty <= 0 or sold.get(p["id"], 0) > 0 or p["id"] in arrived:
                continue
            value = qty * p["price"]
            sellers = [w for w in db.all_warehouses()
                       if w["id"] != wh["id"] and sold_all.get(w["id"], {}).get(p["id"], 0) > 0]
            rows.append((value, p, qty, sellers))
        if not rows:
            continue
        found = True
        lines.append("")
        lines.append(f"🏬 <b>Склад «{esc(wh['name'])}»</b>")
        subtotal = 0.0
        for value, p, qty, sellers in sorted(rows, key=lambda r: -r[0]):
            hint = ""
            if sellers:
                hint = " · продаётся в " + ", ".join(f"«{esc(w['name'])}»" for w in sellers[:2])
            lines.append(f"• {esc(p['name'])} {esc(p['volume'])} — {qty} шт "
                         f"(<b>{money(value)}</b>){hint}")
            subtotal += value
        lines.append(f"💰 Заморожено: <b>{money(subtotal)}</b>")
        grand_frozen += subtotal
    if not found:
        return ""
    if len(warehouses) > 1:
        lines.append("")
        lines.append(f"🧊 Всего заморожено: <b>{money(grand_frozen)}</b>")
    lines.append("")
    lines.append("💡 Залежавшееся можно перекинуть туда, где оно продаётся: "
                 "«с Манаса на Каракол: ...»")
    return "\n".join(lines)


FORECAST_WINDOW = 14   # скорость продаж считаем за 2 недели
# Показываем то, чего хватит менее чем на месяц (было 14 — владелец
# 14.08.2026 попросил «побольше препаратов»; закупки едут долго).
# Свой горизонт — числом в команде: /forecast 60, /forecast Манас 60.
FORECAST_HORIZON = 30
# Секция «нет в наличии»: нулевой товар показываем, только если он
# продавался за это окно (05.09.2026) — иначе список нулей бесконечен.
FORECAST_EMPTY_WINDOW = 60
# Заявка поставщику (/order, 09.09.2026 — «1» владельца из предложенного):
# скорость продаж считаем за 60 дней (закупка едет месяцами — двухнедельное
# окно прогноза для заказа слишком дёрганое), заказываем на ORDER_HORIZON
# дней вперёд; своё число — в команде: /order 120, /order Бишкек 60.
ORDER_WINDOW = 60
ORDER_HORIZON = 90
ORDER_LONG_WINDOW = 180   # окно для закончившегося товара (без продаж за ORDER_WINDOW)


def _others_stock_text(wh_id, pid, other_whs, other_maps) -> str:
    """«Манас 120 · Бишкек 3'000» — где ещё лежит товар (05.09.2026, «1-2»
    владельца: кончается на Караколе, а на Манасе лежит — перемещать, а не
    закупать). Пустая строка — нигде нет."""
    parts = []
    for w in other_whs:
        if w["id"] == wh_id:
            continue
        q = other_maps.get(w["id"], {}).get(pid, 0)
        if q > 0:
            parts.append(f"{w['name']} {fmt_num(q)}")
    return " · ".join(parts)


def build_forecast_report(warehouses, horizon=None, other_whs=None):
    """Прогноз «скоро закончится» PDF-файлом в фирменном стиле (14.08.2026,
    «что за беспорядок?» владельца про текстовую простыню): секция на склад,
    отсортировано по срочности. None — ничего не заканчивается.
    С 05.09.2026 («доработай» владельца: «показывает ли нулевые остатки?»)
    у каждого склада вторая секция «НЕТ В НАЛИЧИИ»: товары прайса с остатком
    0 или в минусе и продажами за FORECAST_EMPTY_WINDOW дней — раньше товар,
    закончившийся больше двух недель назад, из прогноза пропадал вовсе
    (продаж нет — нечего прогнозировать). Нулевой товар без продаж за окно
    не показывается (залежавшиеся нули засоряли бы список), минусовой —
    показывается всегда (это ошибка учёта, её надо видеть).
    other_whs — на каких складах смотреть «есть ли ещё» (колонка «Есть на
    складах»); None — все настоящие склады (учебные не в счёт). Сотруднику
    передаются его видимые склады — чужие остатки ему не светим.
    Возвращает (pdf, подпись-итог)."""
    horizon = horizon or FORECAST_HORIZON
    sold_all = sales_by_warehouse(FORECAST_WINDOW)
    sold_long = sales_by_warehouse(FORECAST_EMPTY_WINDOW)
    if other_whs is None:
        other_whs = [w for w in db.all_warehouses() if not is_training_wh(w)]
    other_maps = {w["id"]: db.stock_map(w["id"]) for w in other_whs}
    sections, summary = [], []
    for wh in warehouses:
        sold = sold_all.get(wh["id"], {})
        sold60 = sold_long.get(wh["id"], {})
        smap = db.stock_map(wh["id"])
        rows = []
        for pid, sold_qty in sold.items():
            qty = smap.get(pid, 0)
            p = prices.BY_ID.get(pid)
            if p is None or qty <= 0:
                continue          # нули и минусы — в секции «нет в наличии»
            days_left = qty / (sold_qty / FORECAST_WINDOW)
            if days_left <= horizon:
                rows.append((days_left, p, qty, sold_qty))
        empties = []
        for p in prices.PRICE_LIST_DATA:
            qty = smap.get(p["id"], 0)
            if qty > 0:
                continue
            s_long = sold60.get(p["id"], 0)
            if qty == 0 and s_long <= 0:
                continue          # давно по нулям и не продавался — не шумим
            empties.append((s_long, p, qty))
        if not rows and not empties:
            continue
        parts = []
        if rows:
            out = []
            for days_left, p, qty, sold_qty in sorted(rows, key=lambda r: r[0]):
                label = p["name"].split("(")[0].strip()
                out.append([label, p["volume"], f"{qty} шт",
                            f"{fmt_num(sold_qty)} шт",
                            f"≈{max(int(days_left), 0)} дн.",
                            _others_stock_text(wh["id"], p["id"],
                                               other_whs, other_maps) or "—"])
            sections.append(
                {"title": f"Склад «{wh['name']}» — на исходе",
                 "headers": ["Товар", "Фасовка", "Остаток",
                             f"Продано за {FORECAST_WINDOW} дн.", "Хватит на",
                             "Есть на складах"],
                 "rows": out, "widths": [43, 20, 19, 24, 18, 35],
                 "numbered": True,
                 "footer": f"Позиций на исходе: {len(out)} · «Есть на складах» "
                           f"— перемещайте, не закупайте"})
            parts.append(f"{len(out)} поз. на исходе")
        if empties:
            out, n_minus = [], 0
            # Самые ходовые — первыми; минусовые — в самом верху (ошибка учёта)
            for s_long, p, qty in sorted(empties, key=lambda r: (r[2] >= 0, -r[0])):
                label = p["name"].split("(")[0].strip()
                if qty < 0:
                    n_minus += 1
                    left = f"{qty} шт (МИНУС!)"
                else:
                    left = "0 шт"
                out.append([label, p["volume"], left,
                            f"{fmt_num(s_long)} шт" if s_long > 0 else "—",
                            _others_stock_text(wh["id"], p["id"],
                                               other_whs, other_maps) or "—"])
            footer = (f"Нет в наличии: {len(out)} · показаны товары, которые "
                      f"продавались за последние {FORECAST_EMPTY_WINDOW} дн.")
            if n_minus:
                footer += (f" · в минусе: {n_minus} — проверьте учёт "
                           f"(/stock, /expiry)")
            sections.append(
                {"title": f"Склад «{wh['name']}» — НЕТ В НАЛИЧИИ",
                 "headers": ["Товар", "Фасовка", "Остаток",
                             f"Продано за {FORECAST_EMPTY_WINDOW} дн.",
                             "Есть на складах"],
                 "rows": out, "widths": [47, 20, 31, 24, 37], "numbered": True,
                 "footer": footer})
            parts.append(f"‼️ закончилось: {len(out)}"
                         + (f" (в минусе: {n_minus})" if n_minus else ""))
        summary.append(f"🏬 «{wh['name']}»: " + " · ".join(parts))
    if not sections:
        return None
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf(
        "СКОРО ЗАКОНЧИТСЯ",
        f"ОсОО «ВЕТОП» · чего хватит менее чем на {horizon} дн. "
        f"(по продажам последних {FORECAST_WINDOW} дней) и чего уже нет "
        f"· на {date_str}",
        sections)
    return pdf, (f"⏳ Скоро закончится (≤{horizon} дн., по продажам последних "
                 f"{FORECAST_WINDOW} дн.) и что уже закончилось:\n"
                 + "\n".join(summary)
                 + "\nДругой горизонт: /forecast 60. Пополнить: перемещение "
                 "или приход товара.")


async def deadstock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    days = DEADSTOCK_DAYS
    wh_words = []
    for word in (context.args or []):
        if word.isdigit():
            days = max(7, int(word))
        else:
            wh_words.append(word)
    arg = " ".join(wh_words)
    whs_group, in_group = await _group_only_feed_whs(update, actor)
    if in_group:
        if whs_group:
            await _deadstock_report(update, whs_group, actor, {"days": days})
        return
    if arg and arg.lower() not in ("all", "все", "всё"):
        # Отчёт, а не операция: хватает права просмотра (/watch у снабженца)
        wh = db.warehouse_by_name(arg)
        if wh is None or not db.can_view_warehouse(actor, wh["id"]):
            await update.message.reply_text("Склад не найден или нет доступа.")
            return
        whs = [wh]
    else:
        whs = db.visible_warehouses(actor)
        if not arg and await _maybe_ask_warehouse(
                update, actor, "deadstock", {"days": days}):
            return
    await _deadstock_report(update, whs, actor, {"days": days})


async def _deadstock_report(update, whs, actor, params):
    days = params.get("days", DEADSTOCK_DAYS)
    text = build_deadstock(whs, days)
    if not text:
        await update.message.reply_text(
            f"🎉 Мёртвого товара нет — всё с остатком продавалось за последние {days} дней "
            f"(свежие поступления не считаются).")
        return
    await send_long(update.message, text)


async def forecast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    # В чате склада — только склад этого чата (как /stock и /debts).
    whs_group, in_group = await _group_only_feed_whs(update, actor)
    if in_group and not whs_group:
        return
    # Число в аргументах — горизонт в днях: /forecast 60, /forecast Манас 60
    horizon, wh_words = None, []
    for w in (context.args or []):
        if w.isdigit():
            horizon = max(1, min(365, int(w)))
        else:
            wh_words.append(w)
    arg = " ".join(wh_words).strip()
    if in_group:
        # В чате склада — остатки других складов не светим
        # (ревизия 06.09.2026): колонка «Есть на складах» только по чату.
        await _forecast_report(update, whs_group, horizon, actor, whs_group)
        return
    elif arg and arg.lower() != "all":
        wh = db.warehouse_by_name(arg)
        if wh is None or not db.can_view_warehouse(actor, wh["id"]):
            await update.message.reply_text("Склад не найден или нет доступа.")
            return
        whs = [wh]
    else:
        whs = db.visible_warehouses(actor)
        if not whs:
            await update.message.reply_text("У вас нет склада. Пример: /forecast Каракол")
            return
        if not arg and len(whs) > 1:
            # Несколько складов — спрашиваем кнопками, какой показать
            # (просьба владельца 14.08.2026, как /stock, /debts и /expiry).
            # «Все сразу» — кнопкой или /forecast all.
            payload = {"kind": "pick_forecast", "user_id": actor["id"],
                       "chat_id": update.effective_chat.id,
                       "horizon": horizon}
            token = new_pending(payload)
            kb = [[InlineKeyboardButton(f"⏳ {w['name']}",
                                        callback_data=f"pfc:{token}:{w['id']}")]
                  for w in whs]
            kb.append([InlineKeyboardButton("🗂 Все склады сразу",
                                            callback_data=f"pfc:{token}:all")])
            kb.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
            await update.message.reply_text("Прогноз какого склада показать?",
                                            reply_markup=InlineKeyboardMarkup(kb))
            return
    await _forecast_report(update, whs, horizon, actor)


def _forecast_other_whs(actor):
    """Чьи остатки показывать в колонке «Есть на складах»: админу — все
    настоящие, сотруднику — только видимые ему (просмотр /watch включён)."""
    if is_admin(actor):
        return None
    return [w for w in db.visible_warehouses(actor) if not is_training_wh(w)]


async def _forecast_report(update, whs, horizon=None, actor=None, others=None):
    if others is None and actor is not None:
        others = _forecast_other_whs(actor)
    report = build_forecast_report(whs, horizon, others)
    if report is None:
        await update.message.reply_text(
            f"✅ Ничего не заканчивается: всех продаваемых товаров хватит более чем на "
            f"{horizon or FORECAST_HORIZON} дней.")
        return
    pdf, caption = report
    date_str = datetime.now(BISHKEK).strftime("%d%m%Y")
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"прогноз_{date_str}.pdf"),
        caption=caption[:1000])


async def monthly_deadstock_loop(app):
    """Первого числа каждого месяца в 09:00 — отчёт админу (с догоном
    после перезапуска в пределах CATCHUP_HOURS)."""
    first = True
    while True:
        now = datetime.now(BISHKEK)
        if now.month == 12:
            target = now.replace(year=now.year + 1, month=1, day=1,
                                 hour=9, minute=0, second=0, microsecond=0)
        else:
            target = now.replace(month=now.month + 1, day=1,
                                 hour=9, minute=0, second=0, microsecond=0)
        first_this = now.replace(day=1, hour=9, minute=0, second=0, microsecond=0)
        if first_this > now:
            target = first_this
        catchup = first and first_this <= now \
            and (now - first_this) <= timedelta(hours=CATCHUP_HOURS)
        first = False
        if catchup:
            log.info("Догон месячных отчётов после перезапуска")
        else:
            await asyncio.sleep((target - now).total_seconds())
        stamp = datetime.now(BISHKEK).strftime("%Y-%m")
        try:
            if db.claim_daily_job(f"deadstock:{stamp}"):
                text = build_deadstock(db.all_warehouses(), DEADSTOCK_DAYS)
                if text:
                    await send_long_bot(app.bot, ADMIN_ID, text)
        except Exception:
            log.exception("Ошибка отчёта о мёртвом товаре")
        try:
            # Итог прибыли за прошедший календарный месяц (решение
            # владельца 03.08.2026) — без напоминаний, 1-го числа.
            if db.claim_daily_job(f"margin_month:{stamp}"):
                now2 = datetime.now(BISHKEK)
                first_this = now2.replace(day=1, hour=0, minute=0,
                                          second=0, microsecond=0)
                prev_last = first_this - timedelta(days=1)
                first_prev = prev_last.replace(day=1)
                pdf, caption, filename = build_margin_report(
                    first_prev.isoformat(timespec="seconds"),
                    first_this.isoformat(timespec="seconds"),
                    f"за {prev_last.strftime('%m.%Y')}")
                if pdf is not None:
                    await app.bot.send_document(
                        ADMIN_ID, document=InputFile(pdf, filename=filename),
                        caption="🗓 Итог месяца\n" + caption)
        except Exception:
            log.exception("Ошибка месячного отчёта прибыли")


def overdue_rows(warehouses, min_days: int):
    """Должники min_days+ дней: [(склад, [(дней_или_None, клиент, платил_ли)])]."""
    now = datetime.now(BISHKEK)
    out = []
    for wh in warehouses:
        rows = []
        for c, ref_ts, has_paid in db.debtors_with_age(wh["id"]):
            if ref_ts is None:
                days = None  # операций нет вовсе — долг занесён вручную давно
            else:
                try:
                    ts = datetime.fromisoformat(ref_ts)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=BISHKEK)
                    days = (now - ts).days
                except ValueError:
                    days = None
            if days is not None and days < min_days:
                continue
            rows.append((days, c, has_paid))
        if rows:
            rows.sort(key=lambda r: -(r[0] if r[0] is not None else 10**6))
            out.append((wh, rows))
    return out


def growing_debt_rows(warehouses, days: int):
    """Список риска: клиенты, чей долг за последние days дней ВЫРОС — набрали
    товара в долг больше, чем погасили (берут новое, не гася старое).
    Считается по дельтам журнала операций; стартовые загрузки справочника
    ростом не считаются (мимо журнала). Учебные склады пропускаются.
    Возвращает [(wh, [(рост, клиент, набрал, погасил), ...])]."""
    since = (datetime.now(BISHKEK)
             - timedelta(days=days)).isoformat(timespec="seconds")
    growth = db.debt_growth(since)
    out = []
    for wh in warehouses:
        if is_training_wh(wh):
            continue
        rows = []
        for c in db.clients_of(wh["id"]):
            took, paid = growth.get(c["id"], (0.0, 0.0))
            delta = took - paid
            # Рост меньше сома — шум округления, клиент без долга — не риск
            if delta < 1 or c["debt"] <= 0:
                continue
            rows.append((delta, c, took, paid))
        if rows:
            rows.sort(key=lambda r: -r[0])
            out.append((wh, rows))
    return out


def overdue_report(warehouses, min_days: int):
    """PDF «Давно не платили» + раздел риска «Растущие долги».
    Возвращает (pdf, found, total, grew_n, grew_total) или None, если ни
    зависших, ни растущих долгов нет."""
    data = overdue_rows(warehouses, min_days)
    grow = growing_debt_rows(warehouses, DEBT_GROWTH_DAYS)
    if not data and not grow:
        return None
    sections, found, total = [], 0, 0.0
    for wh, rows in data:
        sec_rows, sec_total = [], 0.0
        for days, c, has_paid in rows:
            age = f"{days} дн." if days is not None else "давно"
            if not has_paid:
                age += " (ни одной оплаты)"
            sec_rows.append([c["name"], money(c["debt"]), age, c["phone"] or ""])
            sec_total += c["debt"]
        found += len(sec_rows)
        total += sec_total
        sections.append({"title": f"Склад «{wh['name']}»",
                         "headers": ["Клиент", "Долг", "Без оплат", "Телефон"],
                         "rows": sec_rows, "widths": [70, 38, 34, 25],
                         "numbered": True,
                         "footer": f"Итого: {money(sec_total)}"})
    grew_n, grew_total = 0, 0.0
    for wh, rows in grow:
        sec_rows, sec_total = [], 0.0
        for delta, c, took, paid in rows:
            sec_rows.append([c["name"], money(c["debt"]), fmt_num(took),
                             fmt_num(paid), f"+{fmt_num(delta)}"])
            sec_total += delta
        grew_n += len(sec_rows)
        grew_total += sec_total
        sections.append({"title": f"РАСТУЩИЕ ДОЛГИ за {DEBT_GROWTH_DAYS} дн. — "
                                  f"склад «{wh['name']}»",
                         "headers": ["Клиент", "Долг сейчас", "Набрал",
                                     "Погасил", "Рост"],
                         "rows": sec_rows, "widths": [51, 32, 28, 28, 28],
                         "numbered": True,
                         "footer": f"Итого рост: +{money(sec_total)}"})
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    if data:
        title = "ДАВНО НЕ ПЛАТИЛИ"
        sub = f"ОсОО «ВЕТОП» · {min_days}+ дней без оплат · на {date_str}"
    else:  # только растущие долги — заголовок «давно не платили» сбивал бы
        title = "РАСТУЩИЕ ДОЛГИ"
        sub = f"ОсОО «ВЕТОП» · рост за {DEBT_GROWTH_DAYS} дн. · на {date_str}"
    pdf = generate_report_pdf(
        title, sub, sections,
        footer=f"ИТОГО ЗАВИСШИХ ДОЛГОВ: {money(total)}" if len(data) > 1 else "")
    return pdf, found, total, grew_n, grew_total


def overdue_filename() -> str:
    date_str = datetime.now(BISHKEK).strftime("%d%m%Y")
    return f"старые_долги_{date_str}.pdf"


async def olddebts_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    # Долги и телефоны — только в личке (см. show_debts).
    if not await _require_private(update):
        return
    min_days = DEBT_ALERT_DAYS
    if context.args:
        try:
            min_days = max(1, int(context.args[0]))
        except ValueError:
            await update.message.reply_text(
                "Использование: /olddebts [дней]\nПример: /olddebts 45")
            return
    if await _maybe_ask_warehouse(update, actor, "olddebts",
                                  {"min_days": min_days}):
        return
    await _olddebts_report(
        update, debt_whs_for(actor, db.visible_warehouses(actor)), actor,
        {"min_days": min_days})


async def _olddebts_report(update, whs, actor, params):
    min_days = params.get("min_days", DEBT_ALERT_DAYS)
    report = overdue_report(whs, min_days)
    if report is None:
        await update.message.reply_text(
            f"✅ Нет клиентов без оплат дольше {min_days} дней, "
            f"растущих долгов тоже нет.")
        return
    pdf, found, total, grew_n, grew_total = report
    await update.message.reply_document(
        document=InputFile(pdf, filename=overdue_filename()),
        caption=_overdue_caption(min_days, found, total, grew_n, grew_total))


# ---------- /sales — история продаж препарата (как поиск в 1С) ----------

def _pnorm(s: str) -> str:
    """Нормализация названий для сравнения: нижний регистр, без пробелов,
    дефисов и точек («50 мл» == «50мл»), ё=е."""
    return re.sub(r"[\s\-–—.]+", "", str(s).lower()).replace("ё", "е")


def _base_name(pr) -> str:
    """Название препарата без расшифровки в скобках."""
    return pr["name"].split("(")[0].strip()


def _sales_pids(q: str):
    """Точное совпадение запроса с препаратом прайса: «дексатоп» → все
    фасовки, «дексатоп 50мл» → одна. Возвращает (подпись, [pids]) или None."""
    qn = _pnorm(q)
    if not qn:
        return None
    sku = [pr for pr in prices.PRICE_LIST_DATA
           if _pnorm(_base_name(pr) + pr["volume"]) == qn]
    if sku:
        return f"{_base_name(sku[0])} {sku[0]['volume']}", [p["id"] for p in sku]
    same = [pr for pr in prices.PRICE_LIST_DATA if _pnorm(_base_name(pr)) == qn]
    if same:
        return _base_name(same[0]), [p["id"] for p in same]
    # Слова запроса = НАЧАЛО слов короткого имени — при единственном таком
    # имени («Докцилин» → ДОКЦИЛИН 200, «Оксилин» → ОКСИЛИН 300 LA; ревизия
    # 18.10.2026: «/sales Докцилин 50» уходил в путь опечаток и «50»
    # становился клиентом). Несколько имён («Топ») — не гадаем.
    qw = [w.replace("ё", "е") for w in prices._name_words(q.lower())]
    if qw:
        names = {}
        for pr in prices.PRICE_LIST_DATA:
            nw = [w.replace("ё", "е") for w in prices._name_words(_base_name(pr).lower())]
            if len(nw) > len(qw) and nw[:len(qw)] == qw:
                names.setdefault(_base_name(pr), []).append(pr["id"])
        if len(names) == 1:
            nm, pids = next(iter(names.items()))
            return nm, pids
    return None


def _parse_sales_query(text: str):
    """«дексатоп 50мл мустанг» → (подпись, pids, клиент|None, []).

    Длиннейший префикс слов — препарат (можно с фасовкой), остаток — клиент;
    клиента можно отделить и запятой. Точного совпадения нет — пробуем с
    опечатками. Совсем не поняли — (None, None, None, кандидаты-подсказки)."""
    if "," in text:
        prod_part, cli_part = [x.strip() for x in text.split(",", 1)]
    else:
        prod_part, cli_part = text.strip(), ""
    words = prod_part.split()[:12]   # перебор префиксов × difflib — не квадратить на мусоре
    for cut in range(len(words), 0, -1):
        got = _sales_pids(" ".join(words[:cut]))
        if not got:
            continue
        label, pids = got
        rest = words[cut:]
        # Хвост может уточнять фасовку: «дексатоп 50» и «дексатоп 50 мл»
        if rest and len(pids) > 1:
            for vcut in (min(2, len(rest)), 1):
                vq = _pnorm(" ".join(rest[:vcut]))
                # Число запроса сверяется с числом фасовки целиком:
                # «50» — это 50 мл, а не кусок «500 мл» (ревизия 14.08.2026).
                sub = [pid for pid in pids
                       if vq and re.search(
                           r"(?<![0-9])" + re.escape(vq) + r"(?![0-9])",
                           _pnorm(prices.BY_ID[pid]["volume"]))]
                if sub and len(sub) < len(pids):
                    pids, rest = sub, rest[vcut:]
                    if len(sub) == 1:
                        label += f" {prices.BY_ID[sub[0]]['volume']}"
                    break
        cli = f"{' '.join(rest)} {cli_part}".strip()
        return label, pids, cli or None, []
    # Опечатки: тот же перебор префиксов, но через difflib (как у /cert)
    cands = []
    for cut in range(len(words), 0, -1):
        name, cands = _cert_product_match(" ".join(words[:cut]))
        if not name:
            continue
        pids = [pr["id"] for pr in prices.PRICE_LIST_DATA
                if _base_name(pr) == name]
        if not pids:  # имя есть только у сертификатов — не товар прайса
            continue
        cli = f"{' '.join(words[cut:])} {cli_part}".strip()
        return name, pids, cli or None, []
    return None, None, None, cands


def sales_history_report(whs, label, pids, cli_ids=None, cli_label=None,
                         draft_user_id=None):
    """PDF истории продаж препарата по журналу: секция на фасовку, новые
    сверху; черновики (не учёт) — отдельной секцией. None — данных нет.
    Возвращает (pdf, подпись-итог)."""
    wh_names = {w["id"]: w["name"] for w in whs}
    per_pid = {}
    sold_qty = sold_sum = ret_qty = ret_sum = 0.0
    ops, newest, oldest = set(), None, None
    for op, it in db.product_sales(pids, set(wh_names), cli_ids):
        qty, price = float(it.get("qty") or 0), float(it.get("price") or 0)
        try:
            dstr = datetime.fromisoformat(db.op_ts(op)).strftime("%d.%m.%Y")
        except ValueError:
            dstr = db.op_ts(op)[:10]
        if newest is None:
            newest = dstr
        oldest = dstr
        ret = op["type"] == "return"
        if ret:
            ret_qty += qty
            ret_sum += qty * price
        else:
            sold_qty += qty
            sold_sum += qty * price
        ops.add(op["id"])
        cli = op["client_name"] or "—"
        if len(whs) > 1:
            cli += f" ({wh_names.get(op['warehouse_id'], '?')})"
        sign = "-" if ret else ""
        per_pid.setdefault(it.get("product_id"), []).append(
            [dstr, cli, sign + fmt_num(qty),
             fmt_num(price), sign + fmt_num(qty * price),
             f"№{op['id']}" + (" возврат" if ret else "")])
    sections = []
    for pid in pids:
        rows = per_pid.get(pid)
        if not rows:
            continue
        pr = prices.BY_ID.get(pid)
        title = f"{_base_name(pr)} {pr['volume']}" if pr else f"Товар №{pid}"
        note = ""
        if len(rows) > 80:
            note = f" (показаны последние 80 из {len(rows)})"
            rows = rows[:80]
        sections.append({"title": title + note,
                         "headers": ["Дата", "Клиент", "Кол-во", "Цена",
                                     "Сумма", "№ оп."],
                         "rows": rows, "widths": [24, 55, 20, 22, 26, 20]})
    # Черновики переходного периода — отдельно, в учёт не входят
    want = [(_pnorm(pr["name"]), _pnorm(_base_name(pr)), _pnorm(pr["volume"]))
            for pr in (prices.BY_ID[pid] for pid in pids if pid in prices.BY_ID)]
    draft_rows, draft_qty, draft_sum = [], 0.0, 0.0
    for r in db.draft_items_all():
        # Черновики в draft_log не привязаны к складу, поэтому не-админ
        # видит только СВОИ (ревизия 14.08.2026: иначе Данияру показывались
        # черновики админа по Бишкеку с именами клиентов и суммами).
        if draft_user_id is not None and r["user_id"] != draft_user_id:
            continue
        if cli_label:
            a, b = _pnorm(r["client"]), _pnorm(cli_label)
            if a != b and b not in a and a not in b:
                continue
        try:
            its = json.loads(r["items"])
        except (ValueError, TypeError):
            continue
        for it in its:
            n, v = _pnorm(it.get("name") or ""), _pnorm(it.get("volume") or "")
            if not any(v == vn and n in (nn, bn) for nn, bn, vn in want):
                continue
            qty, s = float(it.get("qty") or 0), float(it.get("sum") or 0)
            try:
                dstr = datetime.fromisoformat(r["ts"]).strftime("%d.%m.%Y")
            except ValueError:
                dstr = r["ts"][:10]
            draft_qty += qty
            draft_sum += s
            if len(draft_rows) < 60:
                draft_rows.append([dstr, r["client"], fmt_num(qty),
                                   fmt_num(s / qty if qty else 0), fmt_num(s)])
    if draft_rows:
        sections.append({"title": "ЧЕРНОВИКИ (не учёт)",
                         "headers": ["Дата", "Клиент", "Кол-во", "Цена", "Сумма"],
                         "rows": draft_rows, "widths": [26, 61, 22, 26, 32]})
    if not sections:
        return None
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    sub = f"ОсОО «ВЕТОП» · {label}"
    if cli_label:
        sub += f" · клиент: {cli_label}"
    pdf = generate_report_pdf(
        "ИСТОРИЯ ПРОДАЖ", sub + f" · на {date_str}", sections,
        footer=f"ПРОДАНО: {fmt_num(sold_qty)} шт на {money(sold_sum)}"
               + (f" · возвраты: {fmt_num(ret_qty)} шт" if ret_qty else ""))
    cap = f"🔎 {label}"
    if cli_label:
        cap += f" → {cli_label}"
    if ops:
        cap += (f": продано {fmt_num(sold_qty)} шт на {money(sold_sum)} "
                f"({len(ops)} опер., {oldest} — {newest})")
    else:
        cap += ": реальных продаж нет"
    if ret_qty:
        cap += f"\n↩️ Возвраты: {fmt_num(ret_qty)} шт на {money(ret_sum)}"
    if draft_rows:
        cap += f"\n📝 Черновики (не учёт): {fmt_num(draft_qty)} шт на {money(draft_sum)}"
    return pdf, cap


async def sales_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    # Продажи и клиенты по всем складам сотрудника — только личка
    if not await _require_private(update):
        return
    query = " ".join(context.args) if context.args else ""
    if not query:
        await update.message.reply_text(
            "🔎 История продаж препарата (все накладные по нему).\n\n"
            "Примеры:\n"
            "/sales Дексатоп — все фасовки\n"
            "/sales Дексатоп 50мл — одна фасовка\n"
            "/sales Дексатоп 50мл Мустанг — только этому клиенту")
        return
    label, pids, cli_q, cands = _parse_sales_query(query)
    if not pids:
        msg = "Не понял, какой это препарат."
        if cands:
            msg += " Возможно: " + ", ".join(cands)
        msg += "\nПример: /sales Дексатоп 50мл"
        await update.message.reply_text(msg)
        return
    whs = db.visible_warehouses(actor)
    cli_ids = cli_label = None
    if cli_q:
        matches = {}
        for wh in whs:
            c = db.client_exact(wh["id"], cli_q)
            if c:
                matches[c["id"]] = c
        if not matches:
            for wh in whs:
                for c in db.fuzzy_clients(wh["id"], cli_q):
                    matches[c["id"]] = c
        names = {c["name"] for c in matches.values()}
        if not matches:
            await update.message.reply_text(
                f"Клиент «{cli_q}» не найден. Продажи по всем клиентам: "
                f"/sales {label}")
            return
        if len(names) > 1:
            await update.message.reply_text(
                "Уточните клиента, похожих несколько: "
                + ", ".join(sorted(names)[:5]))
            return
        cli_ids, cli_label = set(matches), next(iter(names))
    report = sales_history_report(
        whs, label, pids, cli_ids, cli_label,
        draft_user_id=None if is_admin(actor) else actor["id"])
    if report is None:
        await update.message.reply_text(
            f"По препарату «{label}»"
            + (f" клиенту «{cli_label}»" if cli_label else "")
            + " продаж не найдено — ни накладных, ни черновиков.")
        return
    pdf, cap = report
    fname = safe_filename(f"продажи_{label}") + ".pdf"
    await update.message.reply_document(
        document=InputFile(pdf, filename=fname), caption=cap[:1000])


# ---------- /moves — карточка движения товара по складу ----------
# Просьба владельца 18.09.2026 (инвентаризация Каракола: «куда делись 63
# Топмектин геля?»): одна карточка — все движения товара по складу с
# бегущим остатком, как оборотная ведомость в 1С.

def _moves_split_args(args: list):
    """«Каракол Топмектин гель» / «Топмектин гель Каракол» / «all Дексатоп
    50мл» → (склады|None|"all", подпись, pids). Склад ищется префиксом или
    суффиксом в 1–2 слова (warehouse_by_name прощает опечатки), остаток
    должен разобраться как препарат; без склада — (None, подпись, pids),
    команда спросит кнопками. Не поняли препарат — (None, None, None)."""
    words = [w for w in args if w.strip()]
    if not words:
        return None, None, None

    def _prod(ws):
        if not ws:
            return None
        label, pids, cli, _c = _parse_sales_query(" ".join(ws))
        if not pids or cli:      # хвост-«клиент» здесь — не разобранный мусор
            return None
        return label, pids

    # Сначала склад в одно слово: warehouse_by_name прощает опечатки, и
    # «ГЕЛЬ Каракол» двумя словами тоже похож на «Каракол» — слово товара
    # уехало бы в склад.
    for k in (1, 2):
        if len(words) <= k:
            continue
        for head, rest in ((words[:k], words[k:]), (words[-k:], words[:-k])):
            joined = " ".join(head)
            if joined.lower() == "all":
                got = _prod(rest)
                if got:
                    return "all", got[0], got[1]
                continue
            wh = db.warehouse_by_name(joined)
            if wh is None:
                continue
            got = _prod(rest)
            if got:
                return [wh], got[0], got[1]
    got = _prod(words)
    if got:
        return None, got[0], got[1]
    return None, None, None


def _moves_op_text(op, delta, data, wh_id: int, pid: int) -> str:
    """Описание строки карточки: что за операция и с кем."""
    t = op["type"]
    cli = op["client_name"] or "—"
    if t == "invoice":
        txt = f"Накладная: {cli}"
        if data.get("replaces"):
            txt += f" (замена №{data['replaces']})"
    elif t == "return":
        txt = f"Возврат от: {cli}"
    elif t == "transfer":
        others = sorted({wh for wh, _pid, _d in data.get("stock_deltas", [])
                         if wh != wh_id})
        if not others:
            txt = "Приход извне (поставка)"
        else:
            names = ", ".join((db.warehouse_by_id(w) or {"name": f"склад {w}"})["name"]
                              for w in others)
            txt = f"Перемещение из «{names}»" if delta > 0 else f"Перемещение в «{names}»"
    elif t == "writeoff":
        reason = (data.get("reason") or "").strip()
        txt = f"Списание: {reason}" if reason and reason != "не указана" else "Списание"
    elif t == "inventory":
        summ = (op["summary"] or "").lower()
        txt = "Стартовая загрузка" if ("загрузка" in summ or "стартов" in summ) \
            else "Инвентаризация"
        # Корректировка хранит «было → стало» по позиции — показываем, чтобы
        # было видно, что это пересчёт, а не движение товара
        for it in data.get("items") or []:
            if it.get("base") is None or it.get("fact") is None:
                continue
            pr = prices.match_product(str(it.get("name") or ""),
                                      str(it.get("volume") or ""))
            if pr and pr["id"] == pid:
                txt += f": было {it['base']} → стало {it['fact']}"
                break
    else:
        txt = LOG_TYPE_NAMES.get(t, t)
    if op["status"] != "done":
        txt = "ОТМЕНЕНА — " + txt
    return txt


def product_moves_rows(wh_id: int, pid: int, hide_admin: bool = False):
    """Строки карточки товара: (дата, №, операция, сотрудник, приход, расход,
    остаток после) + итоги. Бегущий остаток идёт от нуля по проведённым
    операциям; отменённые показываются, но остаток не меняют.
    hide_admin (чат склада, ревизия 18.10.2026): накладные админа по складу
    со скрытыми долгами в строки не попадают (лента и /report их не
    показывают — /moves показывал клиентов владельца); остаток и итоги
    считаются полностью, число скрытых — в tot["hidden"]."""
    rows, bal = [], 0
    n_in = n_out = n_cancel = hidden = 0
    sold = returned = written = moved_in = moved_out = arrived = 0
    for op, delta, data in db.product_moves(wh_id, pid):
        if hide_admin and _feed_muted_op(op["type"], op["user_id"], wh_id):
            if op["status"] == "done":
                bal += delta
                if delta > 0:
                    n_in += delta
                else:
                    n_out += -delta
                if op["type"] == "invoice":
                    sold += -delta
            hidden += 1
            continue
        try:
            dstr = datetime.fromisoformat(op["ts"]).strftime("%d.%m.%Y %H:%M")
        except ValueError:
            dstr = op["ts"][:16]
        live = op["status"] == "done"
        if live:
            bal += delta
            if delta > 0:
                n_in += delta
            else:
                n_out += -delta
            t = op["type"]
            if t == "invoice":
                sold += -delta
            elif t == "return":
                returned += delta
            elif t == "writeoff":
                written += -delta
            elif t == "transfer":
                others = {wh for wh, _p, _d in data.get("stock_deltas", []) if wh != wh_id}
                if not others:
                    arrived += delta
                elif delta > 0:
                    moved_in += delta
                else:
                    moved_out += -delta
        else:
            n_cancel += 1
        rows.append([dstr, str(op["id"]), _moves_op_text(op, delta, data, wh_id, pid),
                     op["user_name"] or "—",
                     str(delta) if delta > 0 else "",
                     str(-delta) if delta < 0 else "",
                     str(bal) if live else "—"])
    return rows, {"bal": bal, "n_in": n_in, "n_out": n_out, "n_cancel": n_cancel,
                  "sold": sold, "returned": returned, "written": written,
                  "moved_in": moved_in, "moved_out": moved_out, "arrived": arrived,
                  "hidden": hidden}


MOVES_MAX_ROWS = 250   # страховка от бесконечного PDF по ходовому товару


async def _moves_report(update, whs, actor, params):
    pids = [int(x) for x in (params.get("pids") or [])]
    label = params.get("label") or "товар"
    sections, caps = [], []
    for wh in whs:
        for pid in pids:
            pr = prices.BY_ID.get(pid)
            if pr is None:
                continue
            rows, tot = product_moves_rows(wh["id"], pid,
                                           hide_admin=bool(params.get("hide")))
            if not rows:
                continue
            cut = ""
            if len(rows) > MOVES_MAX_ROWS:
                cut = f" · показаны последние {MOVES_MAX_ROWS} из {len(rows)}"
                rows = rows[-MOVES_MAX_ROWS:]
            now = db.stock_qty(wh["id"], pid)
            check = "" if now == tot["bal"] else \
                f" · ⚠ по журналу {tot['bal']}, покажите Джарвису"
            parts = []
            if tot["arrived"]:
                parts.append(f"поставки +{tot['arrived']}")
            if tot["moved_in"]:
                parts.append(f"перемещено сюда +{tot['moved_in']}")
            if tot["returned"]:
                parts.append(f"возвраты +{tot['returned']}")
            if tot["sold"]:
                parts.append(f"продано −{tot['sold']}")
            if tot["moved_out"]:
                parts.append(f"перемещено отсюда −{tot['moved_out']}")
            if tot["written"]:
                parts.append(f"списано −{tot['written']}")
            other = (tot["n_in"] - tot["arrived"] - tot["moved_in"] - tot["returned"]) \
                - (tot["n_out"] - tot["sold"] - tot["moved_out"] - tot["written"])
            if other:
                parts.append(f"инвентаризации {other:+d}")
            foot = (f"Приход {tot['n_in']} · расход {tot['n_out']} · "
                    f"ОСТАТОК ПО БОТУ: {now} шт"
                    + (f" · отменённых операций: {tot['n_cancel']}" if tot["n_cancel"] else "")
                    + (f" · скрыто операций: {tot['hidden']}" if tot.get("hidden") else "")
                    + cut + check.replace("⚠", "ВНИМАНИЕ:"))
            if parts:
                foot += " · Итого: " + ", ".join(parts)
            sections.append({
                "title": f"{_base_name(pr)} {pr['volume']} — склад «{wh['name']}»",
                "headers": ["Дата", "№", "Операция", "Сотрудник", "Приход", "Расход", "Остаток"],
                "rows": rows, "widths": [24, 10, 54, 28, 19, 19, 20],
                "footer": foot})
            caps.append(f"📈 {_base_name(pr)} {pr['volume']} — «{wh['name']}»: "
                        f"+{tot['n_in']} / −{tot['n_out']}, остаток {now}"
                        + (f" ({', '.join(parts)})" if parts else "") + check)
    if not sections:
        names = ", ".join(f"«{w['name']}»" for w in whs)
        await update.message.reply_text(
            f"По «{esc(label)}» на складе {esc(names)} движений в журнале нет.",
            parse_mode="HTML")
        return
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf(
        "ДВИЖЕНИЕ ТОВАРА", f"ОсОО «ВЕТОП» · {label} · на {date_str}", sections,
        footer="Остаток — после каждой операции. ОТМЕНЕНА — операция снята "
               "(/undo или замена), остаток не меняет. Сроки партий — /expiry.")
    fname = safe_filename(f"движение_{label}") + ".pdf"
    await update.message.reply_document(
        document=InputFile(pdf, filename=fname), caption="\n".join(caps)[:1000])


async def moves_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/moves Склад Товар [фасовка] — карточка движения товара по складу
    (приход, продажи, перемещения, списания, инвентаризации с бегущим
    остатком). Без склада — кнопки выбора (правило проекта). В чате склада
    (18.09.2026, «делай» владельца) — склад этого чата, как /stock и /debts:
    пишется просто «/moves Товар», аргумент-склад игнорируется; клиенты
    склада в его ленте и так видны."""
    actor = await get_actor(update)
    if actor is None:
        return
    whs_group, in_group = await _group_only_feed_whs(update, actor)
    if in_group and not whs_group:
        return
    args = context.args or []
    whs_arg, label, pids = None, None, None
    if in_group:
        # Всё сообщение — препарат; если слово склада всё же написали,
        # разбираем как в личке, но склад берём у чата
        got = _parse_sales_query(" ".join(args)) if args else (None, None, None, [])
        if got[1] and not got[2]:
            label, pids = got[0], got[1]
    if not pids:
        whs_arg, label, pids = _moves_split_args(args)
    if not pids:
        await update.message.reply_text(
            "📈 Движение товара по складу: когда пришёл, кому продан, куда "
            "перемещён — с остатком после каждой операции.\n\n"
            "Примеры:\n"
            "/moves Каракол Топмектин гель\n"
            "/moves Дексатоп 50мл — спрошу, какой склад\n"
            "/moves all Дексатоп 50мл — по всем складам")
        return
    visible = db.visible_warehouses(actor)
    if in_group:
        whs = whs_group
    elif whs_arg == "all":
        whs = visible
    elif whs_arg:
        whs = [w for w in whs_arg if db.can_view_warehouse(actor, w["id"])]
        if not whs:
            await update.message.reply_text(
                f"Склад «{esc(whs_arg[0]['name'])}» — нет доступа.", parse_mode="HTML")
            return
    else:
        whs = visible
        if not whs:
            await update.message.reply_text("У вас нет склада. Пример: /moves Бишкек Дексатоп")
            return
        if await _maybe_ask_warehouse(update, actor, "moves",
                                      {"pids": pids, "label": label}):
            return
    await _moves_report(update, whs, actor,
                        {"pids": pids, "label": label, "hide": in_group})


def _where_box_text(pid, qty) -> str:
    """«31 кор + 20 шт» / «2 кор» / «» — коробки по вместимости прайса."""
    if qty <= 0:
        return ""
    boxes, loose, _t, _p, packs = box_breakdown([{"product_id": pid, "qty": qty}])
    if not boxes and not packs:
        return ""
    out = ([f"{boxes} кор"] if boxes else []) + ([f"{packs} пач"] if packs else [])
    return " + ".join(out) + (f" + {loose} шт" if loose else "")


def where_report_text(pids, label, whs) -> str:
    """Текст «где лежит товар»: по каждой фасовке — остаток на каждом
    складе, партии со сроками (при одной фасовке), итог по всем складам.
    Склады без остатка — прочерком, минус — с пометкой."""
    lines = [f"📍 <b>{esc(label)}</b> — где лежит", ""]
    lots = db.lots_map()
    show_batches = len(pids) == 1
    grand = 0
    for pid in pids:
        p = prices.BY_ID[pid]
        if len(pids) > 1:
            lines.append("")
            lines.append(f"<b>{esc(p['volume'])}</b>")
        total = 0
        for w in whs:
            q = db.stock_qty(w["id"], pid)
            total += q
            if q == 0:
                lines.append(f"🏬 {esc(w['name'])}: —")
                continue
            box = _where_box_text(pid, q)
            tail = f" ({box})" if box else ""
            if q < 0:
                tail = " (МИНУС! проверьте учёт)"
            lines.append(f"🏬 {esc(w['name'])}: <b>{fmt_num(q)} шт</b>{tail}")
            if show_batches and q > 0:
                parts = []
                for b in db.product_batches_of(w["id"], pid):
                    exp = b["expiry"] or "без срока"
                    lot = lots.get((pid, b["expiry"]))
                    parts.append(f"{exp} — {fmt_num(b['qty'])} шт"
                                 + (f" (серия {lot})" if lot else ""))
                if parts:
                    lines.append("   · " + ", ".join(esc(x) for x in parts))
        grand += total
        if len(whs) > 1:
            box = _where_box_text(pid, total)
            lines.append(f"Всего{' ' + esc(p['volume']) if len(pids) > 1 else ''}: "
                         f"<b>{fmt_num(total)} шт</b>" + (f" ({box})" if box else ""))
    if len(pids) > 1 and len(whs) > 1:
        lines.append("")
        lines.append(f"Итого по всем фасовкам: <b>{fmt_num(grand)} шт</b>")
    return "\n".join(lines)


async def where_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/where Товар [фасовка] — остаток одного препарата на всех доступных
    складах разом («делай» владельца 22.09.2026: «Альтопен-Форте литровый —
    остаток во всех складах»). Коротким текстом, с партиями и сроками.
    Сотруднику — его склады (просмотр /watch включён), в чате склада —
    только склад чата. Без фасовки — все фасовки препарата."""
    actor = await get_actor(update)
    if actor is None:
        return
    whs_group, in_group = await _group_only_feed_whs(update, actor)
    if in_group and not whs_group:
        return
    text = " ".join(context.args or []).strip()
    label, pids, cands = None, None, []
    if text:
        label, pids, _cli, cands = _parse_sales_query(text)
    if not pids and cands:
        await update.message.reply_text(
            f"Не понял препарат «{esc(text)}». Возможно: {esc(', '.join(cands))}.",
            parse_mode="HTML")
        return
    if not pids:
        await update.message.reply_text(
            "📍 Где лежит товар: остаток препарата на всех ваших складах, "
            "с партиями и сроками.\n\nПримеры:\n"
            "/where Альтопен-Форте 1 л\n"
            "/where Дексатоп — все фасовки")
        return
    if in_group:
        whs = whs_group
    else:
        whs = [w for w in db.visible_warehouses(actor) if not is_training_wh(w)] \
            or db.visible_warehouses(actor)
    if not whs:
        await update.message.reply_text("У вас нет склада.")
        return
    await update.message.reply_text(where_report_text(pids, label, whs),
                                    parse_mode="HTML")


def _overdue_caption(min_days, found, total, grew_n, grew_total) -> str:
    parts = []
    if found:
        parts.append(f"⏰ Не платили {min_days}+ дней: {found} клиентов, "
                     f"зависло {money(total)}")
    if grew_n:
        parts.append(f"📈 Растущие долги: {grew_n} клиентов, "
                     f"+{money(grew_total)} за {DEBT_GROWTH_DAYS} дн.")
    return "\n".join(parts)


async def send_debt_alerts(bot):
    """Еженедельное напоминание о старых долгах PDF-файлом:
    админу — все склады, сотруднику — свои."""
    report = overdue_report(db.all_warehouses(), DEBT_ALERT_DAYS)
    if report:
        pdf, found, total, grew_n, grew_total = report
        try:
            await bot.send_document(
                ADMIN_ID, document=InputFile(pdf, filename=overdue_filename()),
                caption=_overdue_caption(DEBT_ALERT_DAYS, found, total,
                                         grew_n, grew_total))
        except Exception as e:
            log.warning("Не удалось отправить напоминание админу: %s", e)
    for u in db.list_users():
        if u["id"] == ADMIN_ID:
            continue
        report = overdue_report(debt_whs_for(u, db.visible_warehouses(u)),
                                DEBT_ALERT_DAYS)
        if not report:
            continue
        pdf, found, total, grew_n, grew_total = report
        try:
            await bot.send_document(
                u["id"], document=InputFile(pdf, filename=overdue_filename()),
                caption=_overdue_caption(DEBT_ALERT_DAYS, found, total,
                                         grew_n, grew_total)
                        + "\nПора напомнить клиентам об оплате 📞")
        except Exception as e:
            log.warning("Не удалось отправить напоминание %s: %s", u["name"], e)


def expiry_alert_report(warehouses):
    """PDF «Сроки на исходе»: просроченные партии (кандидаты на списание)
    и партии, истекающие в ближайшие 3 месяца (продавать первыми).
    Учебные склады пропускаются. None — тревожиться не о чем."""
    now = datetime.now(BISHKEK)
    soon = now + timedelta(days=92)
    sections = []
    tot_expired = tot_soon = 0
    for wh in warehouses:
        if is_training_wh(wh):
            continue
        rows, n_expired, n_soon = [], 0, 0
        for r in db.expiry_list(wh["id"]):
            if r["qty"] <= 0 or not r["expiry"]:
                continue
            d = _expiry_key_to_date(r["expiry"])
            if d is None or d > soon:
                continue
            p = prices.BY_ID.get(r["product_id"])
            label = (p["name"].split("(")[0].strip() if p
                     else f"товар №{r['product_id']}")
            volume = p["volume"] if p else ""
            if d <= now:
                status = "ПРОСРОЧЕНО — списать"
                n_expired += 1
            else:
                status = "продавать первым"
                n_soon += 1
            rows.append([r["expiry"], label, volume, f"{r['qty']} шт", status])
        if rows:
            sections.append({
                "title": f"Склад «{wh['name']}»",
                "headers": ["Срок", "Товар", "Фасовка", "Кол-во", "Что делать"],
                "rows": rows, "widths": [22, 62, 24, 20, 39], "numbered": True,
                "footer": f"Просрочено: {n_expired} · истекает скоро: {n_soon}",
            })
            tot_expired += n_expired
            tot_soon += n_soon
    if not sections:
        return None
    date_str = now.strftime("%d.%m.%Y")
    pdf = generate_report_pdf(
        "СРОКИ НА ИСХОДЕ",
        f"ОсОО «ВЕТОП» · просрочка и ближайшие 3 месяца · на {date_str}",
        sections,
        footer=f"ИТОГО: просрочено {tot_expired} партий · на исходе {tot_soon}")
    return pdf, tot_expired, tot_soon


async def send_expiry_alerts(bot):
    """Еженедельно админу: что просрочено и что продавать первым."""
    report = expiry_alert_report(db.all_warehouses())
    if not report:
        return
    pdf, n_expired, n_soon = report
    date_str = datetime.now(BISHKEK).strftime("%d%m%Y")
    caption = "📅 Сроки годности на исходе"
    if n_expired:
        caption += f"\n‼️ Просрочено: {n_expired} партий — спишите («спиши …»)"
    if n_soon:
        caption += f"\n⚠️ Истекают в 3 месяца: {n_soon} партий — продавать первыми"
    try:
        await bot.send_document(
            ADMIN_ID, document=InputFile(pdf, filename=f"сроки_тревога_{date_str}.pdf"),
            caption=caption)
    except Exception as e:
        log.warning("Не удалось отправить тревогу о сроках: %s", e)


async def send_forecast_alert(bot):
    """Понедельник, админу: сводный /forecast по всем настоящим складам
    (05.09.2026, «1-2» владельца — прогноз как еженедельный инструмент
    снабжения). Нечего показывать — тишина."""
    whs = [w for w in db.all_warehouses() if not is_training_wh(w)]
    report = build_forecast_report(whs)
    if not report:
        return
    pdf, caption = report
    date_str = datetime.now(BISHKEK).strftime("%d%m%Y")
    try:
        await bot.send_document(
            ADMIN_ID, document=InputFile(pdf, filename=f"прогноз_{date_str}.pdf"),
            caption=("📦 Еженедельный прогноз снабжения\n" + caption)[:1000])
    except Exception as e:
        log.warning("Не удалось отправить еженедельный прогноз: %s", e)


def build_order_report(warehouses, horizon=None):
    """Заявка поставщику PDF-файлом: чего и сколько заказать, чтобы
    хватило на horizon дней по скорости продаж последних ORDER_WINDOW дней.
    Остатки и продажи выбранных складов СКЛАДЫВАЮТСЯ (завод один на всех):
    заказ = скорость × горизонт − остаток, округлённый вверх до целых
    коробок (box из прайса), сумма — по закупу в сомах (buy_som_map,
    секрет владельца). Товар с нулевым остатком без продаж за окно не
    показывается. None — заказывать нечего.
    Возвращает (pdf, подпись-итог)."""
    horizon = horizon or ORDER_HORIZON
    sold_all = sales_by_warehouse(ORDER_WINDOW)
    sold_long_all = sales_by_warehouse(ORDER_LONG_WINDOW)
    stock_total, sold_total, sold_long, seen = {}, {}, {}, set()
    for wh in warehouses:
        for pid, q in db.stock_map(wh["id"]).items():
            seen.add(pid)                 # товар когда-то был на складе
            stock_total[pid] = stock_total.get(pid, 0) + max(q, 0)   # минус склада — не запас
        for pid, q in sold_all.get(wh["id"], {}).items():
            sold_total[pid] = sold_total.get(pid, 0) + q
        for pid, q in sold_long_all.get(wh["id"], {}).items():
            sold_long[pid] = sold_long.get(pid, 0) + q
    bmap = buy_som_map()
    rows, no_data = [], []
    for p in prices.PRICE_LIST_DATA:
        sold = sold_total.get(p["id"], 0)
        have = max(stock_total.get(p["id"], 0), 0)   # минус — ошибка учёта, не запас
        long_fallback = False
        if sold > 0:
            per_day = sold / ORDER_WINDOW
        else:
            # Товара не было на складе — продаж за окно нет, но заказывать
            # его надо в первую очередь (замечание владельца 17.09.2026:
            # «бот не видит закончившиеся позиции»). Скорость — нижняя
            # граница по продажам за ORDER_LONG_WINDOW дней.
            ls = sold_long.get(p["id"], 0)
            if ls <= 0:
                if have <= 0 and p["id"] in seen:
                    no_data.append(f"{p['name'].split('(')[0].strip()} {p['volume']}")
                continue
            per_day = ls / ORDER_LONG_WINDOW
            long_fallback = True
        need = per_day * horizon - have
        if need <= 0:
            continue
        box = p.get("box") or 0
        if box:
            boxes = int(math.ceil(need / box))
            order_qty = boxes * box
        else:
            boxes, order_qty = None, int(math.ceil(need))
        days_left = have / per_day if per_day else 0
        cost = bmap.get(p["id"])
        rows.append((days_left, p, have, sold, order_qty, boxes, cost,
                     sold_long.get(p["id"], 0) if long_fallback else None))
    if not rows and not no_data:
        return None
    out, n_boxes, total_cost, no_buy, n_long = [], 0, 0.0, 0, 0
    for days_left, p, have, sold, order_qty, boxes, cost, ls in sorted(rows, key=lambda r: r[0]):
        label = p["name"].split("(")[0].strip()
        if cost is None:
            no_buy += 1
            cost_txt = "—"
        else:
            total_cost += cost * order_qty
            cost_txt = fmt_num(cost * order_qty)
        n_boxes += boxes or 0
        if ls is not None:
            n_long += 1
            sold_txt = f"0 (за {ORDER_LONG_WINDOW} дн.: {fmt_num(ls)})"
            left_txt = "ЗАКОНЧИЛСЯ" if have <= 0 else f"≈{int(days_left)} дн."
        else:
            sold_txt = f"{fmt_num(sold)} шт"
            left_txt = f"≈{int(days_left)} дн."
        out.append([label, p["volume"], f"{fmt_num(have)} шт", sold_txt, left_txt,
                    f"{fmt_num(order_qty)} шт" + (f" ({boxes} кор)" if boxes else ""),
                    cost_txt])
    names = ", ".join(f"«{w['name']}»" for w in warehouses)
    footer = (f"Позиций: {len(out)} · коробок: {n_boxes} · закуп ≈ "
              f"{money(total_cost)}")
    if no_buy:
        footer += f" (без закупочной цены: {no_buy} поз.)"
    if n_long:
        footer += (f". Без продаж за {ORDER_WINDOW} дн. — {n_long} поз.: товара не "
                   f"было, скорость взята по продажам за {ORDER_LONG_WINDOW} дн. "
                   f"(нижняя граница — реальный спрос может быть выше)")
    if no_data:
        shown = no_data[:20]
        more = f" и ещё {len(no_data) - 20}" if len(no_data) > 20 else ""
        footer += (f". НЕТ В НАЛИЧИИ и продаж не было {ORDER_LONG_WINDOW} дн. "
                   f"(решайте сами): " + ", ".join(shown) + more)
    if not out:
        out = [["—", "", "", "", "", "", ""]]
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf(
        "ЗАЯВКА ПОСТАВЩИКУ",
        f"ОсОО «ВЕТОП» · чтобы хватило на {horizon} дн. (по продажам "
        f"последних {ORDER_WINDOW} дн., округлено до целых коробок) · "
        f"на {date_str}",
        [{"title": f"Склады: {names}",
          "headers": ["Товар", "Фасовка", "Остаток", f"Продано за {ORDER_WINDOW} дн.",
                      "Хватит на", "Заказать", "Закуп, сом"],
          "rows": out, "widths": [36, 20, 19, 22, 17, 28, 17],
          "numbered": True, "footer": footer}])
    return pdf, (f"📦 Заявка поставщику на {horizon} дн. ({names}): "
                 f"{len(rows)} поз., {n_boxes} кор., закуп ≈ {money(total_cost)}"
                 + (f"; без закупочной цены: {no_buy} поз." if no_buy else "")
                 + (f"\n‼️ Закончившихся (по продажам за {ORDER_LONG_WINDOW} дн.): {n_long}"
                    if n_long else "")
                 + (f"\n❓ Нет в наличии, продаж давно нет: {len(no_data)} поз. — в подвале"
                    if no_data else "")
                 + f"\nДругой горизонт: /order {horizon * 2}. "
                 "Что и где лежит: /forecast.")


async def order_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/order [Склад|all] [дней] — заявка поставщику (только админ, личка:
    в ней закупочные цены)."""
    actor = await _require_admin(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    horizon, wh_words = None, []
    for w in (context.args or []):
        if w.isdigit():
            horizon = max(7, min(365, int(w)))
        else:
            wh_words.append(w)
    arg = " ".join(wh_words).strip()
    params = {"horizon": horizon}
    if arg and arg.lower() != "all":
        wh = db.warehouse_by_name(arg)
        if wh is None:
            await update.message.reply_text(f"Склад «{esc(arg)}» не найден.",
                                            parse_mode="HTML")
            return
        whs = [wh]
    else:
        whs = [w for w in db.visible_warehouses(actor) if not is_training_wh(w)]
        if not arg and await _maybe_ask_warehouse(update, actor, "order", params):
            return
    await _order_report(update, whs, actor, params)


async def _order_report(update, whs, actor, params):
    horizon = params.get("horizon") or ORDER_HORIZON
    report = build_order_report(whs, horizon)
    if report is None:
        await update.message.reply_text(
            f"✅ Заказывать нечего: по продажам последних {ORDER_WINDOW} дн. "
            f"всего хватит более чем на {horizon} дней.")
        return
    pdf, caption = report
    date_str = datetime.now(BISHKEK).strftime("%d%m%Y")
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"заявка_поставщику_{date_str}.pdf"),
        caption=caption[:1000])


async def send_backup(bot):
    """Копия базы админу в личку."""
    import tempfile
    stamp = datetime.now(BISHKEK).strftime("%d%m%Y_%H%M")
    path = os.path.join(tempfile.gettempdir(), f"vetop_backup_{stamp}.db")
    try:
        db.backup_to(path)
        with open(path, "rb") as f:
            await bot.send_document(
                ADMIN_ID,
                document=InputFile(f, filename=f"vetop_backup_{stamp}.db"),
                caption=("💾 Резервная копия базы. Храните — если что-то случится "
                         "с сервером, по этому файлу восстановим весь учёт."))
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


INTEGRITY_HOUR = int(os.environ.get("INTEGRITY_HOUR", "3"))
INTEGRITY_MINUTE = 30


def integrity_report_text(problems) -> str:
    """Текст тревоги о расхождениях учёта (пусто — всё сошлось)."""
    if not problems:
        return ""
    names = {w["id"]: w["name"] for w in db.all_warehouses()}
    lines = [f"🩺 <b>Самопроверка учёта</b>: найдено {len(problems)} "
             f"расхождени{'е' if len(problems) == 1 else 'й'}", ""]
    for wh, pid, text in problems[:40]:
        where = ""
        if wh is not None:
            where = f"«{esc(names.get(wh, wh))}»"
        if pid is not None:
            p = prices.BY_ID.get(pid)
            where += (f" {esc(prices._base_name(p['name']).upper())} "
                      f"{esc(p['volume'])}" if p else f" товар #{pid}")
        lines.append(f"• {where}: {esc(text)}".replace("• :", "•"))
    if len(problems) > 40:
        lines.append(f"… и ещё {len(problems) - 40}")
    lines.append("")
    lines.append("Что смотреть: /expiry Склад (призраки → «исправь срок …»), "
                 "/moves Склад Товар (откуда расхождение), /cash. "
                 "Не сходится — покажите Джарвису.")
    return "\n".join(lines)


async def send_integrity_alert(bot) -> bool:
    problems = db.integrity_check()
    text = integrity_report_text(problems)
    if not text:
        return False
    await send_long_bot(bot, ADMIN_ID, text)
    return True


async def integrity_loop(app):
    """Каждую ночь после бэкапа — сверка учёта, тревога только при
    расхождениях (25.09.2026). Догон — в любое время того же дня."""
    await _daily_loop(app, "самопроверка учёта", "integrity", INTEGRITY_HOUR,
                      INTEGRITY_MINUTE, lambda a: send_integrity_alert(a.bot),
                      catchup_hours=24)


async def check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/check — самопроверка учёта прямо сейчас (админ, личка — в тексте
    минусовые кассы сотрудников)."""
    if await _require_admin(update) is None:
        return
    if not await _require_private(update):
        return
    text = integrity_report_text(db.integrity_check())
    if not text:
        await update.message.reply_text(
            "✅ Учёт сходится: остатки = журнал, партии = остатки, "
            "призраков, минусов «без срока» и минусовых касс нет.")
        return
    await send_long(update.message, text)


async def _backup_job(app):
    await send_backup(app.bot)
    db.pending_cleanup(time.time())   # протухшие снимки заявок


async def daily_backup_loop(app):
    """Ежедневный бэкап базы админу (догон — в любое время того же дня)."""
    await _daily_loop(app, "ежедневный бэкап", "backup", BACKUP_HOUR, 0,
                      _backup_job, catchup_hours=24)


EXPORT_PERIODS = {
    "день": (0, "за сегодня"), "сегодня": (0, "за сегодня"),
    "неделя": (6, "за 7 дней"), "неделю": (6, "за 7 дней"),
    "месяц": (29, "за 30 дней"),
    "все": (3650, "за всё время"), "всё": (3650, "за всё время"),
}


async def export_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    days_back, label = EXPORT_PERIODS["месяц"]
    if context.args:
        key = context.args[0].lower()
        if key in EXPORT_PERIODS:
            days_back, label = EXPORT_PERIODS[key]
        else:
            await update.message.reply_text(
                "Использование: /export [день|неделя|месяц|все]")
            return
    await context.bot.send_chat_action(chat_id=update.effective_chat.id,
                                       action="upload_document")
    import export_xlsx
    start = (datetime.now(BISHKEK) - timedelta(days=days_back)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    xlsx = export_xlsx.build_export(start.isoformat(timespec="seconds"), label)
    filename = f"экспорт_ВЕТОП_{datetime.now(BISHKEK).strftime('%d%m%Y')}.xlsx"
    await update.message.reply_document(
        document=InputFile(xlsx, filename=filename),
        caption=f"📊 Экспорт {label}: операции, долги, остатки, кассы")


ONEC_MONTH_RE = re.compile(r"^(\d{1,2})[./](\d{4})$")


def _onec_period(word: str, now):
    """Период выгрузки для 1С: слово (день/неделя/месяц/все), число дней
    («90») или календарный месяц «09.2026». -> (start, end|None, подпись)."""
    w = word.lower()
    m = ONEC_MONTH_RE.match(w)
    if m and 1 <= int(m.group(1)) <= 12:
        mo, yr = int(m.group(1)), int(m.group(2))
        start = now.replace(year=yr, month=mo, day=1, hour=0, minute=0,
                            second=0, microsecond=0)
        end = (start.replace(year=yr + 1, month=1) if mo == 12
               else start.replace(month=mo + 1))
        return start, end, f"за {mo:02d}.{yr}"
    if w in EXPORT_PERIODS:
        days, label = EXPORT_PERIODS[w]
    elif w.isdigit() and 1 <= int(w) <= 3650:
        days, label = int(w) - 1, f"за {int(w)} дн."
    else:
        return None
    start = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0,
                                                 microsecond=0)
    return start, None, label


async def to1c_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/to1c [период] [Склад | Клиент] — Excel для переноса в 1С (просьба
    владельца 10.11.2026: накладные вносились в 1С вручную по PDF из чата).
    Листы повторяют документы 1С. Только админ, только личка."""
    actor = await _require_admin(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    usage = ("Выгрузка для 1С:\n"
             "/to1c — все склады за 30 дней\n"
             "/to1c Бишкек неделя — склад за период\n"
             "/to1c Кабылбеков Тыныбек все — один клиент\n"
             "Период: день, неделя, месяц, все, число дней (90) "
             "или месяц 09.2026")
    args = list(context.args or [])
    now = datetime.now(BISHKEK)
    period = _onec_period("месяц", now)
    for i in (len(args) - 1, 0):
        if 0 <= i < len(args):
            got = _onec_period(args[i], now)
            if got:
                period = got
                args.pop(i)
                break
    start, end, label = period
    name = " ".join(args).strip()
    wh_ids, client, scope = None, None, "все склады"
    if name and name.lower() not in ("all", "все"):
        # Одно слово — сначала склад («Бишкек» есть и в именах клиентов);
        # несколько слов — сначала точный клиент («Ден Каракол» похож на
        # склад Каракол), потом склад («Кара Балта»).
        wh = cwh = None
        if len(args) == 1:
            wh = db.warehouse_by_name(name)
        else:
            client, cwh = find_client_visible(actor, name)
            if client is None and len(args) == 2:
                wh = db.warehouse_by_name(name)
        if wh is not None:
            wh_ids, scope = [wh["id"]], f"склад {wh['name']}"
        else:
            if client is None:
                client, cwh = find_client_visible(actor, name)
            if client is None:
                cands = {}
                for w in db.visible_warehouses(actor):
                    for x in db.fuzzy_clients(w["id"], name):
                        cands[x["id"]] = (x, w)
                if len(cands) == 1:
                    client, cwh = next(iter(cands.values()))
                else:
                    msg = f"❌ «{esc(name)}» — не склад и не клиент."
                    if cands:
                        msg += "\nВозможно: " + ", ".join(
                            esc(f"{x['name']} ({w['name']})")
                            for x, w in list(cands.values())[:5])
                    await update.message.reply_text(msg + "\n\n" + esc(usage),
                                                    parse_mode="HTML")
                    return
            wh_ids, scope = [cwh["id"]], f"{client['name']} ({cwh['name']})"
    await context.bot.send_chat_action(chat_id=update.effective_chat.id,
                                       action="upload_document")
    import export_xlsx
    xlsx, n = export_xlsx.build_1c(
        start.isoformat(timespec="seconds"),
        end.isoformat(timespec="seconds") if end else None,
        wh_ids=wh_ids, client_id=client["id"] if client else None,
        skip_wh_ids=training_wh_ids())
    if not (n["inv"] or n["pay"] or n["ret"] or n["wo"] or n["tr"]):
        await update.message.reply_text(
            f"За период ({label}) по «{scope}» документов нет.\n\n{usage}")
        return
    tag = safe_filename(client["name"] if client else scope)
    filename = f"для_1С_{tag}_{now.strftime('%d%m%Y')}.xlsx"
    lines = [f"📒 Для 1С — {esc(scope)}, {label}",
             f"• расходных накладных: {n['inv']} на {money(n['inv_sum'])} сом",
             f"• поступлений в кассу: {n['pay']} на {money(n['pay_sum'])} сом"]
    if n["ret"]:
        lines.append(f"• возвратов: {n['ret']} на {money(n['ret_sum'])} сом")
    if n["wo"]:
        lines.append(f"• списаний: {n['wo']}")
    if n["tr"]:
        lines.append(f"• перемещений и приходов: {n['tr']}")
    lines.append("Лист «Сверка долгов»: впишите долг из 1С — разница "
                 "посчитается сама.")
    await update.message.reply_document(
        document=InputFile(xlsx, filename=filename),
        caption="\n".join(lines), parse_mode="HTML")


async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/history — Excel: движение и продажи ВСЕХ товаров по дням и месяцам
    (просьба владельца 18.09.2026 — файл для разбора спроса и планирования
    закупок в Китае). Только админ, только личка: закупочные решения и
    продажи по всем складам."""
    if await _require_admin(update) is None:
        return
    if not await _require_private(update):
        return
    await context.bot.send_chat_action(chat_id=update.effective_chat.id,
                                       action="upload_document")
    import export_xlsx
    xlsx = export_xlsx.build_history(training_wh_ids=training_wh_ids())
    filename = f"история_ВЕТОП_{datetime.now(BISHKEK).strftime('%d%m%Y')}.xlsx"
    await update.message.reply_document(
        document=InputFile(xlsx, filename=filename),
        caption="📈 История движения товара: продажи по месяцам и дням, все "
                "движения, остатки со скоростью продаж — по всем складам. "
                "Скиньте файл Джарвису для разбора.")


async def rate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Настройки закупа: курс, накладные расходы, сколько цен задано."""
    if await _require_admin(update) is None:
        return
    if not await _require_private(update):
        return
    rate, mk = usd_rate(), buy_markup_pct()
    n_som, n_usd = len(db.products_buy_som_map()), len(db.products_buy_map())
    total = len(prices.PRICE_LIST_DATA)
    lines = [
        f"💱 Курс: <b>{fmt_usd(rate) if rate else 'не задан'}</b> сом/$",
        f"📦 Накладные расходы на закуп: <b>+{fmt_usd(mk)}%</b> "
        f"(только для цен в долларах)",
        f"📥 Себестоимость известна: <b>{len(buy_som_map())}</b> из {total} товаров",
        f"   • в сомах (по приходным накладным): {n_som}",
        f"   • в долларах (по курсу): {n_usd}",
        "",
        "Изменить фразой: «курс 88», «накладные расходы 10%»,",
        "«закупочная цена Дексатоп 50мл 41 сом» (в сомах — фиксируется)",
        "или «... 0.47» (в долларах — считается по курсу).",
        "Отчёты: /margin, /stockcost, /money, история — /buylog",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def stockcost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Остатки складов в закупочных ценах (только админ): /stockcost [Склад]."""
    actor = await _require_admin(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    bmap = buy_som_map()
    if not bmap:
        await update.message.reply_text(
            "Курс доллара не задан — напишите «курс 87.5» (см. /rate).")
        return
    arg = " ".join(context.args).strip() if context.args else ""
    if arg and arg.lower() != "all":
        wh = db.warehouse_by_name(arg)
        if wh is None:
            await update.message.reply_text(f"Склад «{esc(arg)}» не найден.",
                                            parse_mode="HTML")
            return
        whs = [wh]
    else:
        # Учебный полигон — не настоящие деньги: в сводный отчёт не входит
        # (посмотреть его можно явно: /stockcost Учебный).
        whs = [w for w in db.visible_warehouses(actor) if not is_training_wh(w)]
        if not arg and await _maybe_ask_warehouse(update, actor, "stockcost"):
            return
    await _stockcost_report(update, whs, actor, {})


async def _stockcost_report(update, whs, actor, params):
    bmap = buy_som_map()
    if not bmap:
        await update.message.reply_text(
            "Курс доллара не задан — напишите «курс 87.5» (см. /rate).")
        return
    sections, summary = [], []
    g_buy = g_sale = 0.0
    for wh in whs:
        stock = db.stock_map(wh["id"])
        rows, t_buy, t_sale, unknown = [], 0.0, 0.0, 0

        def add_row(pid, name, volume, price, qty):
            nonlocal t_buy, t_sale, unknown
            sale = qty * price
            t_sale += sale
            b = bmap.get(pid)
            short = f"{pid}. {name.split('(')[0].strip()}"
            if b is None:
                unknown += 1
                rows.append([short, volume, qty, "—", "—", money(sale)])
                return
            t_buy += qty * b
            rows.append([short, volume, qty, fmt_num(b), money(qty * b),
                         money(sale)])

        seen = set()
        for p in prices.PRICE_LIST_DATA:
            # Минусовые остатки тоже показываем: они уменьшают реальную
            # стоимость склада, скрывать их — завышать итог (аудит 02.08.2026).
            qty = stock.get(p["id"], 0)
            seen.add(p["id"])
            if qty != 0:
                add_row(p["id"], p["name"], p["volume"], p["price"], qty)
        for pid, qty in sorted(stock.items()):
            # Товар, выведенный из прайса, с остатком — как в Excel-экспорте.
            if qty != 0 and pid not in seen:
                row = db.connect().execute(
                    "SELECT name, volume, price FROM products WHERE id=?",
                    (pid,)).fetchone()
                add_row(pid, (row["name"] + " (вне прайса)") if row
                        else f"товар №{pid} (вне прайса)", row["volume"] if row else "",
                        row["price"] if row else 0, qty)
        if not rows:
            summary.append(f"🏬 «{wh['name']}»: пусто")
            continue
        foot = (f"Закуп: {money(t_buy)} · Продажа: {money(t_sale)} · "
                f"Потенциальная наценка: {money(t_sale - t_buy)}")
        if unknown:
            foot += f" · без закупа: {unknown} поз. (не в сумме закупа)"
        sections.append({
            "title": f"Склад «{wh['name']}»",
            "headers": ["Товар", "Фасовка", "Остаток", "Закуп/шт",
                        "Сумма закуп", "Сумма продажа"],
            "rows": rows, "widths": [58, 22, 17, 19, 28, 28],
            "footer": foot,
        })
        summary.append(f"🏬 «{wh['name']}»: закуп {money(t_buy)}, "
                       f"продажа {money(t_sale)}")
        g_buy += t_buy
        g_sale += t_sale
    if not sections:
        await update.message.reply_text("\n".join(summary) or "Склады пусты.")
        return
    footer = (f"ВСЕГО: закуп {money(g_buy)} · продажа {money(g_sale)} · "
              f"наценка {money(g_sale - g_buy)}") if len(sections) > 1 else ""
    if len(whs) > 1:
        summary.append(f"💰 Всего по закупу: {money(g_buy)}")
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf(
        "ОСТАТКИ ПО ЗАКУПОЧНЫМ ЦЕНАМ",
        f"ОсОО «ВЕТОП» · на {date_str} · курс {fmt_usd(usd_rate())} сом/$"
        + (f" · накладные +{fmt_usd(buy_markup_pct())}%" if buy_markup_pct() else ""),
        sections, footer=footer)
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"закуп_остатки_{date_str.replace('.', '')}.pdf"),
        caption="\n".join(summary))


def _som_kop(v) -> str:
    """Сомы С КОПЕЙКАМИ: закупочные цены — 73,10, а не «73 сом»
    (money() округляет до целых, в закупе это заметная потеря)."""
    return f"{v:,.2f}".replace(",", "'").replace(".", ",")


def _buylog_rows(pid):
    """История закупок товара из реестра 1С: [(дата, документ, поставщик,
    кол-во, цена, изменение к прошлой закупке в %)]."""
    import buy_registry_data
    rows = buy_registry_data.BUY_HISTORY.get(pid) or []
    out, prev = [], None
    for date, doc, sup, qty, price in rows:
        delta = None if prev in (None, 0) else (price - prev) / prev * 100
        out.append((date, doc, sup, qty, price, delta))
        prev = price
    return out


async def buylog_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """История закупочных цен (только админ): /buylog [Препарат [фасовка]].
    Данные — реестр приходных накладных 1С за 2021–2026 (файл владельца
    21.08.2026). Без аргумента — сводка по всем товарам: последняя цена
    и рост с первой закупки."""
    if await _require_admin(update) is None:
        return
    if not await _require_private(update):
        return
    import buy_registry_data
    arg = " ".join(context.args).strip() if context.args else ""
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    if arg:
        # Препарат (+ фасовка) — как в /sales: длиннейший префикс слов
        pid = None
        words = arg.split()
        for cut in range(len(words), 0, -1):
            p = prices.match_product(" ".join(words[:cut]),
                                     " ".join(words[cut:]))
            if p is not None:
                pid = p["id"]
                break
        if pid is None:
            # «/buylog Паробакт» у товара с одной фасовкой (18.10.2026)
            _lbl, pids2, cli2, _c2 = _parse_sales_query(arg)
            if pids2 and len(pids2) == 1 and not cli2:
                pid = pids2[0]
        if pid is None:
            first = arg.split()[0].lower()
            vols = [p2["volume"] for p2 in prices.PRICE_LIST_DATA
                    if p2["name"].split()[0].lower() == first]
            hint = (f" Фасовки этого товара: {', '.join(vols)}." if vols else "")
            await update.message.reply_text(
                f"Не нашёл товар «{esc(arg)}» в прайсе.{esc(hint)} Напишите "
                "название и фасовку — например: /buylog Дексатоп 50 мл\n"
                "Или /buylog без аргументов — сводка по всем.",
                parse_mode="HTML")
            return
        rows = _buylog_rows(pid)
        p = prices.BY_ID[pid]
        label = f"{p['name'].split('(')[0].strip()} {p['volume']}"
        if not rows:
            await update.message.reply_text(
                f"По «{esc(label)}» закупок в реестре нет.", parse_mode="HTML")
            return
        table = [[d, doc, sup, fmt_num(q), _som_kop(pr),
                  ("—" if dl is None else f"{dl:+.1f}%")]
                 for d, doc, sup, q, pr, dl in rows]
        first, last = rows[0][4], rows[-1][4]
        grow = (last - first) / first * 100 if first else 0
        pdf = generate_report_pdf(
            "ИСТОРИЯ ЗАКУПОЧНЫХ ЦЕН", f"ОсОО «ВЕТОП» · {label} · на {date_str}",
            [{"title": label,
              "headers": ["Дата", "Накладная", "Поставщик", "Кол-во",
                          "Цена, сом", "Изм."],
              "rows": table, "widths": [26, 26, 48, 22, 28, 22],
              "footer": f"Закупок: {len(rows)} · первая {_som_kop(first)} → "
                        f"последняя {_som_kop(last)} сом ({grow:+.1f}%)"}],
            footer="Источник: реестр приходных накладных 1С, цены без НДС")
        await update.message.reply_document(
            document=InputFile(pdf, filename=(
                f"закуп_{safe_filename(label)}.pdf")),
            caption=(f"📥 <b>{esc(label)}</b>: закупок {len(rows)}, "
                     f"последняя — {_som_kop(last)} сом ({rows[-1][0]})\n"
                     f"С первой закупки: {grow:+.1f}%"),
            parse_mode="HTML")
        return
    # Сводка по всем товарам
    rows, grown = [], 0
    for p in prices.PRICE_LIST_DATA:
        h = _buylog_rows(p["id"])
        if not h:
            continue
        first, last = h[0][4], h[-1][4]
        grow = (last - first) / first * 100 if first else 0
        if grow > 0:
            grown += 1
        rows.append([f"{p['id']}. {p['name'].split('(')[0].strip()}",
                     p["volume"], str(len(h)), h[-1][0], _som_kop(last),
                     f"{grow:+.1f}%"])
    if not rows:
        await update.message.reply_text("Реестр закупок пуст.")
        return
    n_inv = len({(d, doc) for pid in buy_registry_data.BUY_HISTORY
                 for d, doc, *_ in buy_registry_data.BUY_HISTORY[pid]})
    pdf = generate_report_pdf(
        "ЗАКУПОЧНЫЕ ЦЕНЫ — СВОДКА", f"ОсОО «ВЕТОП» · на {date_str}",
        [{"title": "Последняя цена закупки и рост с первой",
          "headers": ["Товар", "Фасовка", "Закупок", "Последняя",
                      "Цена, сом", "Рост"],
          "rows": rows, "widths": [56, 22, 20, 26, 26, 22],
          "footer": f"Товаров: {len(rows)} · подорожали с первой закупки: "
                    f"{grown} · накладных в реестре: {n_inv}"}],
        footer="Источник: реестр приходных накладных 1С (2021–2026), "
               "цены без НДС. Подробно по товару: /buylog Дексатоп 50 мл")
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"закуп_история_{date_str.replace('.', '')}.pdf"),
        caption=(f"📥 История закупок: {len(rows)} товаров, {n_inv} накладных.\n"
                 f"Подробно по одному: <code>/buylog Дексатоп 50 мл</code>"),
        parse_mode="HTML")


def _quality_stats(start_iso: str):
    """Цифры для /quality по журналу операций с даты.

    Возвращает (per, redos, undone):
    per: {user_id: счётчики} — только проведённые операции;
    redos: [(автор, клиент, старая_сумма, новая_сумма, №старой, №новой)] —
      переделки накладных (сторно + новая). Новые замены находятся по
      метке data.replaces; старые (до метки) — эвристикой: отменённая
      накладная + следующая проведённая тому же клиенту в течение суток;
    undone: {user_id: n} — операции, отменённые БЕЗ замены (/undo)."""
    ops = db.operations_all_since(start_iso)
    per, redos, undone = {}, [], {}
    replaced_ids = set()

    def rec(uid):
        return per.setdefault(uid, {
            "ops": 0, "n_inv": 0, "sum_inv": 0.0, "inv_pay_now": 0,
            "n_pay": 0, "sum_pay": 0.0, "n_hand": 0, "sum_hand": 0.0,
            "n_other": 0})

    def _client_of(op, data):
        if op["client_id"]:
            c = db.client_get(op["client_id"])
            if c:
                return c["name"]
        m = re.match(r"Накладная:\s*(.+?)\s+—", str(op["summary"] or ""))
        return m.group(1) if m else "?"

    parsed = []
    for op in ops:
        try:
            data = json.loads(op["data"])
        except (ValueError, TypeError):
            data = {}
        parsed.append((op, data))
        if op["status"] == "done" and data.get("replaces"):
            replaced_ids.add(data["replaces"])
    by_id = {op["id"]: (op, d) for op, d in parsed}
    # Эвристика для старых замен (до метки replaces): отменённая накладная,
    # следом — проведённая тому же клиенту в течение суток.
    for op, data in parsed:
        if op["type"] != "invoice" or op["status"] != "cancelled" \
                or op["id"] in replaced_ids:
            continue
        for op2, d2 in parsed:
            if (op2["id"] > op["id"] and op2["type"] == "invoice"
                    and op2["status"] == "done"
                    and op2["client_id"] == op["client_id"]
                    and op["client_id"] is not None
                    and not d2.get("replaces")):
                try:
                    dt = (datetime.fromisoformat(op2["ts"])
                          - datetime.fromisoformat(op["ts"])).total_seconds()
                except ValueError:
                    break
                if dt <= 86400:
                    d2["replaces"] = op["id"]      # локально, не в базу
                    replaced_ids.add(op["id"])
                break
    for op, data in parsed:
        uid = op["user_id"]
        if op["status"] == "cancelled":
            if op["id"] not in replaced_ids:
                undone[uid] = undone.get(uid, 0) + 1
            continue
        r = rec(uid)
        r["ops"] += 1
        if op["type"] == "invoice":
            r["n_inv"] += 1
            r["sum_inv"] += float(data.get("total") or 0)
            if float(data.get("payment") or 0) > 0:
                r["inv_pay_now"] += 1
            old_id = data.get("replaces")
            if old_id and old_id in by_id:
                old_op, old_d = by_id[old_id]
                author = old_op["user_id"]
                redos.append((author, _client_of(old_op, old_d),
                              float(old_d.get("total") or 0),
                              float(data.get("total") or 0),
                              old_id, op["id"]))
        elif op["type"] == "payment":
            r["n_pay"] += 1
            r["sum_pay"] += float(data.get("amount") or 0)
        elif op["type"] == "handover":
            r["n_hand"] += 1
            r["sum_hand"] += float(data.get("amount") or 0)
        else:
            r["n_other"] += 1
    return per, redos, undone


async def quality_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Качество работы сотрудников (только админ): /quality [день|неделя|
    месяц|все]. Кто сколько провёл, сколько накладных переделал и на
    сколько ошибался, кто пишет оплату в накладной, черновики за период.
    Просьба владельца 31.08.2026 («Quality») после ручного разбора
    /export — теперь то же самое в любой момент без пересылки файлов."""
    if await _require_admin(update) is None:
        return
    if not await _require_private(update):
        return
    days_back, label = EXPORT_PERIODS["месяц"]
    if context.args:
        key = context.args[0].lower()
        if key in EXPORT_PERIODS:
            days_back, label = EXPORT_PERIODS[key]
        else:
            await update.message.reply_text(
                "Использование: /quality [день|неделя|месяц|все]")
            return
    start = (datetime.now(BISHKEK) - timedelta(days=days_back)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    start_iso = start.isoformat(timespec="seconds")
    per, redos, undone = _quality_stats(start_iso)
    if not per:
        await update.message.reply_text(f"Операций {label} не было.")
        return
    redo_by = {}
    for author, *_ in redos:
        redo_by[author] = redo_by.get(author, 0) + 1
    names = {u["id"]: u["name"] for u in db.list_users()}

    rows = []
    order = sorted(per, key=lambda u: -per[u]["ops"])
    for uid in order:
        r = per[uid]
        nm = names.get(uid, str(uid))
        n_redo = redo_by.get(uid, 0)
        pct = f" ({n_redo / r['n_inv'] * 100:.0f}%)" if r["n_inv"] and n_redo else ""
        rows.append([
            nm, str(r["ops"]),
            f"{r['n_inv']} / {money(r['sum_inv'])}" if r["n_inv"] else "—",
            f"{r['inv_pay_now']} из {r['n_inv']}" if r["n_inv"] else "—",
            f"{r['n_pay']} / {money(r['sum_pay'])}" if r["n_pay"] else "—",
            (f"{n_redo}{pct}" if n_redo else "0")
            + (f" · /undo: {undone[uid]}" if undone.get(uid) else ""),
        ])
    sections = [{
        "title": "Сводка по сотрудникам",
        "headers": ["Сотрудник", "Операций", "Накладных / сумма",
                    "С оплатой на месте", "Оплат / сумма", "Переделок"],
        "rows": rows, "widths": [30, 20, 40, 30, 32, 30],
        "footer": "«Переделка» — накладная, отменённая и выписанная заново "
                  "(замена); процент — доля от накладных сотрудника. "
                  "/undo — отмены без замены.",
    }]
    if redos:
        rrows = []
        for author, client, old_s, new_s, old_id, new_id in redos:
            d = new_s - old_s
            note = ("добавил оплату" if abs(d) < 0.5 else
                    f"{'+' if d > 0 else ''}{fmt_num(d)}")
            rrows.append([names.get(author, str(author)), client,
                          money(old_s), money(new_s), note,
                          f"№{old_id}→№{new_id}"])
        sections.append({
            "title": "Переделки накладных — что исправляли",
            "headers": ["Сотрудник", "Клиент", "Было", "Стало",
                        "Разница", "Операции"],
            "rows": rrows, "widths": [24, 46, 26, 26, 30, 33],
            "numbered": True,
            "footer": "Плюс — недосчитали товар при выписке, минус — лишний; "
                      "«добавил оплату» — та же сумма, дописана оплата на месте",
        })
    drafts = db.drafts_since(start_iso)
    if drafts:
        sections.append({
            "title": "Черновики за период (не учёт)",
            "headers": ["Сотрудник", "Черновиков", "На сумму"],
            "rows": [[d["name"], str(d["n"]), money(d["total"])]
                     for d in drafts],
            "widths": [60, 40, 50],
        })
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf(
        "КАЧЕСТВО РАБОТЫ СОТРУДНИКОВ",
        f"ОсОО «ВЕТОП» · {label} · на {date_str}", sections,
        footer="Переделка — штатная замена накладной: продажа не теряется, "
               "но видно, где ошибаются.")
    top = max(per, key=lambda u: redo_by.get(u, 0), default=None)
    cap = [f"📋 Качество {label}: операций "
           f"{sum(r['ops'] for r in per.values())}, переделок {len(redos)}"]
    if redos and top is not None and redo_by.get(top, 0) >= 2:
        cap.append(f"Чаще всех переделывает: {names.get(top, top)} "
                   f"({redo_by[top]})")
    clean = [names[u] for u in per
             if not redo_by.get(u) and not undone.get(u) and u in names
             and per[u]["n_inv"]]
    if clean:
        cap.append("Без единой переделки: " + ", ".join(clean))
    await update.message.reply_document(
        document=InputFile(pdf, filename=(
            f"качество_{date_str.replace('.', '')}.pdf")),
        caption="\n".join(cap)[:1000])


async def money_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Сколько всего денег «лежит» в складе (только админ, просьба
    владельца 30.08.2026: «нужна команда, которая объединяет /stockprice
    и /debts»). Товар по прайсу + долги клиентов + наличные в кассах."""
    actor = await _require_admin(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    arg = " ".join(context.args).strip() if context.args else ""
    if arg and arg.lower() != "all":
        wh = db.warehouse_by_name(arg)
        if wh is None:
            await update.message.reply_text(f"Склад «{esc(arg)}» не найден.",
                                            parse_mode="HTML")
            return
        whs = [wh]
    else:
        # Учебный полигон — не настоящие деньги (как в /stockcost)
        whs = [w for w in db.visible_warehouses(actor) if not is_training_wh(w)]
        if not arg and await _maybe_ask_warehouse(update, actor, "money"):
            return
    await _money_report(update, whs, actor, {})


def _wh_money(wh, bmap):
    """Деньги одного склада: товар по прайсу и по закупу, долги клиентов,
    переплаты, наличные у сотрудников склада."""
    stock = db.stock_map(wh["id"])
    sale = buy = 0.0
    positions = 0
    no_buy = 0
    for pid, qty in stock.items():
        if not qty:
            continue
        positions += 1
        pr = prices.BY_ID.get(pid)
        if pr is None:
            row = db.connect().execute(
                "SELECT price FROM products WHERE id=?", (pid,)).fetchone()
            price = row["price"] if row else 0
        else:
            price = pr["price"]
        sale += qty * price
        b = bmap.get(pid)
        if b is None:
            no_buy += 1
        else:
            buy += qty * b
    debt = over = 0.0
    debtors = 0
    for c in db.clients_of(wh["id"]):
        if c["debt"] > 0:
            debt += c["debt"]
            debtors += 1
        elif c["debt"] < 0:
            over += -c["debt"]
    cash_list = []
    for u in db.list_users():
        own = db.warehouse_of(u["id"])
        if own is None or own["id"] != wh["id"] or u["role"] == "admin":
            continue
        c = db.cash_on_hand(u["id"])
        if c:
            cash_list.append((u["name"], c))
    cash = sum(c for _, c in cash_list)
    return {"sale": sale, "buy": buy, "positions": positions, "no_buy": no_buy,
            "debt": debt, "debtors": debtors, "over": over,
            "cash": cash, "cash_list": cash_list,
            "total": sale + debt + cash}


async def _money_report(update, whs, actor, params):
    bmap = buy_som_map()
    sections, summary = [], []
    g = {"sale": 0.0, "buy": 0.0, "debt": 0.0, "cash": 0.0, "total": 0.0}
    for wh in whs:
        d = _wh_money(wh, bmap)
        rows = [["Товар на складе (по прайсу)", money(d["sale"]),
                 f"{d['positions']} поз."]]
        if bmap and d["buy"]:
            note = f"без закупа: {d['no_buy']} поз." if d["no_buy"] else ""
            rows.append(["  из них себестоимость (закуп)", money(d["buy"]), note])
        rows.append(["Долги клиентов", money(d["debt"]),
                     f"{d['debtors']} должн."])
        if d["over"]:
            rows.append(["Переплаты клиентов", f"−{money(d['over'])}",
                         "деньги уже у нас"])
        rows.append(["Наличные у сотрудников", money(d["cash"]),
                     ", ".join(f"{n}: {money(c)}" for n, c in d["cash_list"])])
        sections.append({
            "title": f"Склад «{wh['name']}»",
            "headers": ["Где деньги", "Сумма", "Примечание"],
            "rows": rows, "widths": [62, 40, 65],
            "footer": f"ВСЕГО В СКЛАДЕ: {money(d['total'])} "
                      f"(товар {money(d['sale'])} + долги {money(d['debt'])}"
                      + (f" + касса {money(d['cash'])}" if d["cash"] else "") + ")",
        })
        summary.append(f"🏬 «{wh['name']}»: <b>{money(d['total'])}</b>\n"
                       f"   📦 товар {money(d['sale'])} · "
                       f"🧾 долги {money(d['debt'])}"
                       + (f" · 💰 касса {money(d['cash'])}" if d["cash"] else ""))
        for k in g:
            g[k] += d[k]
    if not sections:
        await update.message.reply_text("Нет доступных складов.")
        return
    footer = ""
    if len(sections) > 1:
        footer = (f"ИТОГО ПО СКЛАДАМ: {money(g['total'])} · товар "
                  f"{money(g['sale'])} · долги {money(g['debt'])} · касса "
                  f"{money(g['cash'])}")
        summary.append(f"\n💵 <b>Всего: {money(g['total'])}</b>")
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf(
        "ДЕНЬГИ СКЛАДА", f"ОсОО «ВЕТОП» · на {date_str} · товар по продажным "
        f"ценам прайса", sections, footer=footer)
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"деньги_{date_str.replace('.', '')}.pdf"),
        caption="\n".join(summary)[:1000], parse_mode="HTML")


async def margin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Прибыль по проданному (только админ): /margin [день|неделя|месяц|все].
    Выручка по фактическим ценам накладных минус себестоимость по закупу;
    возвраты вычитаются, списания — отдельной строкой потерь."""
    actor = await _require_admin(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    bmap = buy_som_map()
    if not bmap:
        await update.message.reply_text(
            "Курс доллара не задан — напишите «курс 87.5» (см. /rate).")
        return
    days_back, label = EXPORT_PERIODS["месяц"]
    if context.args:
        key = context.args[0].lower()
        if key in EXPORT_PERIODS:
            days_back, label = EXPORT_PERIODS[key]
        else:
            await update.message.reply_text(
                "Использование: /margin [день|неделя|месяц|все]")
            return
    start = (datetime.now(BISHKEK) - timedelta(days=days_back)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    pdf, caption, filename = build_margin_report(
        start.isoformat(timespec="seconds"), None, label)
    if pdf is None:
        await update.message.reply_text(caption)
        return
    await update.message.reply_document(
        document=InputFile(pdf, filename=filename), caption=caption)


def build_margin_report(start_iso: str, end_iso, label: str):
    """PDF прибыли за период [start_iso, end_iso). Возвращает
    (pdf, подпись, имя_файла) или (None, текст-почему, None).
    end_iso=None — по сейчас. Общая сборка для /margin и месячного
    автоотчёта."""
    bmap = buy_som_map()
    if not bmap:
        return None, "Курс доллара не задан — напишите «курс 87.5» (см. /rate).", None
    rev = cost = unknown_rev = wo_cost = 0.0
    wo_unknown = 0
    unknown_names = set()
    by_wh = {}    # wh_id -> [выручка, прибыль]
    by_prod = {}  # pid -> [шт, выручка, прибыль]
    n_inv = 0
    skip_whs = training_wh_ids()  # учебный полигон — не настоящие деньги
    for op in db.operations_since(start_iso):
        if op["type"] not in ("invoice", "return", "writeoff"):
            continue
        if end_iso and op["ts"] >= end_iso:
            continue
        if op["warehouse_id"] in skip_whs:
            continue
        try:
            data = json.loads(op["data"])
        except (ValueError, TypeError):
            continue
        sign = -1 if op["type"] == "return" else 1
        if op["type"] == "invoice":
            n_inv += 1
        for it in data.get("items", []):
            pid = it.get("product_id")
            qty = float(it.get("qty") or 0)
            b = bmap.get(pid) if pid else None
            if op["type"] == "writeoff":
                if b is not None:
                    wo_cost += qty * b
                else:
                    wo_unknown += 1  # потери без закупа — честно скажем в PDF
                continue
            amount = qty * float(it.get("price") or 0)
            if b is None:
                unknown_rev += sign * amount
                unknown_names.add(
                    f"{str(it.get('name') or '').split('(')[0].strip()} "
                    f"{it.get('volume') or ''}".strip())
                continue
            c = sign * qty * b
            rev += sign * amount
            cost += c
            w = by_wh.setdefault(op["warehouse_id"], [0.0, 0.0])
            w[0] += sign * amount
            w[1] += sign * amount - c
            pr = by_prod.setdefault(pid, [0.0, 0.0, 0.0])
            pr[0] += sign * qty
            pr[1] += sign * amount
            pr[2] += sign * amount - c
    if (not n_inv and not by_prod and not unknown_rev
            and not wo_cost and not wo_unknown):
        return (None, f"Реальных накладных {label} не было — прибыль считать "
                      f"не по чему. (Черновики в маржу не входят.)", None)
    profit = rev - cost
    sections = [{
        "title": "Итог",
        "headers": ["Показатель", "Сумма"],
        "rows": [["Выручка (по накладным, минус возвраты)", money(rev)],
                 ["Себестоимость по закупу", money(cost)],
                 ["ПРИБЫЛЬ", money(profit)]]
        + ([["Наценка к закупу", f"{profit / cost * 100:.0f}%"]] if cost > 0 else [])
        + ([["Списано товара (по закупу)", money(wo_cost)
             + (f" + {wo_unknown} поз. без закупа" if wo_unknown else "")]]
           if wo_cost or wo_unknown else [])
        + ([["Продажи без закупочной цены (не в прибыли)", money(unknown_rev)]]
           if unknown_rev else []),
        "widths": [110, 45],
    }]
    if len(by_wh) > 1:
        rows = []
        for wh_id, (w_rev, w_profit) in sorted(by_wh.items(),
                                               key=lambda kv: -kv[1][1]):
            wh = db.warehouse_by_id(wh_id)
            rows.append([wh["name"] if wh else f"склад №{wh_id}",
                         money(w_rev), money(w_profit)])
        sections.append({"title": "По складам",
                         "headers": ["Склад", "Выручка", "Прибыль"],
                         "rows": rows, "widths": [70, 42, 42]})
    top = sorted(by_prod.items(), key=lambda kv: -kv[1][2])[:15]
    if top:
        rows = []
        for pid, (q, a, pf) in top:
            p = prices.BY_ID.get(pid)
            nm = (f"{pid}. {p['name'].split('(')[0].strip()} {p['volume']}"
                  if p else f"товар №{pid}")
            rows.append([nm, fmt_num(q), money(a), money(pf)])
        sections.append({"title": "Топ товаров по прибыли",
                         "headers": ["Товар", "Продано", "Выручка", "Прибыль"],
                         "rows": rows, "widths": [72, 22, 30, 30],
                         "numbered": True})
    foot_notes = []
    if skip_whs:
        foot_notes.append("Учебный склад в прибыль не входит.")
    if unknown_names:
        shown = ", ".join(sorted(unknown_names)[:6])
        if len(unknown_names) > 6:
            shown += f" и ещё {len(unknown_names) - 6}"
        foot_notes.append(f"Без закупочной цены: {shown} — задайте фразой "
                          f"«закупочная цена ...».")
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf(
        "ПРИБЫЛЬ ПО ЗАКУПОЧНЫМ ЦЕНАМ",
        f"ОсОО «ВЕТОП» · {label} · на {date_str} · курс {fmt_usd(usd_rate())} "
        f"сом/$" + (f" · накладные +{fmt_usd(buy_markup_pct())}%"
                    if buy_markup_pct() else ""),
        sections, footer=" ".join(foot_notes))
    caption = (f"💰 Прибыль {label}: {money(profit)} "
               f"(выручка {money(rev)}, закуп {money(cost)})")
    return pdf, caption, f"прибыль_{date_str.replace('.', '')}.pdf"


async def api_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Расходы на API Anthropic и остаток от заданного баланса."""
    if await _require_admin(update) is None:
        return
    now = datetime.now(BISHKEK)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    n_today, spent_today = db.api_usage_since(today.isoformat(timespec="seconds"))
    n_month, spent_month = db.api_usage_since(
        (today - timedelta(days=29)).isoformat(timespec="seconds"))
    lines = [
        "🤖 <b>Расходы на API Anthropic</b>",
        f"Сегодня: <b>${spent_today:.2f}</b> ({n_today} запросов)",
        f"За 30 дней: <b>${spent_month:.2f}</b> ({n_month} запросов)",
        f"Модель: {esc(CLAUDE_MODEL)}"
        + (f" · усилие ИИ: {CLAUDE_EFFORT}" if CLAUDE_EFFORT else "")
        + (" (⚠️ API не принял — работает без него)" if _EFFORT_OFF["reason"] else ""),
    ]
    # Выходные токены (ответ + размышление) — чтобы видеть эффект усилия ИИ
    out_tok = db.api_output_tokens((today - timedelta(days=29)).isoformat(timespec="seconds"))
    if n_month:
        p_out = MODEL_PRICES_USD.get(CLAUDE_MODEL, (3.0, 15.0))[1]
        lines.append(f"✍️ Выходных токенов за 30 дней: {fmt_num(out_tok)} "
                     f"(≈${out_tok * p_out / 1_000_000:.2f}, в среднем "
                     f"{out_tok // max(n_month, 1)} на запрос)")
    # Здоровье кэша промпта: правила и прайс должны идти по скидке 90%.
    # Если доля кэша упала — какое-то обновление сломало кэширование, и
    # каждый запрос платит полную цену; это видно здесь без разработчика.
    inp, cread, cwrite = db.api_cache_stats(
        (today - timedelta(days=29)).isoformat(timespec="seconds"))
    total_in = inp + cread + cwrite
    if n_month >= 20 and total_in:
        share = cread * 100 // total_in
        if share >= 40:
            lines.append(f"♻️ Кэш промпта работает: {share}% входных токенов "
                         f"по скидке 90% (за 30 дней)")
        else:
            lines.append(f"⚠️ Кэш промпта работает слабо: только {share}% "
                         f"входных токенов из кэша — запросы дороже обычного. "
                         f"Покажите это сообщение Джарвису.")
    balance = db.get_setting("api_balance")
    balance_ts = db.get_setting("api_balance_ts")
    if balance and balance_ts:
        _, spent_since = db.api_usage_since(balance_ts)
        remaining = float(balance) - spent_since
        try:
            since_str = datetime.fromisoformat(balance_ts).strftime("%d.%m.%Y")
        except ValueError:
            since_str = balance_ts
        lines.append("")
        lines.append(f"💳 Баланс ${float(balance):.2f} задан {since_str}, "
                     f"потрачено с тех пор ${spent_since:.2f}")
        icon = "⚠️" if remaining < 5 else "✅"
        lines.append(f"{icon} <b>Осталось примерно: ${remaining:.2f}</b>")
    else:
        lines.append("")
        lines.append("💳 Чтобы бот показывал остаток: пополните счёт в консоли Anthropic "
                     "и напишите /apibalance 50 (сумма на счёте в долларах)")
    lines.append("")
    lines.append("ℹ️ Считается по токенам каждого запроса; точный остаток — "
                 "в консоли console.anthropic.com")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def apibalance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    if not context.args:
        await update.message.reply_text(
            "Использование: /apibalance 50\n"
            "Укажите, сколько долларов сейчас на счёте Anthropic — "
            "бот будет вычитать расходы и показывать остаток в /api")
        return
    try:
        balance = float(context.args[0].replace("$", "").replace(",", "."))
    except ValueError:
        await update.message.reply_text("❌ Не понял сумму. Пример: /apibalance 50")
        return
    db.set_setting("api_balance", str(balance))
    db.set_setting("api_balance_ts",
                   datetime.now(BISHKEK).isoformat(timespec="seconds"))
    await update.message.reply_text(
        f"✅ Баланс ${balance:.2f} записан. Остаток смотрите командой /api")


async def backup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    await send_backup(context.bot)
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("💾 Копия отправлена админу.")


def db_storage_persistent() -> bool:
    """Постоянное ли хранилище: Volume в /data или явный DB_PATH."""
    return bool(os.environ.get("DB_PATH")) or os.path.isdir("/data")


async def dbinfo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Где живёт база и что в ней есть — для проверки Volume на Railway."""
    if await _require_admin(update) is None:
        return
    path = db._db_path()
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    conn = db.connect()
    n_cli = conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
    n_ops = conn.execute(
        "SELECT COUNT(*) FROM operations WHERE status='done'").fetchone()[0]
    n_stock = conn.execute(
        "SELECT COALESCE(SUM(qty),0) FROM stock WHERE qty>0").fetchone()[0]
    if db_storage_persistent():
        store = "🟢 ПОСТОЯННОЕ (Volume подключён — данные переживают обновления)"
    else:
        store = ("🔴 ВРЕМЕННОЕ — данные СТИРАЮТСЯ при каждом обновлении бота!\n"
                 "Нужно подключить Volume к сервису на Railway (папка /data).")
    await update.message.reply_text(
        f"🗄 <b>База данных</b>\n"
        f"Файл: <code>{path}</code>\n"
        f"Размер: {size / 1024:.0f} КБ\n"
        f"Клиентов: {n_cli} · Операций: {n_ops} · Остатков: {fmt_num(n_stock)} шт\n\n"
        f"Хранилище: {store}",
        parse_mode="HTML")


async def weekly_debt_loop(app):
    """Каждый понедельник в 10:00 по Бишкеку (с догоном после перезапуска
    в пределах CATCHUP_HOURS — заявки claim_daily_job дубля не дадут)."""
    first = True
    while True:
        now = datetime.now(BISHKEK)
        days_ahead = (0 - now.weekday()) % 7
        target = (now + timedelta(days=days_ahead)).replace(
            hour=10, minute=0, second=0, microsecond=0)
        catchup = first and target <= now \
            and (now - target) <= timedelta(hours=CATCHUP_HOURS)
        first = False
        if target <= now:
            target += timedelta(days=7)
        if catchup:
            log.info("Догон понедельничных рассылок после перезапуска")
        else:
            await asyncio.sleep((target - now).total_seconds())
        today = datetime.now(BISHKEK).date().isoformat()
        try:
            if db.claim_daily_job(f"debts:{today}"):
                await send_debt_alerts(app.bot)
        except Exception:
            log.exception("Ошибка напоминания о долгах")
        try:
            # Понедельничная тревога о сроках годности (решение владельца
            # 03.08.2026): просрочка и партии ближайших 3 месяцев.
            if db.claim_daily_job(f"expiry_alert:{today}"):
                await send_expiry_alerts(app.bot)
        except Exception:
            log.exception("Ошибка тревоги о сроках годности")
        try:
            # Понедельничный прогноз снабжения (05.09.2026, «1-2» владельца).
            if db.claim_daily_job(f"forecast_alert:{today}"):
                await send_forecast_alert(app.bot)
        except Exception:
            log.exception("Ошибка еженедельного прогноза")


LOG_TYPE_ICONS = {"invoice": "🧾", "payment": "💵", "transfer": "📦",
                  "inventory": "📋", "return": "🔙", "handover": "💰",
                  "writeoff": "🗑", "fix_expiry": "📅"}

# Названия типов операций для таблиц PDF (эмодзи в шрифте документа нет)
LOG_TYPE_NAMES = {"invoice": "Накладная", "payment": "Оплата",
                  "transfer": "Перемещение", "inventory": "Инвентаризация",
                  "return": "Возврат", "handover": "Сдача выручки",
                  "writeoff": "Списание", "fix_expiry": "Исправление срока"}

# Слова-фильтры /log по типу операции: /log Азамат накладные 50
LOG_TYPE_FILTERS = {
    "накладные": "invoice", "накладная": "invoice",
    "приходы": "payment", "приход": "payment",
    "оплаты": "payment", "оплата": "payment",
    "возвраты": "return", "возврат": "return",
    "списания": "writeoff", "списание": "writeoff",
    "перемещения": "transfer", "перемещение": "transfer",
    "инкассации": "handover", "инкассация": "handover", "сдачи": "handover",
    "инвентаризации": "inventory", "инвентаризация": "inventory",
}
LOG_FILTER_LABELS = {
    "invoice": "только накладные",
    "payment": "приходы денег (оплаты и накладные с приходом)",
    "return": "только возвраты", "writeoff": "только списания",
    "transfer": "только перемещения", "handover": "только сдачи выручки",
    "inventory": "только инвентаризации",
}


async def show_log(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    # Аргументы в любом порядке: число (сколько), тип операции, имя
    # сотрудника (только админ): /log Азамат накладные 50
    n, op_type, name_words = 20, None, []
    for a in (context.args or []):
        try:
            # Нижняя граница обязательна: отрицательный LIMIT в SQLite
            # означает «без лимита» — /log -5 выгружал бы весь журнал.
            n = max(1, min(int(a), 100))
            continue
        except ValueError:
            pass
        t = LOG_TYPE_FILTERS.get(a.lower())
        if t:
            op_type = t
        else:
            name_words.append(a)
    target_id = None if is_admin(actor) else actor["id"]
    who_label = "все сотрудники" if is_admin(actor) else actor["name"]
    wh_filter = None
    if name_words:
        joined = " ".join(name_words)
        # Слово может быть складом («/log Бишкек 30», просьба владельца
        # 13.08.2026) — сначала пробуем склад, потом сотрудника.
        wh_try = db.warehouse_by_name(joined)
        if wh_try is not None:
            if not any(w["id"] == wh_try["id"]
                       for w in db.visible_warehouses(actor)):
                await update.message.reply_text(
                    f"Склад «{esc(wh_try['name'])}» вам недоступен.",
                    parse_mode="HTML")
                return
            wh_filter = wh_try
        else:
            u = _match_employee(joined, db.list_users())
            if u is None:
                await update.message.reply_text(
                    f"Сотрудник или склад «{esc(joined)}» не найден.\n"
                    "Примеры: /log Азамат накладные 50, /log Бишкек 30",
                    parse_mode="HTML")
                return
            if not is_admin(actor) and u["id"] != actor["id"]:
                await update.message.reply_text(
                    "Чужие операции видит только администратор — /log без "
                    "имени покажет ваши.")
                return
            target_id, who_label = u["id"], u["name"]
    ops = db.recent_operations(n, target_id, op_type,
                               wh_filter["id"] if wh_filter else None)
    if not ops:
        if op_type or name_words:
            await update.message.reply_text(
                f"Операций не найдено ({esc(who_label)}"
                + (f", склад «{esc(wh_filter['name'])}»" if wh_filter else "")
                + (f", {LOG_FILTER_LABELS[op_type]}" if op_type else "")
                + ").", parse_mode="HTML")
        else:
            await update.message.reply_text("Журнал пуст.")
        return
    # Хронологический порядок: старые сверху, новые снизу — как в чате
    # (просьба владельца 25.07.2026).
    ops = list(reversed(ops))
    sections, cancelled, money_sum = [], 0, 0.0
    rows, last_day = [], None

    def flush(day):
        if rows:
            sections.append({"title": day,
                             "headers": ["№ оп.", "Время", "Сотрудник",
                                         "Тип", "Операция"],
                             "rows": list(rows), "widths": [16, 16, 28, 33, 89]})
            rows.clear()

    for op in ops:
        try:
            dt = datetime.fromisoformat(op["ts"])
            day, tm = dt.strftime("%d.%m.%Y"), dt.strftime("%H:%M")
        except ValueError:
            day, tm = "—", op["ts"]
        if day != last_day:
            flush(last_day)
            last_day = day
        u = db.get_user(op["user_id"])
        who = u["name"] if u else str(op["user_id"])
        try:
            data = json.loads(op["data"])
        except (ValueError, TypeError):
            data = {}
        summary = op["summary"]
        type_label = LOG_TYPE_NAMES.get(op["type"], op["type"])
        if op["type"] == "invoice" and data.get("payment"):
            # Накладная с деньгами сразу — честный тип (замечание
            # владельца 08.08.2026: «написано только накладная, но там
            # ещё же есть приход»)
            type_label = "Накладная + приход"
        if op_type == "payment":
            # В фильтре «приходы» показываем ДЕНЬГИ, а не накладную
            # (замечание владельца 08.08.2026: «зачем мне тут накладная?»)
            amt = (data.get("amount") if op["type"] == "payment"
                   else data.get("payment")) or 0
            if op["type"] == "invoice":
                c = db.client_get(op["client_id"]) if op["client_id"] else None
                if c is not None:
                    type_label = "Приход при накладной"
                    wh_ = (db.warehouse_by_id(op["warehouse_id"])
                           if op["warehouse_id"] else None)
                    summary = (f"Приход: {c['name']} — {fmt_num(amt)} сом "
                               f"при накладной №{op['id']}"
                               + (f" (склад {wh_['name']})" if wh_ else ""))
                    if (data.get("old_debt") is not None
                            and data.get("total") is not None):
                        summary += _debt_suffix(
                            data["old_debt"] + data["total"] - amt)
            if op["status"] != "cancelled":
                money_sum += amt
        if data.get("ship_date"):
            summary = f"{summary} · отгружено {ship_date_text(data['ship_date'])}"
        if op["status"] == "cancelled":
            cancelled += 1
            summary = f"ОТМЕНЕНА · {summary}"
        rows.append([str(op["id"]), tm, who, type_label, summary])
    flush(last_day)
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    sub = f"ОсОО «ВЕТОП» · последние {len(ops)} · {who_label}"
    if wh_filter:
        sub += f" · склад «{wh_filter['name']}»"
    if op_type:
        sub += f" · {LOG_FILTER_LABELS[op_type]}"
    footer = f"Операций в журнале: {len(ops)}"
    if op_type == "payment":
        footer += f" · принято денег: {money(money_sum)}"
    if cancelled:
        footer += f" · из них отменено: {cancelled}"
    pdf = generate_report_pdf(
        "ЖУРНАЛ ОПЕРАЦИЙ", sub + f" · на {date_str}",
        sections, footer=footer)
    caption = f"🗒 Последние операции: {len(ops)} (новые внизу)"
    if op_type or target_id is not None and is_admin(actor):
        caption = (f"🗒 {who_label}"
                   + (f", {LOG_FILTER_LABELS[op_type]}" if op_type else "")
                   + f": {len(ops)} операций (новые внизу)")
    if is_admin(actor):
        caption += "\nОтменить: /undo Номер"
        caption += "\nФильтры: /log Азамат накладные 50"
    else:
        caption += "\nБольше: /log 50"
    caption += " · подробности: /op Номер"
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"журнал_{date_str.replace('.', '')}.pdf"),
        caption=caption)


async def op_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Детали операции по номеру: /op 26 (сотрудник — только свои)."""
    actor = await get_actor(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    try:
        op_id = int(context.args[0])
    except (IndexError, ValueError, TypeError):
        await update.message.reply_text(
            "Укажите номер операции: /op 26\nНомера смотрите в /log или /invoices")
        return
    op = db.get_operation(op_id)
    if op is None or (not is_admin(actor) and op["user_id"] != actor["id"]):
        await update.message.reply_text(
            f"Операция №{op_id} не найдена"
            + ("" if is_admin(actor) else " среди ваших операций") + ".")
        return
    try:
        data = json.loads(op["data"])
    except (ValueError, TypeError):
        data = {}
    u = db.get_user(op["user_id"])
    wh = db.warehouse_by_id(op["warehouse_id"]) if op["warehouse_id"] else None
    client = db.client_get(op["client_id"]) if op["client_id"] else None
    try:
        ts = datetime.fromisoformat(op["ts"]).strftime("%d.%m.%Y %H:%M")
    except ValueError:
        ts = op["ts"]
    type_names = {"invoice": "Накладная", "payment": "Приход денег",
                  "transfer": "Перемещение / приход товара",
                  "inventory": "Инвентаризация", "return": "Возврат",
                  "handover": "Сдача выручки", "writeoff": "Списание"}
    type_label = type_names.get(op["type"], op["type"])
    if op["type"] == "invoice" and data.get("payment"):
        type_label = "Накладная + приход"
    info = [["Тип", type_label],
            ["Статус", "❌ ОТМЕНЕНА" if op["status"] == "cancelled"
             else "проведена"],
            ["Дата", ts],
            ["Исполнитель", u["name"] if u else str(op["user_id"])]]
    if wh:
        info.append(["Склад", wh["name"]])
    if client:
        info.append(["Клиент", client["name"]])
    # «Сводку» не показываем — она дублирует склад/клиента/сумму, которые
    # уже разложены по своим строкам (замечание владельца 26.07.2026).
    bd = data.get("batch_deltas") or []
    # Партии показываем в строке товара (колонка «Срок»), а не отдельной
    # кучей (просьба владельца 26.07.2026). Списания (продажа/перемещение)
    # приоритетнее приходов; товар находим по product_id, для старых
    # записей — по названию и фасовке из прайса.
    bd_by_pid = {}
    for _, pid_, exp_, chg_ in bd:
        if chg_ < 0:
            bd_by_pid.setdefault(pid_, []).append((exp_, -chg_))
    if not bd_by_pid:
        for _, pid_, exp_, chg_ in bd:
            if chg_ > 0 and exp_:
                bd_by_pid.setdefault(pid_, []).append((exp_, chg_))
    name_to_pid = {(pr["name"], pr["volume"]): pr["id"]
                   for pr in prices.PRICE_LIST_DATA}
    embedded = set()

    def _item_expiry_cell(it):
        pid_ = it.get("product_id") or name_to_pid.get(
            (str(it.get("name") or ""), str(it.get("volume") or "")))
        rows_ = bd_by_pid.get(pid_)
        if rows_:
            embedded.add(pid_)
            if len(rows_) == 1:
                return rows_[0][0] or "без срока"
            # Каждая партия своей строкой, «05.2028 — 15 шт» неразрывно
            return [f"{e or 'без срока'} — {q_} шт"
                    for e, q_ in rows_]
        return it.get("expiry") or "—"

    sections = [{"headers": ["Параметр", "Значение"],
                 "rows": info, "widths": [38, 139]}]
    items = data.get("items") or []
    if items:
        rows = []
        for it in items:
            name = str(it.get("name") or "").split("(")[0].strip()
            price = it.get("price")
            rows.append([
                name, str(it.get("volume") or ""), f"{it.get('qty')} шт",
                fmt_num(price) if price is not None else "—",
                fmt_num((it.get("qty") or 0) * price) if price is not None else "—",
                _item_expiry_cell(it)])
        if set(bd_by_pid) - embedded:
            # Партии, не привязавшиеся к строкам (старые записи), — в шапку
            info.append(["Партии", ", ".join(
                f"{e or 'без срока'}: {q_} шт"
                for pid_ in set(bd_by_pid) - embedded
                for e, q_ in bd_by_pid[pid_])])
        footer = ""
        if data.get("total") is not None:
            footer = f"Итого: {money(data['total'])}"
            if data.get("payment"):
                footer += f" · оплачено сразу: {money(data['payment'])}"
        sections.append({"title": "Состав",
                         "headers": ["Товар", "Фасовка", "Кол-во", "Цена",
                                     "Сумма", "Срок"],
                         "rows": rows, "widths": [46, 20, 18, 16, 21, 36],
                         "numbered": True, "footer": footer})
    elif data.get("amount") is not None:
        sections[0]["rows"].append(["Сумма", money(data["amount"])])
    status_mark = " (ОТМЕНЕНА)" if op["status"] == "cancelled" else ""
    pdf = generate_report_pdf(
        f"ОПЕРАЦИЯ №{op['id']}{status_mark}",
        f"ОсОО «ВЕТОП» · {type_label} · {ts}",
        sections)
    icon = LOG_TYPE_ICONS.get(op["type"], "▫️")
    caption = f"{icon} №{op['id']} · {op['summary']}"
    if op["status"] != "cancelled" and is_admin(actor):
        caption += f"\nОтменить: /undo {op['id']}"
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"операция_{op['id']}.pdf"),
        caption=caption)


async def pdf_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Повторно прислать документ операции: /pdf 2031.

    Накладная (с приходом, если был) или возвратная накладная — тот же PDF,
    что бот шлёт при проведении, но с датой операции. Нужна, когда отправка
    при проведении сорвалась на сети (возврат №2031 20.12.2026: владелец
    получил только карточку /op). Права как у /op: сотрудник — только свои
    операции, только личка (в PDF долг клиента)."""
    actor = await get_actor(update)
    if actor is None:
        return
    if not await _require_private(update):
        return
    try:
        op_id = int(context.args[0])
    except (IndexError, ValueError, TypeError):
        await update.message.reply_text(
            "Укажите номер операции: /pdf 2031\n"
            "Пришлю накладную или возвратную накладную ещё раз.")
        return
    op = db.get_operation(op_id)
    if op is None or (not is_admin(actor) and op["user_id"] != actor["id"]):
        await update.message.reply_text(
            f"Операция №{op_id} не найдена"
            + ("" if is_admin(actor) else " среди ваших операций") + ".")
        return
    if op["type"] not in ("invoice", "return"):
        await update.message.reply_text(
            f"№{op_id} — это не накладная и не возврат, документа у неё нет. "
            f"Карточка операции: /op {op_id}")
        return
    try:
        data = json.loads(op["data"])
    except (ValueError, TypeError):
        data = {}
    items = data.get("items") or []
    if not items:
        await update.message.reply_text(
            f"У операции №{op_id} нет состава (старая запись) — "
            f"посмотрите /op {op_id}.")
        return
    client = db.client_get(op["client_id"]) if op["client_id"] else None
    client_label = client["name"] if client else "клиент"
    wh = db.warehouse_by_id(op["warehouse_id"]) if op["warehouse_id"] else None
    wh_name = wh["name"] if wh else None
    try:
        doc_date = datetime.fromisoformat(op["ts"]).strftime("%d.%m.%Y")
    except ValueError:
        doc_date = str(op["ts"])[:10]
    total = float(data.get("total") or 0)
    old_debt = float(data.get("old_debt") or 0)
    cancelled = op["status"] == "cancelled"
    if op["type"] == "invoice":
        payment = float(data.get("payment") or 0)
        pdf = generate_pdf_invoice(
            client_label, items, total, prev_debt=old_debt, payment=payment,
            is_payment=payment > 0, warehouse_name=wh_name,
            doc_title="НАКЛАДНАЯ (ОТМЕНЕНА)" if cancelled else None,
            doc_number=op_id, box_note=box_note_text(items),
            ship_date=ship_date_text(data.get("ship_date")), doc_date=doc_date)
        prefix, icon = "накладная", "📄"
    else:
        after = old_debt - total
        extra_totals = [("Долг до возврата", old_debt)]
        extra_totals += ([("Долг после возврата", after)] if after >= 0 else
                         [("Долг после возврата", 0),
                          ("Переплата клиента", -after)])
        pdf = generate_pdf_invoice(
            client_label, items, total, warehouse_name=wh_name,
            doc_title="ВОЗВРАТ ТОВАРА (ОТМЕНЁН)" if cancelled else "ВОЗВРАТ ТОВАРА",
            total_label="Сумма возврата", extra_totals=extra_totals,
            doc_number=op_id, doc_date=doc_date)
        prefix, icon = "возврат", "🔙"
    filename = (f"{prefix}_{safe_filename(client_label)}_"
                f"{doc_date.replace('.', '')}.pdf")
    caption = f"{icon} №{op_id} · {op['summary']}"
    if cancelled:
        caption += "\n❌ Операция отменена — документ недействителен"
    await update.message.reply_document(
        document=InputFile(pdf, filename=filename), caption=caption)


def _day_undo_error(actor, op, now=None):
    """«/undo N» сотрудника из DAY_UNDO: только СВОЯ накладная со своего
    разрешённого склада, выписанная сегодня (до полуночи по Бишкеку).
    None — можно, иначе текст отказа."""
    wh_name = DAY_UNDO.get(actor["id"])
    if not wh_name:
        return ("⛔ Отменять операцию по номеру может только админ.\n"
                "Просто /undo (без номера) отменяет вашу последнюю операцию.")
    if op is None:
        return "Операция не найдена."
    wh = db.warehouse_by_id(op["warehouse_id"])
    if (op["type"] != "invoice" or op["user_id"] != actor["id"]
            or wh is None or wh["name"] != wh_name):
        return (f"⛔ По номеру вы можете отменить только свою накладную со "
                f"склада {wh_name}. Остальное — через админа.")
    try:
        if json.loads(op["data"]).get("approved_by"):
            return "⛔ Эту накладную подтверждал админ — отменить её может только он."
    except (ValueError, TypeError):
        pass
    try:
        ts = datetime.fromisoformat(op["ts"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=BISHKEK)
        same_day = ts.astimezone(BISHKEK).date() == (now or datetime.now(BISHKEK)).date()
    except ValueError:
        same_day = False
    if not same_day:
        return ("⛔ Накладная выписана не сегодня — отменить её может "
                "только админ (попросите его).")
    return None


async def undo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    day_undo = False
    if context.args:
        try:
            op = db.get_operation(int(context.args[0]))
        except ValueError:
            await update.message.reply_text("Использование: /undo или /undo НомерОперации")
            return
        if not is_admin(actor):
            err = _day_undo_error(actor, op)
            if err:
                await update.message.reply_text(err)
                return
            day_undo = True
        if op is None:
            await update.message.reply_text("Операция не найдена.")
            return
    else:
        op = db.last_done_operation(actor["id"])
        if op is None:
            await update.message.reply_text("Нет операций для отмены.")
            return
        if not is_admin(actor):
            try:
                approved_by = json.loads(op["data"]).get("approved_by")
            except (ValueError, TypeError):
                approved_by = None
            if approved_by:
                await update.message.reply_text(
                    "⛔ Это перемещение подтверждал админ — отменить его может только он.")
                return
            try:
                age = (datetime.now(BISHKEK) - datetime.fromisoformat(op["ts"])).total_seconds()
            except ValueError:
                age = UNDO_WINDOW + 1
            if age > UNDO_WINDOW:
                await update.message.reply_text(
                    "⛔ Отменить операцию можно только в течение часа. "
                    "Обратитесь к администратору.")
                return
    if op["status"] != "done":
        await update.message.reply_text(f"⚠️ Операция №{op['id']} уже отменена.")
        return
    # Сначала показываем, ЧТО будет отменено, и просим подтвердить кнопкой —
    # защита от случайного /undo (случай 21.07.2026: админ голым /undo
    # откатил стартовую загрузку Каракола).
    try:
        ts = datetime.fromisoformat(op["ts"]).strftime("%d.%m %H:%M")
    except ValueError:
        ts = op["ts"]
    u = db.get_user(op["user_id"])
    who = u["name"] if u else str(op["user_id"])
    # Если сторно уведёт остатки в минус (после отмены успели продать) —
    # предупреждаем прямо в карточке подтверждения.
    minus = []
    try:
        deltas = json.loads(op["data"]).get("stock_deltas", [])
    except (ValueError, TypeError):
        deltas = []
    for wh_id2, pid, d in deltas:
        if d > 0:
            left = db.stock_qty(wh_id2, pid) - d
            if left < 0:
                pr = prices.BY_ID.get(pid)
                label = pr["name"].split("(")[0].strip() if pr else f"товар №{pid}"
                minus.append(f"{label}: станет {left} шт")
    warn = ""
    if minus:
        shown = "\n".join(f"• {esc(m)}" for m in minus[:8])
        if len(minus) > 8:
            shown += f"\n… и ещё {len(minus) - 8} поз."
        warn = f"\n\n⚠️ <b>После отмены остатки уйдут в минус:</b>\n{shown}"
    try:
        replaced = json.loads(op["data"]).get("replaces")
    except (ValueError, TypeError):
        replaced = None
    if replaced:
        # Ревизия 06.09.2026: отмена ЗАМЕНЫ не воскрешает старую накладную
        warn += (f"\n\n⚠️ Это замена накладной №{replaced}. Отмена снимет "
                 f"новую накладную ЦЕЛИКОМ, старая №{replaced} НЕ вернётся "
                 f"(она остаётся отменённой). Если нужно вернуть прежний "
                 f"состав — напишите «замени накладную №{op['id']}: …».")
    if day_undo and op["client_id"]:
        # Деньги по накладной, взятые отдельным приходом, отмена не трогает.
        paid = db.connect().execute(
            "SELECT COUNT(*) FROM operations WHERE client_id=? AND type='payment' "
            "AND status='done' AND id>?", (op["client_id"], op["id"])).fetchone()[0]
        if paid:
            warn += ("\n\n⚠️ После этой накладной у клиента есть приход денег — "
                     "он останется. Если деньги были за неё, отмените и приход "
                     "(через админа) либо выпишите накладную заново.")
    payload = {"kind": "undo_op", "user_id": actor["id"],
               "chat_id": update.effective_chat.id, "op_id": op["id"]}
    if day_undo:
        payload["_day_undo"] = True
    token = new_pending(payload)
    await update.message.reply_text(
        "↩️ <b>Отмена операции — проверьте:</b>\n\n"
        f"№{op['id']} · {ts} · {esc(who)}:\n{esc(op['summary'])}\n\n"
        "Остатки и долги вернутся как до этой операции." + warn,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ Да, отменить операцию", callback_data=f"ok:{token}"),
            InlineKeyboardButton("❌ Нет", callback_data=f"no:{token}"),
        ]]))


# ---------- Админ-команды ----------

async def _require_admin(update):
    actor = await get_actor(update)
    if actor is None:
        return None
    if not is_admin(actor):
        await update.message.reply_text("⛔ Только администратор.")
        return None
    return actor


async def add_user_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    args = context.args
    if len(args) < 2 or not args[0].isdigit():
        await update.message.reply_text("Использование: /add 123456789 Имя")
        return
    uid = int(args[0])
    name = " ".join(args[1:])
    db.add_user(uid, name)
    await update.message.reply_text(
        f"✅ Сотрудник <b>{esc(name)}</b> (<code>{uid}</code>) добавлен.\n"
        f"Теперь назначьте ему склад: /setwh {esc(name)} Бишкек",
        parse_mode="HTML")


async def remove_user_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Использование: /remove 123456789")
        return
    uid = int(context.args[0])
    if uid == ADMIN_ID:
        await update.message.reply_text("❌ Нельзя удалить администратора.")
        return
    db.deactivate_user(uid)
    await update.message.reply_text(f"✅ Пользователь <code>{uid}</code> отключён. "
                                    f"Его склад и история сохранены.", parse_mode="HTML")


async def list_users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    lines = ["👥 <b>Команда:</b>"]
    role_icons = {"admin": "👑", "senior": "⭐", "employee": "👤"}
    role_names = {"admin": "админ", "senior": "старший", "employee": "сотрудник"}
    for u in db.list_users():
        wh = db.warehouse_of(u["id"])
        wh_label = esc(wh["name"]) if wh else "⚠️ не назначен"
        if u["role"] == "admin":
            line = (f"{role_icons['admin']} <b>{esc(u['name'])}</b> "
                    f"(<code>{u['id']}</code>) — админ, доступ ко ВСЕМ складам "
                    f"(родной: «{wh_label}»)")
        else:
            extra_access = db.access_warehouses(u["id"])
            full = [w for w in extra_access if not w["view_only"]]
            watch = [w for w in extra_access if w["view_only"]]
            line = (f"{role_icons.get(u['role'], '👤')} <b>{esc(u['name'])}</b> "
                    f"(<code>{u['id']}</code>) — {role_names.get(u['role'], 'сотрудник')}, "
                    f"склад «{wh_label}»")
            if full:
                line += " + доступ: " + ", ".join(f"«{esc(w['name'])}»" for w in full)
            if watch:
                line += " + просмотр: " + ", ".join(f"«{esc(w['name'])}»" for w in watch)
        lines.append(line)
    lines.append("")
    lines.append("Родной склад — куда идут операции, если склад не указан "
                 "в сообщении. «Просмотр» — видит отчёты склада, но операции "
                 "там не проводит (/watch Имя Склад).")
    await send_long(update.message, "\n".join(lines))


async def grant_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    if not context.args:
        await update.message.reply_text("Использование: /grant Имя (или ID) — право вносить приход товара")
        return
    u = db.user_by_ref(" ".join(context.args))
    if u is None:
        await update.message.reply_text("Сотрудник не найден.")
        return
    if u["role"] == "admin":
        await update.message.reply_text("Это администратор — у него и так все права.")
        return
    db.set_role(u["id"], "senior")
    await update.message.reply_text(
        f"⭐ <b>{esc(u['name'])}</b> теперь старший: может вносить приход и перемещение товара.",
        parse_mode="HTML")


async def ungrant_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    if not context.args:
        await update.message.reply_text("Использование: /ungrant Имя (или ID)")
        return
    u = db.user_by_ref(" ".join(context.args))
    if u is None:
        await update.message.reply_text("Сотрудник не найден.")
        return
    if u["role"] == "admin":
        await update.message.reply_text("Нельзя понизить администратора.")
        return
    db.set_role(u["id"], "employee")
    await update.message.reply_text(f"✅ <b>{esc(u['name'])}</b> — обычный сотрудник.", parse_mode="HTML")


async def access_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text(
            "Использование: /access Имя Склад\nПример: /access Бека Ош")
        return
    u = db.user_by_ref(args[0])
    if u is None:
        await update.message.reply_text(f"Сотрудник «{esc(args[0])}» не найден.", parse_mode="HTML")
        return
    wh = db.warehouse_by_name(" ".join(args[1:]))
    if wh is None:
        await update.message.reply_text(
            "Склад не найден. Склады: " + ", ".join(f"«{esc(w['name'])}»" for w in db.all_warehouses()),
            parse_mode="HTML")
        return
    own = db.warehouse_of(u["id"])
    if own and own["id"] == wh["id"]:
        await update.message.reply_text("Это его собственный склад — доступ уже есть.")
        return
    db.grant_access(u["id"], wh["id"])
    await update.message.reply_text(
        f"✅ <b>{esc(u['name'])}</b> получил доступ к складу «{esc(wh['name'])}».", parse_mode="HTML")


async def watch_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Доступ-просмотр: сотрудник видит отчёты склада (/stock, /debts,
    /report, /expiry и т.д.), но операции проводить не может. Сделан для
    Беки-снабженца (03.08.2026). Забрать — /noaccess Имя Склад."""
    if await _require_admin(update) is None:
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text(
            "Использование: /watch Имя Склад — доступ только на просмотр\n"
            "Пример: /watch Бека Манас. Забрать: /noaccess Бека Манас")
        return
    u = db.user_by_ref(args[0])
    if u is None:
        await update.message.reply_text(f"Сотрудник «{esc(args[0])}» не найден.", parse_mode="HTML")
        return
    wh = db.warehouse_by_name(" ".join(args[1:]))
    if wh is None:
        await update.message.reply_text(
            "Склад не найден. Склады: " + ", ".join(f"«{esc(w['name'])}»" for w in db.all_warehouses()),
            parse_mode="HTML")
        return
    own = db.warehouse_of(u["id"])
    if own and own["id"] == wh["id"]:
        await update.message.reply_text("Это его собственный склад — там у него полный доступ.")
        return
    db.grant_access(u["id"], wh["id"], view_only=True)
    await update.message.reply_text(
        f"👁 <b>{esc(u['name'])}</b> видит отчёты склада «{esc(wh['name'])}» "
        f"(только просмотр — операции проводить не может).", parse_mode="HTML")


async def noaccess_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text("Использование: /noaccess Имя Склад")
        return
    u = db.user_by_ref(args[0])
    if u is None:
        await update.message.reply_text(f"Сотрудник «{esc(args[0])}» не найден.", parse_mode="HTML")
        return
    wh = db.warehouse_by_name(" ".join(args[1:]))
    if wh is None:
        await update.message.reply_text("Склад не найден.")
        return
    db.revoke_access(u["id"], wh["id"])
    await update.message.reply_text(
        f"✅ У <b>{esc(u['name'])}</b> больше нет доступа к складу «{esc(wh['name'])}».", parse_mode="HTML")


async def whname_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text(
            "Использование: /whname СтароеИмя НовоеИмя\nПример: /whname Манас Сокулук")
        return
    wh = db.warehouse_by_name(args[0])
    if wh is None:
        await update.message.reply_text(f"Склад «{esc(args[0])}» не найден.", parse_mode="HTML")
        return
    new_name = " ".join(args[1:])
    if db.rename_warehouse(wh["id"], new_name):
        await update.message.reply_text(f"✅ Склад теперь называется «{esc(new_name)}».",
                                        parse_mode="HTML")
    else:
        await update.message.reply_text("❌ Такое имя склада уже занято.")


async def setwh_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text(
            "Использование: /setwh Имя Склад\nПример: /setwh Бека Бишкек")
        return
    u = db.user_by_ref(args[0])
    if u is None:
        await update.message.reply_text(f"Сотрудник «{esc(args[0])}» не найден.", parse_mode="HTML")
        return
    wh = db.warehouse_by_name(" ".join(args[1:]))
    if wh is None:
        await update.message.reply_text(
            "Склад не найден. Склады: " + ", ".join(f"«{esc(w['name'])}»" for w in db.all_warehouses()),
            parse_mode="HTML")
        return
    db.set_default_warehouse(u["id"], wh["id"])
    await update.message.reply_text(
        f"✅ Склад по умолчанию для <b>{esc(u['name'])}</b> — «{esc(wh['name'])}».",
        parse_mode="HTML")


async def whadd_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    if not context.args:
        await update.message.reply_text("Использование: /whadd ИмяСклада")
        return
    name = " ".join(context.args)
    if db.create_warehouse(name):
        await update.message.reply_text(f"✅ Склад «{esc(name)}» создан.", parse_mode="HTML")
    else:
        await update.message.reply_text("❌ Склад с таким именем уже есть.")


async def warehouses_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _require_admin(update) is None:
        return
    lines = ["🏬 <b>Склады:</b>"]
    for w in db.all_warehouses():
        workers = [u["name"] for u in db.list_users()
                   if (db.warehouse_of(u["id"]) or {"id": None})["id"] == w["id"]]
        feed = f" · лента: {esc(w['feed_chat_title'])}" if w["feed_chat_id"] else " · лента не подключена"
        who = (", ".join(esc(n) for n in workers)) if workers else "—"
        lines.append(f"• <b>{esc(w['name'])}</b> — сотрудники: {who}{feed}")
    lines.append("")
    lines.append("Подключить ленту: добавьте бота в чат и напишите там /feed ИмяСклада")
    await send_long(update.message, "\n".join(lines))


async def feed_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    if not is_admin(actor):
        await update.message.reply_text("⛔ Только администратор.")
        return
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text(
            "Эту команду нужно писать в групповом чате, куда бот будет слать ленту операций.\n"
            "Добавьте бота в чат и напишите там: /feed Бишкек Кара-Балта")
        return
    if not context.args:
        linked = db.warehouses_of_feed(chat.id)
        if linked:
            await update.message.reply_text(
                "К этому чату привязаны склады: "
                + ", ".join(f"«{esc(w['name'])}»" for w in linked)
                + "\nОтвязать: /nofeed", parse_mode="HTML")
        else:
            await update.message.reply_text(
                "Использование: /feed ИмяСклада [ещё склады]\n"
                "Пример: /feed Бишкек Кара-Балта")
        return
    done, missing = [], []
    for name in context.args:
        wh = db.warehouse_by_name(name)
        if wh is None:
            missing.append(name)
        else:
            db.set_feed_chat(wh["id"], chat.id, chat.title or str(chat.id))
            done.append(wh["name"])
    text = ""
    if done:
        text += ("✅ В этот чат будет приходить лента операций складов: "
                 + ", ".join(f"«{esc(n)}»" for n in done))
    if missing:
        text += "\n⚠️ Не найдены склады: " + ", ".join(esc(n) for n in missing)
    await update.message.reply_text(text.strip(), parse_mode="HTML")


async def nofeed_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    if not is_admin(actor):
        await update.message.reply_text("⛔ Только администратор.")
        return
    names = db.unlink_feed_chat(update.effective_chat.id)
    if names:
        await update.message.reply_text(
            "✅ Лента отключена для складов: " + ", ".join(f"«{esc(n)}»" for n in names),
            parse_mode="HTML")
    else:
        await update.message.reply_text("К этому чату склады не привязаны.")


async def invoice_hint(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    chat_histories[update.effective_chat.id] = []
    await update.message.reply_text(
        "📋 <b>Создание накладной</b>\n\n"
        "Напишите в свободной форме:\n\n"
        "<b>Штуками:</b>\n<i>Асан, Альтопен 100мл 10 шт, Дексатоп 50мл 5 шт</i>\n\n"
        "<b>Коробками (к = коробка):</b>\n<i>Асан, Албенивер 200мл 1к, Топмектин 100мл 2к</i>\n\n"
        "<b>С другого склада:</b>\n<i>со склада Ош: Асан, Албенивер 200мл 1к</i>\n\n"
        "💡 Старый долг клиента бот подставит сам. Перед проведением покажу накладную на проверку.",
        parse_mode="HTML")


async def draft_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = await get_actor(update)
    if actor is None:
        return
    if not context.args:
        await update.message.reply_text(
            "📝 Черновик — накладная без проведения (остатки и долги не меняются).\n"
            "Пример: /draft Асан, Албенивер 200мл 1к\n"
            "Или просто: черновик: Асан, Албенивер 200мл 1к")
        return
    await process_text(update, context, actor, " ".join(context.args), draft=True)


async def fullmode_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Полный режим склада: выводит склад из переходного периода."""
    if await _require_admin(update) is None:
        return
    args = list(context.args or [])
    turn_off = False
    if args and args[0].lower() in ("выкл", "off"):
        turn_off = True
        args = args[1:]
    if not args:
        lines = ["🏭 <b>Режимы складов:</b>"]
        for w in db.all_warehouses():
            mode = "🟢 полный учёт" if w["full_mode"] else "📝 черновики"
            lines.append(f"• {esc(w['name'])} — {mode}")
        lines.append("")
        lines.append("Включить: /fullmode Каракол · выключить: /fullmode выкл Каракол")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
        return
    name = " ".join(args)
    wh = db.warehouse_by_name(name)
    if wh is None:
        await update.message.reply_text(f"Склад «{esc(name)}» не найден.", parse_mode="HTML")
        return
    db.set_warehouse_full(wh["id"], not turn_off)
    if turn_off:
        await update.message.reply_text(
            f"📝 Склад «{esc(wh['name'])}» переведён в режим черновиков: накладные\n"
            f"выдаются черновиками, операции сотрудников по нему закрыты.",
            parse_mode="HTML")
    else:
        await update.message.reply_text(
            f"🟢 Склад «{esc(wh['name'])}» переведён в ПОЛНЫЙ УЧЁТ:\n"
            "• накладные проводятся по-настоящему (кнопка подтверждения, "
            "остатки и долги меняются)\n"
            "• оплаты, возвраты, перемещения и сдача выручки работают\n"
            "• слово «черновик» по-прежнему делает черновик\n"
            "Остальные склады остаются на черновиках.", parse_mode="HTML")


# Реестр стартовых загрузок: склад -> (модуль с данными, имя списка, описание).
# Данные — [(id товара, количество, срок "MM.YYYY" или "")]. Новый склад:
# получить от владельца таблицу остатков, собрать <склад>_stock_data.py по
# образцу karakol_stock_data.py и добавить запись сюда.
STOCK_LOADS = {
    "каракол": ("karakol_stock_data", "KARAKOL_STOCK",
                "проверенная вами таблица от 22.07.2026"),
    "кара-балта": ("karabalta_stock_data", "KARABALTA_STOCK",
                   "ваша Excel-таблица от 21.07.2026 (ЭЛЕОВИТ 100мл — 19 шт, "
                   "пересчёт Беки 26.07)"),
    "манас": ("manas_stock_data", "MANAS_STOCK",
              "ваша Excel-таблица от 03.08.2026 (3 товара двумя партиями, "
              "4 просроченные позиции — как есть)"),
    "бишкек": ("bishkek_stock_data", "BISHKEK_STOCK",
               "ваша инвентаризация от 11.08.2026 (коробки пересчитаны в "
               "штуки по прайсу; Энротоп в списке отсутствовал)"),
}


async def load_f260403_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/loadf260403 (админ, одноразовая): приход поставки F260403 из
    зашитой таблицы (31 позиция, 113'400 шт, срок 06.2029, серии завода).
    Идёт обычным «приходом извне»: карточка подтверждения, партии,
    PDF в ленту — как будто владелец написал сообщение с 31 позицией."""
    actor = await _require_admin(update)
    if actor is None:
        return
    import f260403_arrival_data as f2
    items = []
    for pid, qty, lot in f2.ARRIVAL:
        pr = prices.BY_ID.get(pid)
        if pr is None:
            await update.message.reply_text(
                f"⚠️ Товар №{pid} не найден в прайсе — приход не создан.")
            return
        items.append({"name": pr["name"], "volume": pr["volume"], "qty": qty,
                      "box_qty": None, "price": pr["price"],
                      "expiry": f2.EXPIRY, "lot": lot})
    total = sum(q for _, q, _ in f2.ARRIVAL)
    await update.message.reply_text(
        f"📦 Поставка {f2.CONTRACT}: {len(items)} позиций, {fmt_num(total)} шт, "
        f"срок {f2.EXPIRY}, серии завода будут записаны в справочник. "
        f"Сейчас покажу карточку прихода — проверьте и нажмите «Провести».")
    data = {"action": "transfer", "from_warehouse": None,
            "to_warehouse": f2.WAREHOUSE, "items": items}
    await start_transfer(update, context, actor, data)


async def load_tq20260924c_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/loadtq20260924c [Склад] (админ, одноразовая): приход поставки Shimu
    TQ20260924C из таблицы серий (22 позиции, 122'800 шт, серии и сроки
    завода). Обычный «приход извне»: карточка, партии, серии в справочник,
    PDF в ленту. По умолчанию — Бишкек. Повторный вызов предупреждает,
    если серии поставки уже есть в проведённом приходе (задвоение)."""
    import tq20260924c_lots_data as L
    await _supply_load(update, context, "TQ20260924C (Shimu)", L.LOTS)


async def load_askont2639_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/loadaskont2639 [Склад] (админ, одноразовая): приход поставки
    НПК «Асконт+» по счёту № 2639 / спецификации № 5 от 16.09.2026
    (Мультивит + Минералы 500, Паробакт 70 №107 — 11 шт, Элеовит 2500;
    серии и сроки из спецификации). Тот же путь, что /loadtq20260924c."""
    import askont_spec5_data as A
    await _supply_load(update, context, "Асконт+ № 2639 (спец. 5 от 16.09.2026)",
                       A.LOTS)


async def _supply_load(update: Update, context: ContextTypes.DEFAULT_TYPE,
                       label: str, lots: list):
    """Общий путь одноразовых команд прихода поставки: lots —
    [(product_id, серия, срок MM.YYYY, кол-во), ...]; склад — аргумент
    команды, по умолчанию Бишкек; страховка от повторной загрузки по
    сериям в проведённых приходах."""
    actor = await _require_admin(update)
    if actor is None:
        return
    L = SimpleNamespace(LOTS=lots)
    wh_name = " ".join(context.args or []).strip() or "Бишкек"
    wh = db.warehouse_by_name(wh_name)
    if wh is None:
        await update.message.reply_text(
            f"Склад «{esc(wh_name)}» не найден. Склады: "
            + ", ".join(f"«{esc(w['name'])}»" for w in db.all_warehouses()),
            parse_mode="HTML")
        return
    items = []
    for pid, lot, exp, qty in L.LOTS:
        pr = prices.BY_ID.get(pid)
        if pr is None:
            await update.message.reply_text(
                f"⚠️ Товар №{pid} не найден в прайсе — приход не создан.")
            return
        items.append({"name": pr["name"], "volume": pr["volume"], "qty": qty,
                      "box_qty": None, "price": pr["price"],
                      "expiry": exp, "lot": lot})
    total = sum(r[3] for r in L.LOTS)
    done = supply_arrival_ops([r[1] for r in L.LOTS])
    warn = ""
    if done:
        warn = ("\n\n‼️ ВНИМАНИЕ: серии этой поставки УЖЕ есть в проведённом "
                "приходе (операция №" + ", №".join(str(n) for n in done[:5]) +
                ") — повторное проведение ЗАДВОИТ остатки. Нажимайте "
                "«Провести», только если уверены.")
    await update.message.reply_text(
        f"📦 Поставка {esc(label)} на склад «{esc(wh['name'])}»: "
        f"{len(items)} позиций, {fmt_num(total)} шт, сроки и серии завода "
        f"по каждой позиции. Сейчас покажу карточку прихода — проверьте и "
        f"нажмите «Провести».{warn}", parse_mode="HTML")
    data = {"action": "transfer", "from_warehouse": None,
            "to_warehouse": wh["name"], "items": items}
    await start_transfer(update, context, actor, data)


def supply_arrival_ops(lots: list) -> list:
    """Номера ПРОВЕДЁННЫХ приходов извне, в составе которых встречаются
    указанные серии завода (страховка от повторной загрузки поставки)."""
    out = []
    conn = db.connect()
    for lot in lots:
        rows = conn.execute(
            "SELECT id FROM operations WHERE type='transfer' AND status='done' "
            "AND data LIKE ? ORDER BY id", (f'%"lot": "{lot}"%',)).fetchall()
        for r in rows:
            if r["id"] not in out:
                out.append(r["id"])
    return out


def _stock_load_data(wh_name: str):
    entry = STOCK_LOADS.get(wh_name.lower())
    if entry is None:
        return None, None
    import importlib
    module = importlib.import_module(entry[0])
    return getattr(module, entry[1]), entry[2]


async def loadwh_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Стартовая загрузка остатков склада из подготовленной таблицы (админ).

    /loadwh Склад; /loadkarakol — то же для Каракола (старое имя)."""
    if await _require_admin(update) is None:
        return
    name = " ".join(context.args or []).strip()
    if not name:
        # Голый /loadwh раньше молча подставлял Каракол (наследие
        # /loadkarakol) — владелец 13.08.2026 так чуть не загрузил не тот
        # склад. Теперь без имени — подсказка; старая команда работает.
        cmd = (update.message.text or "").split()[0].lower() if update.message else ""
        if "loadkarakol" in cmd:
            name = "Каракол"
        else:
            avail = ", ".join(k.title() for k in STOCK_LOADS)
            await update.message.reply_text(
                "Укажите склад: /loadwh Бишкек\n"
                f"Подготовленные таблицы есть для: {avail}.")
            return
    wh = db.warehouse_by_name(name)
    if wh is None:
        await update.message.reply_text(f"Склад «{esc(name)}» не найден.",
                                        parse_mode="HTML")
        return
    data, source = _stock_load_data(wh["name"])
    if data is None:
        await update.message.reply_text(
            f"Для склада «{esc(wh['name'])}» пока нет подготовленной таблицы "
            "остатков. Пришлите Джарвису таблицу (товар, количество, срок "
            "годности) — он зашьёт её в загрузчик.", parse_mode="HTML")
        return
    # Снимок текущих остатков: если на складе что-то лежит, загрузка НЕ
    # блокируется (случай Бишкека 13.08.2026 — товар перемещения №52 уже в
    # базе, а его количества вычтены из таблицы), но админ видит
    # предупреждение, а кнопка сверяет снимок — повторная загрузка или
    # параллельная операция отменяют заявку, задвоение невозможно.
    stock_sig = sorted([pid, q] for pid, q in db.stock_map(wh["id"]).items() if q)
    existing = sum(q for _, q in stock_sig)
    # Один товар может идти несколькими строками — это разные ПАРТИИ
    # (свой срок у каждой).
    items = [(pid, qty, exp) for pid, qty, exp in data if qty > 0]
    pids = {pid for pid, _, _ in items}
    total = sum(q for _, q, _ in items)
    payload = {"kind": "load_wh", "user_id": update.effective_user.id,
               "chat_id": update.effective_chat.id, "wh_id": wh["id"],
               "wh_name": wh["name"], "stock_sig": stock_sig}
    token = new_pending(payload)
    batch_note = ""
    if len(items) > len(pids):
        # Точный подсчёт (замечание владельца 13.08.2026: «у 20 товаров два
        # срока» было числом лишних СТРОК — товар с тремя партиями давал 2)
        per_pid = {}
        for pid, _, _ in items:
            per_pid[pid] = per_pid.get(pid, 0) + 1
        two = sum(1 for c in per_pid.values() if c == 2)
        more = sum(1 for c in per_pid.values() if c > 2)
        parts = []
        if two:
            parts.append(f"у {two} товаров два срока годности")
        if more:
            parts.append(f"у {more} — три и больше")
        batch_note = f"Партий: <b>{len(items)}</b> — {', '.join(parts)}.\n"
    exist_note = ""
    if stock_sig:
        exist_note = (f"⚠️ На складе уже есть остатки: {len(stock_sig)} поз., "
                      f"{fmt_num(existing)} шт — загрузка ДОБАВИТСЯ к ним, "
                      f"итог будет {fmt_num(existing + total)} шт.\n")
    # Если этот склад уже загружали раньше — сказать прямо (ревизия
    # 14.08.2026: повторная загрузка задвоила бы весь склад).
    prev = db.connect().execute(
        "SELECT id FROM operations WHERE status='done' AND "
        "json_valid(data) AND json_extract(data, '$.load')=? "
        "ORDER BY id DESC LIMIT 1", (wh["name"],)).fetchone()
    if prev:
        exist_note += (f"‼️ Этот склад УЖЕ загружался (операция №{prev['id']}). "
                       f"Повторная загрузка ЗАДВОИТ остатки — проводите только "
                       f"если это осознанное решение (обычно нужен /resetwh "
                       f"и загрузка заново).\n")
    await update.message.reply_text(
        f"📦 <b>Стартовая загрузка остатков — склад «{esc(wh['name'])}»</b>\n\n"
        f"Позиций с остатком: <b>{len(pids)}</b>\n"
        f"{batch_note}"
        f"Всего: <b>{total} шт</b>\n"
        f"Сроки годности будут сохранены "
        f"({sum(1 for _, q, e in data if q and e)} партий).\n"
        f"{exist_note}\n"
        f"Данные — {esc(source)}. Провести?",
        parse_mode="HTML", reply_markup=confirm_kb(token))


def _stats_line(s) -> str:
    try:
        last = datetime.fromisoformat(s["last_op_ts"]).strftime("%d.%m.%Y %H:%M") \
            if s["last_op_ts"] else "—"
    except ValueError:
        last = s["last_op_ts"]
    return (f"операций {s['operations']}, клиентов {s['clients']}, "
            f"долгов {money(s['debt'])}, последняя операция: {last}")


async def handle_db_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Файл *.db в личке от админа — восстановление базы из бэкапа."""
    import tempfile
    if update.message is None or update.effective_chat.type != "private":
        return
    doc = update.message.document
    if doc is None:
        return
    caption = (update.message.caption or "").strip()
    if CERT_CAPTION_RE.match(caption):
        # PDF сертификата от админа («сертификат Альтопен») — сохранить
        await _handle_cert_upload(update, doc.file_id, "document",
                                  doc.file_name, caption)
        return
    if not (doc.file_name or "").lower().endswith(".db"):
        # Файл без подписи: запомним — подпись «сертификат …» может прийти
        # следующим сообщением (владелец шлёт с телефона по отдельности)
        a = await get_actor(update)
        if a is not None and is_admin(a):
            _remember_cert_doc(update, doc.file_id, "document", doc.file_name)
        return
    actor = await get_actor(update)
    if actor is None:
        return
    if not is_admin(actor):
        await update.message.reply_text("⛔ Восстановление базы — только для админа.")
        return
    if (doc.file_size or 0) > 45_000_000:
        await update.message.reply_text("⚠️ Файл слишком большой для Telegram-бота.")
        return
    path = os.path.join(tempfile.gettempdir(),
                        f"restore_{secrets.token_hex(4)}.db")
    try:
        tg_file = await doc.get_file()
        await tg_file.download_to_drive(path)
        info = db.inspect_backup(path, expected_admin_id=ADMIN_ID)
    except ValueError as e:
        await update.message.reply_text(f"⛔ Это не похоже на бэкап нашей базы: {esc(str(e))}",
                                        parse_mode="HTML")
        try:
            os.remove(path)
        except OSError:
            pass
        return
    except Exception as e:
        log.exception("Не удалось скачать/проверить файл бэкапа")
        await update.message.reply_text(f"⚠️ Не удалось обработать файл: {e}")
        try:
            os.remove(path)
        except OSError:
            pass
        return
    cur = db.current_stats()
    payload = {"kind": "restore_db", "user_id": actor["id"],
               "chat_id": update.effective_chat.id, "path": path,
               "fname": doc.file_name}
    token = new_pending(payload)
    await update.message.reply_text(
        f"💾 <b>Восстановление базы из бэкапа</b>\n"
        f"Файл: {esc(doc.file_name)}\n\n"
        f"📂 В файле: {esc(_stats_line(info))}\n"
        f"🗄 Сейчас в базе: {esc(_stats_line(cur))}\n\n"
        "Рабочая база будет ПОЛНОСТЬЮ заменена файлом — всё, что занесено "
        "после этого бэкапа, пропадёт. Перед заменой пришлю копию текущей "
        "базы. Продолжить?",
        parse_mode="HTML", reply_markup=confirm_kb(token))


async def resetwh_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ПОЛНЫЙ сброс склада (только админ): журнал, остатки, клиенты с долгами.

    Для случая «загрузили с ошибками — стереть и загрузить заново»."""
    if await _require_admin(update) is None:
        return
    name = " ".join(context.args or [])
    if not name:
        await update.message.reply_text(
            "Укажите склад: /resetwh Каракол\n\n"
            "⚠️ Команда стирает по складу ВСЁ: операции из журнала, остатки, "
            "клиентов с долгами и сроки годности — чтобы загрузить склад "
            "заново с нуля. Перед удалением покажу, что будет стёрто.")
        return
    wh = db.warehouse_by_name(name)
    if wh is None:
        await update.message.reply_text(f"Склад «{esc(name)}» не найден.",
                                        parse_mode="HTML")
        return
    pv = db.reset_warehouse_preview(wh["id"])
    if not (pv["ops"] or pv["stock_positions"] or pv["clients"]):
        await update.message.reply_text(
            f"Склад «{esc(wh['name'])}» и так пуст — сбрасывать нечего.",
            parse_mode="HTML")
        return
    payload = {"kind": "reset_wh", "user_id": update.effective_user.id,
               "chat_id": update.effective_chat.id,
               "wh_id": wh["id"], "wh_name": wh["name"]}
    token = new_pending(payload)
    await update.message.reply_text(
        f"🗑 <b>ПОЛНЫЙ СБРОС склада «{esc(wh['name'])}»</b>\n\n"
        "Будет удалено безвозвратно:\n"
        f"• операций из журнала: <b>{pv['ops']}</b>\n"
        f"• остатки: <b>{pv['stock_positions']}</b> позиций, "
        f"{fmt_num(pv['stock_qty'])} шт\n"
        f"• клиентов: <b>{pv['clients']}</b> "
        f"(долгов на {money(pv['debt'])})\n"
        "• сроки годности склада\n\n"
        "Кассы сотрудников пересчитаются автоматически.\n"
        "⚠️ Отменить сброс будет НЕЛЬЗЯ — /undo не поможет. Стереть?",
        parse_mode="HTML", reply_markup=confirm_kb(token))


def _expiry_key_to_date(exp: str):
    try:
        mm, yyyy = exp.split(".")
        return datetime(int(yyyy), int(mm), 1, tzinfo=BISHKEK)
    except (ValueError, AttributeError):
        return None


async def expiry_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Сроки годности: без аргумента — все доступные склады (как /stock)."""
    actor = await get_actor(update)
    if actor is None:
        return
    # В чате склада — только склад этого чата.
    whs_group, in_group = await _group_only_feed_whs(update, actor)
    # «/expiry Склад прайс» (или «/expiry прайс») — тот же отчёт, но товары
    # в порядке прайса, а не по ближайшему сроку (владелец 03.12.2026).
    args = list(context.args or [])
    by_price = any(a.lower() in ("прайс", "price") for a in args)
    args = [a for a in args if a.lower() not in ("прайс", "price")]
    name = " ".join(args)
    if in_group:
        if not whs_group:
            return
        whs = whs_group
    elif name and name.lower() != "all":
        wh = db.warehouse_by_name(name)
        if wh is None or not db.can_view_warehouse(actor, wh["id"]):
            await update.message.reply_text(
                f"Склад «{esc(name)}» не найден или нет доступа.", parse_mode="HTML")
            return
        whs = [wh]
    else:
        whs = db.visible_warehouses(actor)
        if not whs:
            await update.message.reply_text("У вас нет склада. Пример: /expiry Каракол")
            return
        if not name and len(whs) > 1:
            # Несколько складов — спрашиваем кнопками, какой показать
            # (просьба владельца 14.08.2026, как /stock и /debts).
            # «Все сразу» — кнопкой или /expiry all.
            payload = {"kind": "pick_expiry", "user_id": actor["id"],
                       "chat_id": update.effective_chat.id, "by_price": by_price}
            token = new_pending(payload)
            kb = [[InlineKeyboardButton(f"📅 {w['name']}",
                                        callback_data=f"pexp:{token}:{w['id']}")]
                  for w in whs]
            kb.append([InlineKeyboardButton("🗂 Все склады сразу",
                                            callback_data=f"pexp:{token}:all")])
            kb.append([InlineKeyboardButton("❌ Отмена", callback_data=f"no:{token}")])
            await update.message.reply_text("Сроки годности какого склада показать?",
                                            reply_markup=InlineKeyboardMarkup(kb))
            return
    await _expiry_report(update, whs, by_price=by_price)


async def _expiry_report(update, whs, by_price: bool = False):
    now = datetime.now(BISHKEK)
    soon = now + timedelta(days=92)
    lots = db.lots_map()   # заводские серии: (товар, срок) -> «2606912»
    sections, summary = [], []
    any_phantoms = False
    for wh in whs:
        rows_db = [r for r in db.expiry_list(wh["id"]) if r["qty"] > 0]
        # Минусовые партии-«призраки» от операций с ошибочным сроком —
        # видны прямо в /expiry, чтобы не сверять его со /stock вручную
        # (просьба владельца 29.08.2026 после инцидента Пенстоп-G).
        phantoms = db.expiry_phantoms(wh["id"])
        if not rows_db and not phantoms:
            summary.append(f"📅 «{wh['name']}»: сроков годности пока нет")
            continue
        # Партии одного товара — в ОДНОЙ строке (просьба владельца
        # 25.07.2026): «12.2027 — 20 шт, 11.2028 — 23 шт». Порядок списка —
        # по ближайшему сроку товара (expiry_list уже отсортирован).
        grouped, order = {}, []
        for r in rows_db:
            if r["product_id"] not in grouped:
                grouped[r["product_id"]] = []
                order.append(r["product_id"])
            grouped[r["product_id"]].append((r["expiry"], r["qty"]))
        if by_price:
            # Порядок прайса (номер товара, с учётом DISPLAY_POS); партии
            # внутри товара остаются по возрастанию срока.
            order.sort(key=lambda pid: prices.display_key(prices.BY_ID[pid])
                       if pid in prices.BY_ID else 10 ** 6)
        rows, n_expired, n_soon, n_batches = [], 0, 0, 0
        for pid in order:
            batches = grouped[pid]
            n_batches += len(batches)
            p = prices.BY_ID.get(pid)
            label = p["name"].split("(")[0].strip() if p else f"товар №{pid}"
            volume = p["volume"] if p else ""
            d = _expiry_key_to_date(batches[0][0])  # ближайший срок
            if d and d <= now:
                status = "ПРОСРОЧЕНО!"
                n_expired += 1
            elif d and d <= soon:
                status = "истекает скоро"
                n_soon += 1
            else:
                status = ""
            if len(batches) == 1:
                e0 = batches[0][0]
                lot = lots.get((pid, e0))
                # Заводская серия партии — своей строкой под сроком
                exp_cell = [e0, f"серия {lot}"] if lot else e0
            else:
                # Каждая партия — своей строкой ячейки (список = многострочный
                # текст в generate_report_pdf): «11.2027 — 1329 шт» переносом
                # посреди числа читалось плохо (просьба владельца 14.08.2026).
                exp_cell = []
                for e, q_ in batches:
                    exp_cell.append(f"{e or 'без срока'} — {q_} шт")
                    lot = lots.get((pid, e))
                    if lot:
                        exp_cell.append(f"серия {lot}")
            total_qty = sum(q_ for _, q_ in batches)
            rows.append([exp_cell, label, volume, f"{total_qty} шт", status])
        n_goods = len(rows)
        for r in phantoms:
            pr_ = prices.BY_ID.get(r["product_id"])
            label = (pr_["name"].split("(")[0].strip() if pr_
                     else f"товар №{r['product_id']}")
            rows.append([r["expiry"], label, pr_["volume"] if pr_ else "",
                         f"{fmt_num(r['qty'])} шт", "ПРИЗРАК!"])
        footer = (f"Позиций: {n_goods} (партий: {n_batches}) · "
                  f"просрочено: {n_expired} · "
                  f"истекает в ближайшие 3 мес: {n_soon}")
        if phantoms:
            any_phantoms = True
            footer += (f" · минусовых партий-призраков: {len(phantoms)} — "
                       f"след операции с ошибочным сроком, реальный остаток "
                       f"этих сроков меньше показанного")
        if by_price:
            # В порядке прайса удобнее читать от товара: товар — первым столбцом.
            rows = [[r[1], r[2], r[0], r[3], r[4]] for r in rows]
        sections.append(
            {"title": f"Склад «{wh['name']}»" + (" — в порядке прайса" if by_price else ""),
             "headers": (["Товар", "Фасовка", "Срок (партии)", "Остаток", "Статус"]
                         if by_price else
                         ["Срок (партии)", "Товар", "Фасовка", "Остаток", "Статус"]),
             "rows": rows, "widths": ([55, 24, 41, 20, 27] if by_price
                                      else [41, 55, 24, 20, 27]), "numbered": True,
             "footer": footer})
        summary.append(f"📅 «{wh['name']}»: {n_goods} поз."
                       + (f" · ‼️ просрочено: {n_expired}" if n_expired else "")
                       + (f" · ⚠️ скоро: {n_soon}" if n_soon else "")
                       + (f" · 👻 призраков: {len(phantoms)}" if phantoms else ""))
    if any_phantoms:
        summary.append("👻 Призрак — минусовая партия от операции с ошибочным "
                       "сроком. Админ лечит фразой: «исправь срок Товар "
                       "Фасовка на Складе: неверный срок на верный».")
    if not sections:
        await update.message.reply_text("\n".join(summary))
        return
    date_str = now.strftime("%d.%m.%Y")
    pdf = generate_report_pdf(
        "СРОКИ ГОДНОСТИ", f"ОсОО «ВЕТОП» · на {date_str}", sections)
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"сроки_{date_str.replace('.', '')}.pdf"),
        caption="\n".join(summary))


async def instock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Список товаров В НАЛИЧИИ без количеств (просьба владельца 16.08.2026:
    «какие товары есть — просто список, без количества»). Удобно пересылать
    клиентам: цифры остатков — внутренняя кухня."""
    await _instock_cmd(update, context, with_prices=False)


async def instockprice_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """То же, но с ценой прайса у каждой позиции (просьба владельца
    16.08.2026) — готовый «прайс наличия» для клиента."""
    await _instock_cmd(update, context, with_prices=True)


async def _instock_cmd(update, context, with_prices: bool):
    actor = await get_actor(update)
    if actor is None:
        return
    whs_group, in_group = await _group_only_feed_whs(update, actor)
    if in_group and not whs_group:
        return
    # Число в аргументах — порог остатка: показываем то, чего БОЛЬШЕ N шт
    # (по умолчанию 5 — просьба владельца 16.08.2026: остатки в 1–5 шт
    # клиентам не предлагать)
    min_qty, wh_words = INSTOCK_MIN, []
    for w in (context.args or []):
        if w.isdigit():
            min_qty = max(0, int(w))
        else:
            wh_words.append(w)
    arg = " ".join(wh_words).strip()
    if in_group:
        whs = whs_group
    elif arg and arg.lower() != "all":
        wh = db.warehouse_by_name(arg)
        if wh is None or not db.can_view_warehouse(actor, wh["id"]):
            await update.message.reply_text(
                f"Склад «{esc(arg)}» не найден или нет доступа.", parse_mode="HTML")
            return
        whs = [wh]
    else:
        whs = db.visible_warehouses(actor)
        if not whs:
            await update.message.reply_text("У вас нет склада. Пример: /instock Бишкек")
            return
        key = "instockprice" if with_prices else "instock"
        if not arg and await _maybe_ask_warehouse(
                update, actor, key, {"min": min_qty, "prices": with_prices}):
            return
    await _instock_report(update, whs, actor,
                          {"min": min_qty, "prices": with_prices})


INSTOCK_MIN = 5   # «в наличии» = больше стольких штук


async def _instock_report(update, whs, actor, params):
    min_qty = params.get("min", INSTOCK_MIN)
    with_prices = params.get("prices", False)
    sections, summary = [], []
    for wh in whs:
        smap = db.stock_map(wh["id"])
        rows = []
        for p in prices.PRICE_LIST_DATA:
            if smap.get(p["id"], 0) <= min_qty:
                continue
            row = [p["name"].split("(")[0].strip(), p["volume"]]
            if with_prices:
                row.append(fmt_num(p["price"]))
            rows.append(row)
        if not rows:
            summary.append(f"📋 «{wh['name']}»: в наличии ничего нет")
            continue
        headers = ["Товар", "Фасовка"] + (["Цена, сом"] if with_prices else [])
        widths = [88, 32, 30] if with_prices else [110, 40]
        sections.append({"title": f"Склад «{wh['name']}»",
                         "headers": headers,
                         "rows": rows, "widths": widths, "numbered": True,
                         "footer": f"В наличии: {len(rows)} поз."})
        summary.append(f"📋 «{wh['name']}»: в наличии {len(rows)} поз.")
    if not sections:
        await update.message.reply_text("\n".join(summary))
        return
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf(
        "ТОВАРЫ В НАЛИЧИИ", f"ОсОО «ВЕТОП» · на {date_str}", sections)
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"наличие_{date_str.replace('.', '')}.pdf"),
        caption="\n".join(summary))


async def abc_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """АВС-анализ: какие товары и клиенты дают выручку. По реальным накладным;
    пока их нет (переходный период) — по черновикам."""
    if await _require_admin(update) is None:
        return
    days_back, label = EXPORT_PERIODS["месяц"]
    if context.args:
        key = context.args[0].lower()
        if key in EXPORT_PERIODS:
            days_back, label = EXPORT_PERIODS[key]
    start = (datetime.now(BISHKEK) - timedelta(days=days_back)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    start_iso = start.isoformat(timespec="seconds")

    prod_rev, cli_rev, cli_n = {}, {}, {}
    total_rev = 0.0
    source = ""
    for op in db.operations_since(start_iso):
        if op["type"] != "invoice":
            continue
        try:
            data = json.loads(op["data"])
        except (ValueError, TypeError):
            continue
        cname = "—"
        if op["client_id"]:
            c = db.client_get(op["client_id"])
            if c:
                cname = c["name"]
        t = data.get("total", 0)
        cli_rev[cname] = cli_rev.get(cname, 0) + t
        cli_n[cname] = cli_n.get(cname, 0) + 1
        total_rev += t
        for it in data.get("items", []):
            key = f"{it.get('name', '')} {it.get('volume', '')}".strip()
            prod_rev[key] = prod_rev.get(key, 0) + (it.get("qty") or 0) * (it.get("price") or 0)

    if total_rev == 0:  # переходный период — считаем по черновикам
        source = ", по черновикам"
        for r in db.drafts_with_items_since(start_iso):
            cli_rev[r["client"]] = cli_rev.get(r["client"], 0) + r["total"]
            cli_n[r["client"]] = cli_n.get(r["client"], 0) + 1
            total_rev += r["total"]
            if r["items"]:
                try:
                    its = json.loads(r["items"])
                except (ValueError, TypeError):
                    its = []
                for it in its:
                    key = f"{it.get('name', '')} {it.get('volume', '')}".strip()
                    prod_rev[key] = prod_rev.get(key, 0) + (it.get("sum") or 0)

    if total_rev == 0:
        await update.message.reply_text(
            f"📊 Нет данных {label}. Как появятся накладные или черновики — "
            "будет и анализ.")
        return

    sections = []
    prod_total = sum(prod_rev.values())
    if prod_total > 0:
        groups = {"A": [], "B": [], "C": []}
        cum = 0.0
        for name, rev in sorted(prod_rev.items(), key=lambda x: -x[1]):
            g = "A" if cum < 0.8 else ("B" if cum < 0.95 else "C")
            groups[g].append((name, rev))
            cum += rev / prod_total
        rows = [[name, money(rev), f"{rev / prod_total * 100:.0f}%", "A"]
                for name, rev in groups["A"]]
        rows += [[name, money(rev), f"{rev / prod_total * 100:.0f}%", "B"]
                 for name, rev in groups["B"]]
        if groups["C"]:
            c_sum = sum(r for _, r in groups["C"])
            rows.append([f"Остальные ({len(groups['C'])} поз.)", money(c_sum),
                         f"{c_sum / prod_total * 100:.0f}%", "C"])
        sections.append({
            "title": "Товары по выручке (A — главные 80%, B — ещё 15%, C — остальное)",
            "headers": ["Товар", "Выручка", "Доля", "Группа"],
            "rows": rows, "widths": [95, 38, 17, 17],
            "footer": f"Группа A: {len(groups['A'])} поз. · "
                      f"B: {len(groups['B'])} · C: {len(groups['C'])}"})
    cli_rows = [[name, money(rev), f"{rev / total_rev * 100:.0f}%", str(cli_n[name])]
                for name, rev in sorted(cli_rev.items(), key=lambda x: -x[1])[:10]]
    sections.append({"title": "Топ-10 клиентов",
                     "headers": ["Клиент", "Выручка", "Доля", "Накладных"],
                     "rows": cli_rows, "widths": [90, 38, 17, 22]})
    date_str = datetime.now(BISHKEK).strftime("%d.%m.%Y")
    pdf = generate_report_pdf("АВС-АНАЛИЗ",
                              f"ОсОО «ВЕТОП» · {label}{source} · на {date_str}",
                              sections, footer=f"ИТОГО ВЫРУЧКА: {money(total_rev)}")
    top_cli = max(cli_rev.items(), key=lambda x: x[1])
    caption = (f"📊 АВС {label}{source}: выручка {money(total_rev)}, "
               f"топ клиент — {top_cli[0]} ({money(top_cli[1])})")
    await update.message.reply_document(
        document=InputFile(pdf, filename=f"АВС_{date_str.replace('.', '')}.pdf"),
        caption=caption[:1000])


# Подсказки команд Telegram: при вводе «/» появляется меню, фильтруется по
# набранным буквам. Сотрудникам — рабочий набор, админу — полный список.
STAFF_COMMANDS = [
    ("stock", "Остатки склада"),
    ("stockprice", "Остатки с ценами и суммой"),
    ("stockat", "Остатки на дату (вчера, 22.07 14:30)"),
    ("invoices", "Накладные за период с составом"),
    ("debts", "Долги клиентов"),
    ("clients", "Справочник клиентов с телефонами"),
    ("client", "Карточка клиента: /client Имя"),
    ("act", "Акт сверки PDF: /act Имя"),
    ("expiry", "Сроки годности по партиям"),
    ("sales", "История продаж препарата: /sales Дексатоп"),
    ("moves", "Движение товара по складу: /moves Каракол Дексатоп"),
    ("where", "Где лежит товар — остаток на всех складах: /where Дексатоп 50мл"),
    ("cash", "Касса (наличные на руках)"),
    ("report", "Отчёт за день/неделю/месяц"),
    ("price", "Прайс-лист"),
    ("pricepdf", "PDF-прайс для клиентов"),
    ("promises", "Обещания оплаты"),
    ("undo", "Отменить последнюю операцию"),
    ("log", "Журнал операций"),
    ("op", "Детали операции: /op 26"),
    ("pdf", "Прислать накладную или возврат ещё раз: /pdf 26"),
    ("start", "Что умеет бот"),
]
ADMIN_COMMANDS = STAFF_COMMANDS + [
    ("money", "Сколько денег в складе: товар + долги + касса"),
    ("check", "Самопроверка учёта: остатки, партии, призраки, кассы"),
    ("scans", "Сканирования QR: кто, что, сколько"),
    ("quality", "Качество работы сотрудников: переделки, ошибки"),
    ("margin", "Прибыль по закупочным ценам"),
    ("stockcost", "Остатки в закупочных ценах"),
    ("rate", "Курс доллара и накладные расходы"),
    ("buylog", "История закупочных цен: /buylog Дексатоп 50 мл"),
    ("olddebts", "Давно не платили"),
    ("hidedebts", "Скрыть долги склада от сотрудников"),
    ("showdebt", "Открыть сотрудникам долг клиента: /showdebt Имя"),
    ("drafts", "Сводка черновиков"),
    ("abc", "АВС-анализ товаров и клиентов"),
    ("deadstock", "Мёртвый товар"),
    ("forecast", "Прогноз закупки"),
    ("export", "Excel-экспорт всего учёта"),
    ("history", "Excel: продажи по месяцам/дням, все движения товара"),
    ("to1c", "Excel для переноса в 1С: /to1c Склад|Клиент период"),
    ("minstock", "Минимальные остатки"),
    ("pricelog", "История изменения цен"),
    ("users", "Команда и доступы"),
    ("grant", "Сделать старшим: /grant Имя"),
    ("access", "Дать доступ к складу"),
    ("watch", "Доступ-просмотр: видит отчёты, не проводит"),
    ("fullmode", "Полный режим склада"),
    ("loadwh", "Стартовая загрузка остатков"),
    ("resetwh", "ПОЛНЫЙ сброс склада"),
    ("feed", "Привязать чат-ленту склада"),
    ("warehouses", "Список складов"),
    ("backup", "Резервная копия базы"),
    ("dbinfo", "Состояние базы данных"),
    ("api", "Расходы на ИИ"),
    ("apibalance", "Остаток баланса ИИ"),
]


def _register_report_picks():
    """Панель выбора склада: все отчёты по складам — через одну механику
    (кнопки + «Все склады сразу», правило проекта 15.08.2026)."""
    REPORT_PICKS.update({
        "clients": {
            "emoji": "👥", "question": "Клиентов какого склада показать?",
            "whs": lambda a: debt_report_whs(a, db.visible_warehouses(a)),
            "render": _clients_report},
        "report": {
            "emoji": "📊", "question": "Отчёт по какому складу показать?",
            "whs": lambda a: db.visible_warehouses(a),
            "render": _report_render},
        "olddebts": {
            "emoji": "⏰", "question": "Зависшие долги какого склада показать?",
            "whs": lambda a: debt_whs_for(a, db.visible_warehouses(a)),
            "render": _olddebts_report},
        "minstock": {
            "emoji": "📉", "question": "Минимумы какого склада показать?",
            "whs": lambda a: db.visible_warehouses(a),
            "render": _minstock_report},
        "deadstock": {
            "emoji": "🐌", "question": "Мёртвый товар какого склада показать?",
            "whs": lambda a: db.visible_warehouses(a),
            "render": _deadstock_report},
        "instock": {
            "emoji": "📋", "question": "Наличие какого склада показать?",
            "whs": lambda a: db.visible_warehouses(a),
            "render": _instock_report},
        "moves": {
            "emoji": "📈", "question": "Движение товара по какому складу показать?",
            "whs": lambda a: db.visible_warehouses(a),
            "render": _moves_report},
        "instockprice": {
            "emoji": "💰", "question": "Наличие с ценами какого склада показать?",
            "whs": lambda a: db.visible_warehouses(a),
            "render": _instock_report},
        "order": {
            "emoji": "📦",
            "question": "Заявку поставщику по какому складу собрать? "
                        "(«Все сразу» — остатки и продажи складываются)",
            "admin_only": True,
            "whs": lambda a: [w for w in db.visible_warehouses(a)
                              if not is_training_wh(w)],
            "render": _order_report},
        "money": {
            "emoji": "💵",
            "question": "Сколько денег в каком складе показать?",
            # Товар + долги + кассы — сводка для владельца (30.08.2026);
            # роль перепроверяется и на кнопке, как у /stockcost.
            "admin_only": True,
            "whs": lambda a: [w for w in db.visible_warehouses(a)
                              if not is_training_wh(w)],
            "render": _money_report},
        "stockcost": {
            "emoji": "💼",
            "question": "Остатки в закупочных ценах какого склада показать?",
            # Закупочные цены — секрет от сотрудников: роль перепроверяется
            # и на кнопке, а не только в самой команде (аудит 17.08.2026).
            "admin_only": True,
            "whs": lambda a: [w for w in db.visible_warehouses(a)
                              if not is_training_wh(w)],
            "render": _stockcost_report},
    })


_register_report_picks()


async def _setup_command_menu(app):
    from telegram import (BotCommand, BotCommandScopeAllGroupChats,
                          BotCommandScopeChat)
    try:
        await app.bot.set_my_commands(
            [BotCommand(c, d) for c, d in STAFF_COMMANDS])
        # В группах меню не показываем: команды с данными там всё равно
        # закрыты (_require_private), а посторонним список ни к чему.
        await app.bot.set_my_commands(
            [], scope=BotCommandScopeAllGroupChats())
        await app.bot.set_my_commands(
            [BotCommand(c, d) for c, d in ADMIN_COMMANDS],
            scope=BotCommandScopeChat(ADMIN_ID))
    except Exception:
        log.exception("Не удалось настроить меню команд")


async def _post_init(app):
    await _setup_command_menu(app)
    if not db_storage_persistent():
        try:
            await app.bot.send_message(
                ADMIN_ID,
                "🔴 <b>ВНИМАНИЕ: база данных во временном хранилище!</b>\n"
                "Volume не подключён к сервису — при каждом обновлении бота "
                "все данные (клиенты, долги, остатки) стираются.\n\n"
                "Пока не подключён Volume на Railway (папка /data), "
                "ничего не заносите в базу. Проверка: /dbinfo",
                parse_mode="HTML")
        except Exception:
            log.exception("Не удалось отправить предупреждение о хранилище")
    for prob in _static_prompt_problems():
        log.warning("Кэш промпта под угрозой: %s", prob)
        try:
            await app.bot.send_message(
                ADMIN_ID,
                f"⚠️ Проверка расходов ИИ: {prob}. Кэш промпта может не "
                f"работать — запросы будут дороже обычного. Покажите это "
                f"сообщение Джарвису.")
        except Exception:
            log.exception("Не удалось отправить предупреждение о кэше промпта")
    await bridge.start(lambda msgs, note: bridge_propose(app, msgs, note))
    app.create_task(evening_summary_loop(app))
    app.create_task(cash_alert_loop(app))
    app.create_task(weekly_debt_loop(app))
    app.create_task(daily_backup_loop(app))
    app.create_task(integrity_loop(app))
    app.create_task(monthly_deadstock_loop(app))
    app.create_task(draft_summary_loop(app))
    app.create_task(promise_reminder_loop(app))
    app.create_task(api_balance_alert_loop(app))


if __name__ == "__main__":
    db.init(ADMIN_ID, WAREHOUSE_NAMES, STAFF)
    db.pending_cleanup(time.time())   # протухшие заявки прошлых запусков
    if db.seed_products(prices.SEED_DATA):
        log.info("Прайс перенесён в базу (%d позиций)", len(prices.SEED_DATA))
    import buy_prices_data
    if db.seed_buy_prices(buy_prices_data.BUY_USD,
                          buy_prices_data.INITIAL_USD_RATE):
        log.info("Закупочные цены инвойса F260403 заселены (%d поз.)",
                 len(buy_prices_data.BUY_USD))
    if db.seed_buy_prices(buy_prices_data.BUY_USD_TQ20251223,
                          buy_prices_data.INITIAL_USD_RATE,
                          flag="buy_prices_tq20251223"):
        log.info("Закупочные цены контракта TQ20251223C заселены (%d поз.)",
                 len(buy_prices_data.BUY_USD_TQ20251223))
    # Реестр закупок 1С (файл владельца 21.08.2026): себестоимость в СОМАХ
    # по последней закупке — все 104 позиции прайса, приоритетнее долларовой.
    import buy_registry_data
    if db.seed_buy_som(buy_registry_data.BUY_SOM):
        log.info("Себестоимость из реестра 1С заселена (%d поз.)",
                 len(buy_registry_data.BUY_SOM))
    # Серии поставки TQ20260924C известны до прихода — чтобы скан QR на
    # этикетке сразу показывал срок годности (вопрос владельца 30.09.2026).
    import tq20260924c_lots_data
    if db.seed_lots(tq20260924c_lots_data.LOTS, "поставка TQ20260924C (до прихода)",
                    flag="lots_tq20260924c"):
        log.info("Серии поставки TQ20260924C заселены (%d)",
                 len(tq20260924c_lots_data.LOTS))
    # Поставка Асконт+ 2639 / спец. 5 (16.09.2026): закуп в сомах по курсу
    # 1,08 (владелец, 10.10.2026) — цена последней закупки ПЕРЕЗАПИСЫВАЕТ
    # старую; серии — в справочник до прихода (/loadaskont2639).
    import askont_spec5_data
    if db.seed_buy_som_update(askont_spec5_data.BUY_SOM, "buy_som_askont_2639"):
        log.info("Закуп Асконт+ 2639 занесён (%d поз.)", len(askont_spec5_data.BUY_SOM))
    if db.seed_lots(askont_spec5_data.LOTS, "поставка Асконт+ 2639 (до прихода)",
                    flag="lots_askont_2639"):
        log.info("Серии поставки Асконт+ 2639 заселены (%d)", len(askont_spec5_data.LOTS))
    prices.set_data(db.products_active())
    _refresh_price_dependents()
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).post_init(_post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("clear", clear))
    app.add_handler(CommandHandler("price", show_price))
    app.add_handler(CommandHandler("pricepdf", pricepdf_cmd))
    app.add_handler(CommandHandler("stock", show_stock))
    app.add_handler(CommandHandler("instock", instock_cmd))
    app.add_handler(CommandHandler("instockprice", instockprice_cmd))
    app.add_handler(CommandHandler("stockprice", show_stock_price))
    app.add_handler(CommandHandler("stockat", stockat_cmd))
    app.add_handler(CommandHandler("debts", show_debts))
    app.add_handler(CommandHandler("clients", clients_cmd))
    app.add_handler(CommandHandler("invoices", invoices_cmd))
    app.add_handler(CommandHandler("payment", payment_cmd))
    app.add_handler(CommandHandler("invoice", invoice_hint))
    app.add_handler(CommandHandler("draft", draft_cmd))
    app.add_handler(CommandHandler("report", report_cmd))
    app.add_handler(CommandHandler("olddebts", olddebts_cmd))
    app.add_handler(CommandHandler("hidedebts", hidedebts_cmd))
    app.add_handler(CommandHandler("invadmin", invadmin_cmd))
    app.add_handler(CommandHandler("myclients", myclients_cmd))
    app.add_handler(CommandHandler("showdebt", showdebt_cmd))
    app.add_handler(CommandHandler("sales", sales_cmd))
    app.add_handler(CommandHandler("moves", moves_cmd))
    app.add_handler(CommandHandler("where", where_cmd))
    app.add_handler(CommandHandler("deadstock", deadstock_cmd))
    app.add_handler(CommandHandler("forecast", forecast_cmd))
    app.add_handler(CommandHandler("order", order_cmd))
    app.add_handler(CommandHandler("client", client_cmd))
    app.add_handler(CommandHandler("act", act_cmd))
    app.add_handler(CommandHandler("bought", bought_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("dbinfo", dbinfo_cmd))
    app.add_handler(CommandHandler("check", check_cmd))
    app.add_handler(CommandHandler("scans", scans_cmd))
    app.add_handler(CommandHandler("public", public_cmd))
    app.add_handler(CommandHandler("minstock", minstock_cmd))
    app.add_handler(CommandHandler("cash", cash_cmd))
    app.add_handler(CommandHandler("export", export_cmd))
    app.add_handler(CommandHandler("history", history_cmd))
    app.add_handler(CommandHandler(["to1c", "1c"], to1c_cmd))
    app.add_handler(CommandHandler("bridge", bridge_cmd))
    app.add_handler(CommandHandler("api", api_cmd))
    app.add_handler(CommandHandler("margin", margin_cmd))
    app.add_handler(CommandHandler("stockcost", stockcost_cmd))
    app.add_handler(CommandHandler("money", money_cmd))
    app.add_handler(CommandHandler("buylog", buylog_cmd))
    app.add_handler(CommandHandler("quality", quality_cmd))
    app.add_handler(CommandHandler("rate", rate_cmd))
    app.add_handler(CommandHandler("drafts", drafts_cmd))
    app.add_handler(CommandHandler("pricelog", pricelog_cmd))
    app.add_handler(CommandHandler("promises", promises_cmd))
    app.add_handler(CommandHandler("abc", abc_cmd))
    app.add_handler(CommandHandler("fullmode", fullmode_cmd))
    app.add_handler(CommandHandler("loadwh", loadwh_cmd))
    app.add_handler(CommandHandler("loadkarakol", loadwh_cmd))
    app.add_handler(CommandHandler("loadf260403", load_f260403_cmd))
    app.add_handler(CommandHandler("loadtq20260924c", load_tq20260924c_cmd))
    app.add_handler(CommandHandler("loadaskont2639", load_askont2639_cmd))
    app.add_handler(CommandHandler("resetwh", resetwh_cmd))
    app.add_handler(CommandHandler("expiry", expiry_cmd))
    app.add_handler(CommandHandler("cert", cert_cmd))
    app.add_handler(CommandHandler("instr", instr_cmd))
    app.add_handler(CommandHandler("certdel", certdel_cmd))
    app.add_handler(CommandHandler("apibalance", apibalance_cmd))
    app.add_handler(CommandHandler("log", show_log))
    app.add_handler(CommandHandler("op", op_cmd))
    app.add_handler(CommandHandler("pdf", pdf_cmd))
    app.add_handler(CommandHandler("undo", undo_cmd))
    app.add_handler(CommandHandler("add", add_user_cmd))
    app.add_handler(CommandHandler("remove", remove_user_cmd))
    app.add_handler(CommandHandler("users", list_users_cmd))
    app.add_handler(CommandHandler("grant", grant_cmd))
    app.add_handler(CommandHandler("ungrant", ungrant_cmd))
    app.add_handler(CommandHandler("access", access_cmd))
    app.add_handler(CommandHandler("watch", watch_cmd))
    app.add_handler(CommandHandler("noaccess", noaccess_cmd))
    app.add_handler(CommandHandler("whname", whname_cmd))
    app.add_handler(CommandHandler("setwh", setwh_cmd))
    app.add_handler(CommandHandler("whadd", whadd_cmd))
    app.add_handler(CommandHandler("warehouses", warehouses_cmd))
    app.add_handler(CommandHandler("feed", feed_cmd))
    app.add_handler(CommandHandler("nofeed", nofeed_cmd))
    # Список известных команд для подсказки при опечатке (/infobd -> /dbinfo)
    for h in app.handlers.get(0, []):
        if isinstance(h, CommandHandler):
            KNOWN_COMMANDS.update(h.commands)
            for name in h.commands:
                COMMAND_CALLBACKS[name] = h.callback
    app.add_handler(MessageHandler(
        filters.COMMAND & filters.UpdateType.MESSAGE, unknown_command))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.UpdateType.MESSAGE, handle_message))
    app.add_handler(MessageHandler(
        (filters.PHOTO | filters.Document.IMAGE) & filters.UpdateType.MESSAGE,
        handle_photo))
    app.add_handler(MessageHandler(
        (filters.VOICE | filters.AUDIO) & filters.UpdateType.MESSAGE, handle_voice))
    app.add_handler(MessageHandler(
        filters.Document.ALL & filters.UpdateType.MESSAGE, handle_db_file))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_chat_migrated))
    app.add_error_handler(on_error)
    print("Бот запущен...")
    app.run_polling(stop_signals=None)
