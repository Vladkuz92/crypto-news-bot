"""
Крипто-новостной бот для Telegram-канала.

Каждый запуск:
  1. Проверяет, наступило ли время поста (9:00, 12:00, 15:00, 16:30, 18:00, 21:00 по Берлину).
  2. Собирает свежие новости (последние 24 часа) из RSS крупных крипто-сайтов.
  3. Нейросеть Gemini выбирает ОДНУ самую обсуждаемую историю,
     которой ещё не было в канале, и пишет короткий пост на украинском.
  4. Публикует пост в канал и запоминает его в posted.json, чтобы не повторяться.
"""

import datetime as dt
import html
import json
import os
import re
import sys
import time
from zoneinfo import ZoneInfo

import feedparser
import requests

# ----------------------------- НАСТРОЙКИ -----------------------------

TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/Berlin"))
# Время постов (по Берлину). Формат ЧЧ:ММ через запятую.
POST_TIMES = os.getenv("POST_TIMES", "9:00,12:00,15:00,16:30,18:00,21:00").split(",")
SLOT_WINDOW_MIN = 55  # GitHub иногда запускает с опозданием — допускаем до 55 минут
LANGUAGE = os.getenv("POST_LANGUAGE", "українською мовою")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHANNEL = os.getenv("TELEGRAM_CHANNEL", "")  # например @my_crypto_channel
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODELS = [m for m in [os.getenv("GEMINI_MODEL", "")] if m] + [
    "gemini-flash-latest",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
]

FORCE = os.getenv("FORCE", "false").lower() == "true"     # запуск вручную — постить сразу
DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"  # не отправлять, только показать

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "posted.json")
MAX_AGE_HOURS = 24
MAX_ITEMS_FOR_AI = 80

FEEDS = {
    "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "Cointelegraph": "https://cointelegraph.com/rss",
    "Decrypt": "https://decrypt.co/feed",
    "The Block": "https://www.theblock.co/rss.xml",
    "Bitcoin Magazine": "https://bitcoinmagazine.com/.rss/full/",
    "CryptoSlate": "https://cryptoslate.com/feed/",
    "Bitcoinist": "https://bitcoinist.com/feed/",
    "NewsBTC": "https://www.newsbtc.com/feed/",
    "CryptoNews": "https://cryptonews.com/news/feed/",
    "The Defiant": "https://thedefiant.io/api/feed",
    "ForkLog": "https://forklog.com/feed",
    "Incrypted": "https://incrypted.com/feed/",
}

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; CryptoNewsBot/1.0)"}


# ----------------------------- СОСТОЯНИЕ -----------------------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    state.setdefault("posted", [])
    state.setdefault("slots", [])
    return state


def save_state(state):
    state["posted"] = state["posted"][-400:]
    state["slots"] = state["slots"][-50:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def current_slot():
    """Возвращает метку слота, например '2026-12-06 09', или None, если сейчас не время поста."""
    now = dt.datetime.now(TIMEZONE)
    if FORCE:
        return now.strftime("%Y-%m-%d %H:%M manual")
    minutes_now = now.hour * 60 + now.minute
    for t in POST_TIMES:
        h, m = (int(x) for x in t.strip().split(":"))
        start = h * 60 + m
        if start <= minutes_now < start + SLOT_WINDOW_MIN:
            return now.strftime("%Y-%m-%d ") + f"{h:02d}:{m:02d}"
    return None


# ----------------------------- НОВОСТИ -----------------------------

def clean_text(raw, limit=300):
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def fetch_news():
    now = dt.datetime.now(dt.timezone.utc)
    items = []
    for source, url in FEEDS.items():
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
        except Exception as e:  # один сломанный сайт не должен ломать всё
            print(f"[!] {source}: не удалось загрузить ({e})")
            continue

        count = 0
        for entry in feed.entries[:40]:
            title = clean_text(entry.get("title"), 200)
            link = entry.get("link", "").strip()
            if not title or not link:
                continue
            stamp = entry.get("published_parsed") or entry.get("updated_parsed")
            if stamp:
                published = dt.datetime(*stamp[:6], tzinfo=dt.timezone.utc)
                age_h = (now - published).total_seconds() / 3600
                if age_h > MAX_AGE_HOURS or age_h < -2:
                    continue
            else:
                age_h = None
            items.append({
                "source": source,
                "title": title,
                "link": link,
                "summary": clean_text(entry.get("summary") or entry.get("description")),
                "age_h": age_h,
            })
            count += 1
        print(f"[ok] {source}: {count} свежих новостей")
    return items


def normalize_link(link):
    return link.split("?")[0].rstrip("/").lower()


# ----------------------------- GEMINI -----------------------------

def build_prompt(items, recent_titles):
    lines = []
    for i, it in enumerate(items):
        age = f"{it['age_h']:.0f} год. тому" if it["age_h"] is not None else "нещодавно"
        lines.append(f"[{i}] ({it['source']}, {age}) {it['title']} — {it['summary'][:200]}")
    recent = "\n".join(f"- {t}" for t in recent_titles) or "- (поки нічого)"

    return f"""Ти — редактор популярного Telegram-каналу про криптовалюти.

Нижче — свіжі новини з різних крипто-сайтів за останню добу.
Обери ОДНУ історію, яку зараз найбільше обговорюють: її пишуть кілька різних джерел,
вона важлива для ринку або просто дуже цікава читачам (ціни BTC/ETH, ETF, регулювання,
великі зломи, рішення великих компаній, тренди, мем-коїни, що вибухнули, тощо).
Уникай рекламних, дрібних і суто технічних новин.

ДУЖЕ ВАЖЛИВО: не обирай історію, яка вже була в каналі (навіть якщо про неї пише інше джерело).
Вже опубліковано:
{recent}

Новини:
{chr(10).join(lines)}

Напиши пост {LANGUAGE} з двох частин:
1) "news" — сама новина СУХОЮ, ОФІЦІЙНОЮ мовою, як в інформаційному агентстві:
   2-4 речення, лише факти — що сталося, хто, коли, які цифри. Без емоцій і оцінок.
2) "discussion" — обговорення ЖИВОЮ розмовною мовою, ніби автор каналу пояснює другові:
   2 короткі абзаци (розділи їх порожнім рядком), 4-6 речень разом — що ця новина
   означає і що вона може принести далі звичайним людям та інвесторам, на що звернути увагу.
   Не обіцяй прибутків і не давай прямих порад «купуй/продавай».
Без вигаданих фактів — лише те, що є в новинах (можна використати кілька новин про цю історію).
Поверни ТІЛЬКИ JSON такого вигляду:
{{
  "index": <номер головної новини>,
  "related": [<номери інших новин про ту саму історію>],
  "emoji": "<одне доречне емодзі>",
  "headline": "<короткий заголовок, до 90 символів>",
  "news": "<суха новина>",
  "discussion": "<обговорення>",
  "hashtags": ["#Bitcoin", "..."]  // 1-3 хештеги
}}"""


def ask_gemini(prompt):
    last_error = None
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.6, "responseMimeType": "application/json"},
        }
        for attempt in range(2):
            try:
                r = requests.post(url, params={"key": GEMINI_KEY}, json=body, timeout=90)
                if r.status_code in (404, 400) and "not found" in r.text.lower():
                    raise LookupError(f"модель {model} недоступна")
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
                print(f"[ok] Gemini ({model}) ответил")
                return json.loads(text)
            except LookupError as e:
                last_error = e
                break  # пробуем следующую модель
            except Exception as e:
                last_error = e
                print(f"[!] Gemini {model}, попытка {attempt + 1}: {e}")
                time.sleep(5)
    raise RuntimeError(f"Gemini не ответил: {last_error}")


# ----------------------------- ЗАПАСНОЙ ВАРИАНТ -----------------------------

STOP = set("the a an of to in on for and or with as at by is are be from after over new its it this that "
           "says said will could may has have how why what crypto price news".split())


def keywords(title):
    return {w for w in re.findall(r"[a-zа-яіїєґ0-9]+", title.lower()) if len(w) > 2 and w not in STOP}


def fallback_pick(items):
    """Без ИИ: берём новость, похожую на которую пишут больше всего разных сайтов."""
    best, best_score, best_related = 0, -1, []
    for i, it in enumerate(items):
        kw = keywords(it["title"])
        related = [j for j, other in enumerate(items)
                   if j != i and len(kw & keywords(other["title"])) >= 2]
        sources = {items[j]["source"] for j in related} | {it["source"]}
        score = len(sources) * 10 - (it["age_h"] or 0)
        if score > best_score:
            best, best_score, best_related = i, score, related
    it = items[best]
    return {"index": best, "related": best_related, "emoji": "📰",
            "headline": it["title"], "body": it["summary"], "hashtags": ["#crypto"]}


# ----------------------------- TELEGRAM -----------------------------

def format_post(choice, item):
    esc = lambda s: html.escape(str(s or "").strip())
    tags = " ".join(t if str(t).startswith("#") else f"#{t}" for t in choice.get("hashtags", [])[:3])
    parts = [
        f"{esc(choice.get('emoji') or '📰')} <b>{esc(choice.get('headline'))}</b>",
        esc(choice.get("news") or choice.get("body")),
        f"💬 {esc(choice.get('discussion'))}" if str(choice.get("discussion") or "").strip() else "",
        f'🔗 <a href="{html.escape(item["link"], quote=True)}">Джерело: {esc(item["source"])}</a>',
    ]
    if tags:
        parts.append(esc(tags))
    return "\n\n".join(p for p in parts if p)


def send_to_telegram(text):
    r = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
        json={"chat_id": TELEGRAM_CHANNEL, "text": text, "parse_mode": "HTML"},
        timeout=30,
    )
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram ответил ошибкой: {data}")
    print("[ok] Пост опубликован в канале")


# ----------------------------- ГЛАВНОЕ -----------------------------

def main():
    slot = current_slot()
    if not slot:
        print("Сейчас не время для поста — выходим.")
        return
    state = load_state()
    if slot in state["slots"]:
        print(f"В слоте {slot} пост уже был — выходим.")
        return

    if not DRY_RUN and (not TELEGRAM_TOKEN or not TELEGRAM_CHANNEL):
        sys.exit("Не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHANNEL")

    posted_links = {normalize_link(p["link"]) for p in state["posted"]}
    items = [it for it in fetch_news() if normalize_link(it["link"]) not in posted_links]
    # убираем дубли ссылок
    seen, unique = set(), []
    for it in items:
        key = normalize_link(it["link"])
        if key not in seen:
            seen.add(key)
            unique.append(it)
    items = sorted(unique, key=lambda x: x["age_h"] if x["age_h"] is not None else 99)[:MAX_ITEMS_FOR_AI]

    if not items:
        print("Новых новостей не нашлось — пропускаем этот раз.")
        return

    recent_titles = [p["headline"] for p in state["posted"] if p.get("headline")][-15:]

    choice = None
    if GEMINI_KEY:
        try:
            choice = ask_gemini(build_prompt(items, recent_titles))
            if not isinstance(choice.get("index"), int) or not 0 <= choice["index"] < len(items):
                raise ValueError(f"неверный номер новости: {choice.get('index')}")
        except Exception as e:
            print(f"[!] Не получилось с ИИ, беру запасной вариант: {e}")
            choice = None
    if choice is None:
        choice = fallback_pick(items)

    item = items[choice["index"]]
    text = format_post(choice, item)
    print("\n----- ПОСТ -----\n" + text + "\n----------------\n")

    if DRY_RUN:
        print("DRY_RUN: в Telegram не отправляем.")
        return

    send_to_telegram(text)

    today = dt.datetime.now(TIMEZONE).strftime("%Y-%m-%d")
    related = [items[j] for j in choice.get("related", []) if isinstance(j, int) and 0 <= j < len(items)]
    for it in [item] + related:
        state["posted"].append({
            "date": today,
            "link": it["link"],
            "headline": choice.get("headline") if it is item else "",
        })
    state["slots"].append(slot)
    save_state(state)


if __name__ == "__main__":
    main()
