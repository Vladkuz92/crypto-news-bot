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
# Короткие живые посты с иронией (стиль «HODL»): картинка + текст, без ссылки и хештегов.
LIVELY_TIMES = os.getenv("LIVELY_TIMES", "10:30,13:30,19:30").split(",")
MANUAL_STYLE = os.getenv("POST_STYLE", "news")  # для ручного запуска: news или lively
SLOT_WINDOW_MIN = 55  # GitHub иногда запускает с опозданием — допускаем до 55 минут
LANGUAGE = os.getenv("POST_LANGUAGE", "українською мовою")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHANNEL = os.getenv("TELEGRAM_CHANNEL", "")  # например @my_crypto_channel
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "")  # можно задать вручную; иначе бот выберет сам
GEMINI_API = "https://generativelanguage.googleapis.com/v1beta"
PREFERRED_MODELS = [m.strip() for m in os.getenv("PREFERRED_MODELS", "gemini-3.6-flash").split(",") if m.strip()]
GEMINI_TIME_BUDGET = 8 * 60  # не дольше 8 минут на все попытки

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
    """Возвращает (метка слота, стиль поста) или (None, None), если сейчас не время поста."""
    now = dt.datetime.now(TIMEZONE)
    if FORCE:
        style = "lively" if MANUAL_STYLE == "lively" else "news"
        return now.strftime("%Y-%m-%d %H:%M manual"), style
    minutes_now = now.hour * 60 + now.minute
    for times, style in ((POST_TIMES, "news"), (LIVELY_TIMES, "lively")):
        for t in times:
            if not t.strip():
                continue
            h, m = (int(x) for x in t.strip().split(":"))
            start = h * 60 + m
            if start <= minutes_now < start + SLOT_WINDOW_MIN:
                return now.strftime("%Y-%m-%d ") + f"{h:02d}:{m:02d}", style
    return None, None


# ----------------------------- НОВОСТИ -----------------------------

def clean_text(raw, limit=300):
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


IMG_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)", re.I)


def image_from_entry(entry):
    """Ищет картинку новости прямо в RSS."""
    for key in ("media_content", "media_thumbnail"):
        for media in entry.get(key) or []:
            url = media.get("url", "")
            if url.startswith("http") and media.get("medium", "image") == "image":
                return url
    for enc in entry.get("enclosures") or []:
        if str(enc.get("type", "")).startswith("image") and enc.get("href", "").startswith("http"):
            return enc["href"]
    raw = " ".join([entry.get("summary") or ""] + [c.get("value", "") for c in entry.get("content") or []])
    found = IMG_RE.search(raw)
    return html.unescape(found.group(1)) if found and found.group(1).startswith("http") else ""


def image_from_page(url):
    """Если в RSS картинки нет — берём главную картинку со страницы статьи (og:image)."""
    try:
        page = requests.get(url, headers=HEADERS, timeout=15).text[:300000]
    except Exception as e:
        print(f"[!] Не удалось открыть статью для картинки: {e}")
        return ""
    for prop in ("og:image", "twitter:image"):
        for pattern in (rf'<meta[^>]+(?:property|name)=["\']{prop}["\'][^>]+content=["\']([^"\']+)',
                        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{prop}["\']'):
            found = re.search(pattern, page, re.I)
            if found and found.group(1).startswith("http"):
                return html.unescape(found.group(1))
    return ""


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
                "image": image_from_entry(entry),
                "age_h": age_h,
            })
            count += 1
        print(f"[ok] {source}: {count} свежих новостей")
    return items


def normalize_link(link):
    return link.split("?")[0].rstrip("/").lower()


# ----------------------------- GEMINI -----------------------------

NEWS_TASK = """Напиши пост {lang} з двох частин:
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

LIVELY_TASK = """Цього разу напиши КОРОТКИЙ ЖИВИЙ пост {lang} — як автор популярного крипто-каналу,
що ділиться новиною з підписниками від себе. Краще обери історію з емоцією: скандал, паніка,
фейк, курйоз, різкий рух ціни, гучна заява відомої людини.
Стиль:
- заголовок — коротка яскрава фраза з іронією або інтригою, в кінці одне доречне емодзі;
- далі 4-6 ДУЖЕ коротких абзаців по 1-2 речення, розділених порожнім рядком;
- спочатку суть простими словами, потім реакція автора: легкий гумор, іронія, здивування
  (наприклад «Ох, як же ринок…»), можна 1-2 емодзі в тексті, але без перебору;
- остання фраза — проста жива концовка від себе (наприклад, що будеш стежити далі).
Без хештегів, без посилань, без закликів купувати/продавати і без вигаданих фактів —
лише те, що є в новинах. Не копіюй чужі пости — пиши своїми словами.
Поверни ТІЛЬКИ JSON такого вигляду:
{{
  "index": <номер головної новини>,
  "related": [<номери інших новин про ту саму історію>],
  "headline": "<заголовок з емодзі в кінці, до 80 символів>",
  "body": "<короткі абзаци, розділені порожнім рядком>"
}}"""


def build_prompt(items, recent_titles, style="news"):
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

{(LIVELY_TASK if style == "lively" else NEWS_TASK).format(lang=LANGUAGE)}"""


def list_gemini_models():
    """Спрашивает у Google, какие модели доступны прямо сейчас, и сортирует их: лучшие — первыми."""
    if GEMINI_MODEL:
        return [GEMINI_MODEL]
    names = []
    try:
        r = requests.get(f"{GEMINI_API}/models", params={"key": GEMINI_KEY, "pageSize": 200}, timeout=30)
        r.raise_for_status()
        for m in r.json().get("models", []):
            name = m.get("name", "").replace("models/", "")
            if "generateContent" not in m.get("supportedGenerationMethods", []):
                continue
            if "flash" not in name or any(bad in name for bad in (
                    "image", "tts", "audio", "live", "embed", "thinking", "learnlm", "robotics", "computer")):
                continue
            names.append(name)
    except Exception as e:
        print(f"[!] Не удалось получить список моделей Gemini: {e}")

    def rank(name):
        version = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
        v = float(version.group(1)) if version else (50.0 if "latest" in name else 0.0)
        unstable = any(w in name for w in ("preview", "exp"))
        return (unstable, "lite" in name, re.search(r"-\d{3}$", name) is not None, -v)

    names = sorted(set(names), key=rank)
    # Модели, которые у нас стабильно отвечают, — в начало очереди
    for preferred in reversed(PREFERRED_MODELS):
        if preferred in names:
            names.remove(preferred)
            names.insert(0, preferred)
    names = names[:5]
    if not names:  # если список получить не вышло — пробуем известные имена
        names = ["gemini-flash-latest", "gemini-flash-lite-latest"]
    print(f"[ok] Модели Gemini по порядку: {', '.join(names)}")
    return names


def ask_gemini(prompt):
    """Пробует модели по очереди; при перегрузке Google ждёт и повторяет."""
    models = list_gemini_models()
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.6, "responseMimeType": "application/json"},
    }
    deadline = time.time() + GEMINI_TIME_BUDGET
    last_error = None
    for round_no in range(1, 5):
        for model in list(models):
            if time.time() > deadline:
                raise RuntimeError(f"Gemini не ответил вовремя: {last_error}")
            try:
                r = requests.post(f"{GEMINI_API}/models/{model}:generateContent",
                                  params={"key": GEMINI_KEY}, json=body, timeout=60)
                if r.status_code == 404:
                    models.remove(model)
                    raise LookupError(f"модель {model} недоступна")
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
                result = json.loads(text)
                if not str(result.get("news") or result.get("body") or "").strip():
                    raise ValueError("в ответе нет текста новости")
                print(f"[ok] Gemini ({model}) ответил")
                return result
            except Exception as e:
                last_error = e
                print(f"[!] Gemini {model}, круг {round_no}: {e}")
        if not models:
            break
        pause = 20 + 10 * round_no
        print(f"[..] Google перегружен — ждём {pause} сек и пробуем снова")
        time.sleep(pause)
    raise RuntimeError(f"Gemini не ответил: {last_error}")


# ----------------------------- TELEGRAM -----------------------------

def format_post(choice, item, style="news"):
    esc = lambda s: html.escape(str(s or "").strip())
    if style == "lively":
        return f"<b>{esc(choice.get('headline'))}</b>\n\n{esc(choice.get('body'))}"
    tags = " ".join(t if str(t).startswith("#") else f"#{t}" for t in choice.get("hashtags", [])[:3])
    parts = [
        f"{esc(choice.get('emoji') or '📰')} <b>{esc(choice.get('headline'))}</b>",
        esc(choice.get("news")),
        f"💬 {esc(choice.get('discussion'))}" if str(choice.get("discussion") or "").strip() else "",
        f'🔗 <a href="{html.escape(item["link"], quote=True)}">Джерело: {esc(item["source"])}</a>',
    ]
    if tags:
        parts.append(esc(tags))
    return "\n\n".join(p for p in parts if p)


def send_to_telegram(text, image=""):
    """Картинка статьи показывается НАД текстом; превью-баннер сайта не показывается."""
    if image:
        preview = {"url": image, "show_above_text": True, "prefer_large_media": True}
    else:
        preview = {"is_disabled": True}
    payload = {"chat_id": TELEGRAM_CHANNEL, "text": text, "parse_mode": "HTML",
               "link_preview_options": preview}
    data = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                         json=payload, timeout=30).json()
    if not data.get("ok") and image:
        print(f"[!] С картинкой не получилось ({data.get('description')}), отправляю без неё")
        payload["link_preview_options"] = {"is_disabled": True}
        data = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                             json=payload, timeout=30).json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram ответил ошибкой: {data}")
    print("[ok] Пост опубликован в канале")


# ----------------------------- ГЛАВНОЕ -----------------------------

def main():
    slot, style = current_slot()
    if not slot:
        print("Сейчас не время для поста — выходим.")
        return
    state = load_state()
    print(f"Слот: {slot}, стиль: {'живой короткий' if style == 'lively' else 'новость + обсуждение'}")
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

    if not GEMINI_KEY:
        sys.exit("Не задан GEMINI_API_KEY")
    try:
        choice = ask_gemini(build_prompt(items, recent_titles, style))
        if not isinstance(choice.get("index"), int) or not 0 <= choice["index"] < len(items):
            raise ValueError(f"неверный номер новости: {choice.get('index')}")
    except Exception as e:
        # Без ИИ не публикуем (иначе пост вышел бы на английском) — ждём следующего раза.
        print(f"[!] ИИ не ответил, этот пост пропускаем: {e}")
        return

    item = items[choice["index"]]
    text = format_post(choice, item, style)
    print("\n----- ПОСТ -----\n" + text + "\n----------------\n")

    if DRY_RUN:
        print("DRY_RUN: в Telegram не отправляем.")

    image = item.get("image") or image_from_page(item["link"])
    print(f"[ok] Картинка: {image or 'не найдена'}")
    if DRY_RUN:
        return
    send_to_telegram(text, image)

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
