"""
Крипто-новостной бот для Telegram-канала World Crypto News.

Расписание (по Берлину):
  📰 9:00, 16:30, 21:00                — новость: сухой факт + живое обсуждение
  🇺🇦 12:00                             — новость для украинцев: законы Украины и ЕС (MiCA),
                                          биржи, налоги, платёжные инструменты
  😁 10:30, 13:30, 15:00, 18:00, 19:30  — короткий живой пост с иронией
  🌙 21:30                              — итог дня: цена BTC, индекс страха и жадности,
                                          креативный перечень самых ярких новостей дня

Как работает пост-новость:
  1. Собирает свежие новости (последние 24 часа) из RSS крупных крипто-сайтов.
  2. Gemini выбирает ОДНУ самую обсуждаемую историю, которой ещё не было в канале.
  3. Бот открывает саму статью и даёт Gemini её полный текст — так меньше неточностей.
  4. Gemini пишет пост на украинском; бот публикует его с картинкой из статьи
     и запоминает в posted.json, чтобы не повторяться.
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


def _times(name, default):
    return [t.strip() for t in os.getenv(name, default).split(",") if t.strip()]


# Время постов (по Берлину), формат ЧЧ:ММ через запятую.
NEWS_TIMES = _times("NEWS_TIMES", "9:00,16:30,21:00")
# Новости для украинцев: законы Украины и ЕС (MiCA), биржи, налоги, платёжные инструменты
UKRAINE_TIMES = _times("UKRAINE_TIMES", "12:00")
LIVELY_TIMES = _times("LIVELY_TIMES", "10:30,13:30,15:00,18:00,19:30")
SUMMARY_TIMES = _times("SUMMARY_TIMES", "21:30")
MANUAL_STYLE = os.getenv("POST_STYLE", "news")  # для ручного запуска: news, lively или summary
SLOT_WINDOW_MIN = 90  # GitHub часто опаздывает — пост выходит, если опоздание до 1,5 часа (берётся самый поздний слот)
LANGUAGE = os.getenv("POST_LANGUAGE", "українською мовою")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHANNEL = os.getenv("TELEGRAM_CHANNEL", "")  # например @my_crypto_channel
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "")  # можно задать вручную; иначе бот выберет сам
GEMINI_API = "https://generativelanguage.googleapis.com/v1beta"
PREFERRED_MODELS = [m.strip() for m in os.getenv("PREFERRED_MODELS", "gemini-3.8-flash,gemini-3.6-flash,gemini-3-flash-preview").split(",") if m.strip()]
GEMINI_TIME_BUDGET = 6 * 60  # не дольше 6 минут на один запрос к ИИ
GEMINI_ROUNDS = 2            # кругов по моделям при перегрузке (было 4) — неудачные попытки тоже съедают дневной лимит
GEMINI_PAUSE = 13            # секунд между попытками: бесплатно 5 запросов в минуту на модель

FORCE = os.getenv("FORCE", "false").lower() == "true"     # запуск вручную — постить сразу
DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"  # не отправлять, только показать

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "posted.json")
MAX_AGE_HOURS = 24
MAX_ITEMS_FOR_AI = 80
ARTICLE_CHARS = 6000  # сколько текста статьи отдаём ИИ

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

def _gnews(query):
    from urllib.parse import quote_plus
    return f"https://news.google.com/rss/search?q={quote_plus(query + ' when:3d')}&hl=uk&gl=UA&ceid=UA:uk"


# Источники для «украинского» слота. True — брать только новости с крипто-словами (общие ленты).
UKRAINE_FEEDS = {
    "Google News: закони і податки": (_gnews(
        "віртуальні активи OR криптовалюти податок OR криптовалюта закон OR НКЦПФР криптовалюта "
        "OR НБУ криптовалюта OR MiCA"), False),
    "Google News: біржі і платежі": (_gnews(
        "криптобіржа OR криптокартка OR Binance Україна OR WhiteBIT OR Bybit Україна OR OKX Україна "
        "OR купити криптовалюту гривні"), False),
    "Cointelegraph MiCA": ("https://cointelegraph.com/rss/tag/mica", False),
    "Cointelegraph Regulation": ("https://cointelegraph.com/rss/tag/regulation", False),
    "Економічна правда": ("https://www.epravda.com.ua/rss/", True),
}
UKRAINE_MAX_AGE_HOURS = 72
CRYPTO_WORDS = re.compile(r"крипт|біткоїн|біткойн|віртуальн\w* актив|блокчейн|стейблкоїн|токен|MiCA|"
                          r"bitcoin|crypto|binance|whitebit", re.I)
UKRAINE_WORDS = re.compile(r"україн|украин|ukrain|нбу|нкцпфр|податк|податок|mica|esma|\beu\b|європ|"
                           r"єс\b|europe|euro|binance|whitebit|bybit|okx|monobank|приватбанк|"
                           r"p2p|карт|card|tax|regulat|licen|ліценз|закон", re.I)

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; CryptoNewsBot/1.0)"}
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9,uk;q=0.8",
}

MONTHS_UK = ["січня", "лютого", "березня", "квітня", "травня", "червня",
             "липня", "серпня", "вересня", "жовтня", "листопада", "грудня"]
FNG_UK = {
    "extreme fear": ("Екстремальний страх", "😱"),
    "fear": ("Страх", "😨"),
    "neutral": ("Нейтрально", "😐"),
    "greed": ("Жадібність", "🤑"),
    "extreme greed": ("Екстремальна жадібність", "🚀"),
}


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
    state["slots"] = state["slots"][-60:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def current_slot():
    """Возвращает (метка слота, вид поста) или (None, None), если сейчас не время поста.
    Если подходят несколько слотов (например 21:00 и 21:30), берётся самый поздний."""
    now = dt.datetime.now(TIMEZONE)
    if FORCE:
        style = MANUAL_STYLE if MANUAL_STYLE in ("news", "lively", "summary", "ukraine") else "news"
        return now.strftime("%Y-%m-%d %H:%M manual"), style
    minutes_now = now.hour * 60 + now.minute
    best = None
    for times, style in ((NEWS_TIMES, "news"), (UKRAINE_TIMES, "ukraine"),
                         (LIVELY_TIMES, "lively"), (SUMMARY_TIMES, "summary")):
        for t in times:
            h, m = (int(x) for x in t.split(":"))
            start = h * 60 + m
            if start <= minutes_now < start + SLOT_WINDOW_MIN and (best is None or start > best[0]):
                best = (start, now.strftime("%Y-%m-%d ") + f"{h:02d}:{m:02d}", style)
    return (best[1], best[2]) if best else (None, None)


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


def decode_google_link(url):
    """Раскрывает ссылку Google News (news.google.com/rss/articles/…) в настоящий адрес статьи.
    Google прячет адрес: берём подпись со страницы новости и спрашиваем у Google сам адрес."""
    found = re.search(r"/articles/([^/?#]+)", url)
    if not found:
        return ""
    gid = found.group(1)
    for page_url in (f"https://news.google.com/articles/{gid}", f"https://news.google.com/rss/articles/{gid}"):
        try:
            page = requests.get(page_url, headers=BROWSER_HEADERS, timeout=20).text
            sig = re.search(r'data-n-a-sg="([^"]+)"', page)
            ts = re.search(r'data-n-a-ts="([^"]+)"', page)
            if not sig or not ts:
                continue
            inner = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
                     f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{gid}",{ts.group(1)},"{sig.group(1)}"]')
            r = requests.post("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                              headers={**BROWSER_HEADERS,
                                       "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
                              data={"f.req": json.dumps([[["Fbv4je", inner]]])}, timeout=20)
            r.raise_for_status()
            chunk = r.text.split("\n\n", 1)[1]
            data = json.loads(chunk)
            real = json.loads(data[0][2])[1]
            if isinstance(real, str) and real.startswith("http") and "news.google.com" not in real:
                return real
        except Exception as e:
            print(f"[!] Не удалось раскрыть ссылку Google News ({page_url[:40]}…): {e}")
    return ""


def resolve_google_link(url):
    """Google News даёт ссылку-переадресацию — пробуем узнать настоящий адрес статьи."""
    if "news.google.com" not in url:
        return url
    real = decode_google_link(url)
    if real:
        return real
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=20, allow_redirects=True)
        if "news.google.com" not in r.url:
            return r.url
        for pattern in (r'data-n-au="(https?://[^"]+)"', r'<a[^>]+href="(https?://(?!news\.google|www\.google)[^"]+)"'):
            found = re.search(pattern, r.text)
            if found:
                return html.unescape(found.group(1))
    except Exception as e:
        print(f"[!] Не удалось раскрыть ссылку Google News: {e}")
    return url


def fetch_news(feeds=None, max_age_hours=MAX_AGE_HOURS):
    """feeds: {имя: url} или {имя: (url, только_крипто_новости)}."""
    now = dt.datetime.now(dt.timezone.utc)
    items = []
    for source, cfg in (feeds or FEEDS).items():
        url, crypto_only = cfg if isinstance(cfg, tuple) else (cfg, False)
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
                if age_h > max_age_hours or age_h < -2:
                    continue
            else:
                age_h = None
            content = " ".join(c.get("value", "") for c in entry.get("content") or [])
            summary = clean_text(entry.get("summary") or entry.get("description"))
            if crypto_only and not CRYPTO_WORDS.search(title + " " + summary):
                continue
            real_source = source
            if "news.google.com" in url:
                src_tag = entry.get("source") or {}
                real_source = src_tag.get("title") or source
                summary = title  # у Google News описание — это просто заголовок
                image = ""       # картинка в ленте Google — это значок Google, берём из самой статьи
            else:
                image = image_from_entry(entry)
            items.append({
                "source": real_source,
                "title": title,
                "link": link,
                "summary": summary,
                "rss_text": clean_text(content or entry.get("summary") or "", ARTICLE_CHARS),
                "image": image,
                "age_h": age_h,
            })
            count += 1
        print(f"[ok] {source}: {count} свежих новостей")
    return items


def normalize_link(link):
    return link.split("?")[0].rstrip("/").lower()


# ---- защита от повторов по смыслу заголовка (как у пражского бота, 8.12.2026) ----
REPEAT_DAYS = 3          # сколько дней помнить опубликованные истории
REPEAT_SIMILARITY = 0.6  # доля общих слов, при которой заголовки считаются одной историей


def title_words(title):
    """Значимые слова заголовка: без хвоста « - Источник», без коротких слов, в нижнем регистре."""
    t = str(title or "")
    parts = re.split(r"\s+[-–—|]\s+", t)
    if len(parts) > 1 and len(parts[-1]) <= 40:  # хвост с названием сайта (« - Cointelegraph»)
        t = " ".join(parts[:-1])
    return {w[:6] for w in re.findall(r"[^\W\d_]{4,}", t.lower())}


def same_story(a, b):
    wa, wb = title_words(a), title_words(b)
    if len(wa) < 3 or len(wb) < 3:
        return False
    common = len(wa & wb)
    return common >= 4 and common / min(len(wa), len(wb)) >= REPEAT_SIMILARITY


def recent_posted(state, days=REPEAT_DAYS):
    border = (dt.datetime.now(TIMEZONE) - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    return [p for p in state["posted"] if p.get("date", "") >= border]


def already_posted(item_title, link, state):
    """True, если эта статья (по ссылке — за всё время) или эта же история (за REPEAT_DAYS дней) уже выходили."""
    key = normalize_link(link)
    if any(normalize_link(p["link"]) == key for p in state["posted"]):
        return True
    return any(same_story(item_title, p.get("source_title")) or same_story(item_title, p.get("headline"))
               for p in recent_posted(state))


def load_article(url):
    """Открывает статью: возвращает (полный текст, картинка og:image)."""
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=20)
        r.raise_for_status()
        page = r.text[:800000]
    except Exception as e:
        print(f"[!] Не удалось открыть статью: {e}")
        return "", ""

    image = ""
    for prop in ("og:image", "twitter:image"):
        for pattern in (rf'<meta[^>]+(?:property|name)=["\']{prop}["\'][^>]+content=["\']([^"\']+)',
                        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{prop}["\']'):
            found = re.search(pattern, page, re.I)
            if found and found.group(1).startswith("http"):
                image = html.unescape(found.group(1))
                break
        if image:
            break

    body = re.sub(r"(?is)<(script|style|noscript|nav|header|footer|aside|form)[^>]*>.*?</\1>", " ", page)
    article = re.search(r"(?is)<article[^>]*>(.*?)</article>", body)
    if article:
        body = article.group(1)
    paragraphs = [clean_text(p, 2000) for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", body)]
    paragraphs = [p for p in paragraphs if len(p) > 40]
    text = "\n".join(paragraphs)[:ARTICLE_CHARS]
    return text, image


# ----------------------------- GEMINI -----------------------------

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
    # С 14.12.2026: берём только модели с бесплатным лимитом (у 3.7/3.5 его нет, flash-latest = та же 3.8)
    print(f"[..] Flash-модели у Google: {', '.join(names)}")
    usable = [m for m in PREFERRED_MODELS if m in names]
    if usable:
        print(f"[ok] Модели Gemini по порядку: {', '.join(usable)}")
        return usable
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


_MODELS_CACHE = []


def ask_gemini(prompt, required_field):
    """Пробует модели по очереди; при перегрузке Google ждёт и повторяет. Возвращает JSON-ответ."""
    if not _MODELS_CACHE:
        _MODELS_CACHE.extend(list_gemini_models())
    models = _MODELS_CACHE
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.7, "responseMimeType": "application/json"},
    }
    deadline = time.time() + GEMINI_TIME_BUDGET
    last_error = None
    for round_no in range(1, GEMINI_ROUNDS + 1):
        for model in list(models):
            if time.time() > deadline:
                raise RuntimeError(f"Gemini не ответил вовремя: {last_error}")
            try:
                r = requests.post(f"{GEMINI_API}/models/{model}:generateContent",
                                  params={"key": GEMINI_KEY}, json=body, timeout=60)
                if r.status_code == 404:
                    models.remove(model)
                    raise LookupError(f"модель {model} недоступна")
                if r.status_code == 429 and "PerDay" in r.text:
                    models.remove(model)
                    raise LookupError(f"у модели {model} кончился дневной лимит — больше её не трогаем")
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
                result = json.loads(text)
                if not result.get(required_field) and result.get(required_field) != 0:
                    raise ValueError(f"в ответе нет поля «{required_field}»")
                print(f"[ok] Gemini ({model}) ответил")
                # удачную модель ставим первой для следующих запросов
                models.remove(model)
                models.insert(0, model)
                return result
            except Exception as e:
                last_error = e
                print(f"[!] Gemini {model}, круг {round_no}: {e}")
                time.sleep(GEMINI_PAUSE)
        if not models or round_no == GEMINI_ROUNDS:
            break
        pause = 60
        print(f"[..] Google перегружен — ждём {pause} сек и пробуем снова")
        time.sleep(pause)
    raise RuntimeError(f"Gemini не ответил: {last_error}")


def news_list(items):
    lines = []
    for i, it in enumerate(items):
        age = f"{it['age_h']:.0f} год. тому" if it["age_h"] is not None else "нещодавно"
        lines.append(f"[{i}] ({it['source']}, {age}) {it['title']} — {it['summary'][:200]}")
    return "\n".join(lines)


def pick_prompt(items, recent_titles, style):
    recent = "\n".join(f"- {t}" for t in recent_titles) or "- (поки нічого)"
    if style == "ukraine":
        return f"""Ти — редактор українського Telegram-каналу про криптовалюти.
Обери ОДНУ свіжу новину, найважливішу саме для УКРАЇНЦІВ (в Україні та в ЄС), на одну з тем:
- законодавство України про криптовалюти та віртуальні активи (Рада, НБУ, НКЦПФР, Мінфін);
- регулювання в Європі: MiCA, ESMA, ліцензії, заборони, вимоги до бірж і стейблкоїнів;
- правила роботи бірж для українців (Binance, WhiteBIT, Bybit, OKX тощо): верифікація, обмеження, P2P, виведення;
- податки на криптовалюту в Україні та країнах ЄС;
- зручні платіжні інструменти: криптокартки, купівля/продаж за гривню чи євро, перекази.
Новина має бути саме про ці теми, а не просто про ціни. Уникай реклами.
Якщо жодна новина не підходить — поверни {{"index": -1, "related": []}}.

ДУЖЕ ВАЖЛИВО: не обирай історію, яка вже була в каналі — навіть якщо про неї пише інше джерело
або заголовок звучить інакше (та сама подія, той самий закон, те саме рішення = та сама історія).
Виняток — НОВИЙ ЕТАП історії (закон ухвалили/підписали, нові конкретні цифри чи дати) — тоді це нова новина.
Вже опубліковано за останні дні (наші заголовки й заголовки статей):
{recent}

Новини:
{news_list(items)}

Поверни ТІЛЬКИ JSON:
{{"index": <номер новини або -1>, "related": [<номери інших новин про ту саму історію>]}}"""
    if style == "lively":
        what = ("історію з емоцією, яку зараз обговорюють: скандал, паніка, фейк, курйоз, "
                "різкий рух ціни, гучна заява відомої людини")
    else:
        what = ("історію, яку зараз найбільше обговорюють: її пишуть кілька різних джерел, вона важлива "
                "для ринку або дуже цікава читачам (ціни BTC/ETH, ETF, регулювання, великі зломи, "
                "рішення великих компаній, тренди)")
    return f"""Ти — редактор популярного Telegram-каналу про криптовалюти.
Нижче — свіжі новини з різних крипто-сайтів за останню добу.
Обери ОДНУ {what}. Уникай рекламних, дрібних і суто технічних новин.

ДУЖЕ ВАЖЛИВО: не обирай історію, яка вже була в каналі — навіть якщо про неї пише інше джерело
або заголовок звучить інакше (та сама подія, той самий закон, те саме рішення = та сама історія).
Виняток — НОВИЙ ЕТАП історії (закон ухвалили/підписали, нові конкретні цифри чи дати) — тоді це нова новина.
Вже опубліковано за останні дні (наші заголовки й заголовки статей):
{recent}

Новини:
{news_list(items)}

Поверни ТІЛЬКИ JSON:
{{"index": <номер головної новини>, "related": [<номери інших новин про ту саму історію>]}}"""


# С 13.12.2026 (решение пользователя): стиль «спокойный редактор», как у пражского бота.
STYLE_RULES = """ПРАВИЛА СТИЛЮ (обов'язково):
1. Пиши як спокійний живий редактор каналу про криптовалюти: по суті, з фокусом на практичну користь для читачів.
2. ЗАБОРОНЕНО: жарти, іронія, мораль у кінці, заклики «стежте за оновленнями», знаки оклику, запитання до читачів.
   Закінчуй текст останнім корисним фактом.
3. Заголовок — БЕЗ емодзі, просто зміст новини.
4. У тексті — максимум ОДНЕ емодзі і лише там, де воно справді доречне (можна й без жодного).
5. Не використовуй довге тире «—», пиши дефіс «-» або коми.
6. Назви компаній, бірж, монет, марок і моделей, законів і абревіатури копіюй ТОЧНО як у статті.
7. Якщо є умови, строки, перелік змін - оформи коротким списком, кожен пункт з нового рядка через «- ».
8. НЕ давай обіцянок від імені каналу («розповімо», «повідомимо», «стежимо»).
9. Не копіюй чужі тексти — пиши своїми словами.
10. Номери телефонів, адреси, дати, суми, ціни, e-mail переписуй зі статті ТОЧНО, нічого не пропускай.
    Якщо пишеш «телефонуйте», «пишіть», «звертайтесь» - поруч обов'язково має бути сам номер / адреса.
    Якщо в статті цього немає - напиши «подробиці - у джерелі», а не «за спеціальним номером»."""


NEWS_TASK = """Напиши пост {lang} з двох частин:
1) "news" — сама новина СУХОЮ, ОФІЦІЙНОЮ мовою, як в інформаційному агентстві:
   2-4 речення, лише факти — що сталося, хто, коли, які цифри. Без емоцій і оцінок.
2) "discussion" — спокійне пояснення простою мовою:
   2 короткі абзаци (розділи їх порожнім рядком), 4-6 речень разом — що ця новина
   означає і що вона може принести далі звичайним людям та інвесторам, на що звернути увагу.
   Не обіцяй прибутків і не давай прямих порад «купуй/продавай».
3) "summary" — 1-2 короткі речення (до 200 символів): суть новини для тих, хто не розгортає повний текст
   (з 27.12.2026 повна новина в каналі згорнута, видно лише заголовок і "summary"). Не повторюй дослівно перше речення "news".
""" + STYLE_RULES + """
Поверни ТІЛЬКИ JSON такого вигляду:
{{
  "headline": "<короткий заголовок без емодзі, до 90 символів>",
  "summary": "<1-2 речення суті, до 200 символів>",
  "news": "<суха новина>",
  "discussion": "<обговорення>",
  "tickers": ["BTC", "..."],
  "hashtags": ["#Bitcoin", "..."]
}}
ТЕГИ (англійською, щоб розуміли трейдери з усього світу):
- "tickers": тікери монет, про які РЕАЛЬНО йдеться в новині (наприклад "BTC", "ETH", "SOL"), 0-4 штуки,
  без знака $; якщо конкретної монети немає — порожній список;
- "hashtags": 2-4 тематичні хештеги англійською в стилі CamelCase без пробілів
  (наприклад "#Bitcoin", "#ETF", "#Regulation", "#Hack", "#DeFi", "#Whales", "#Stablecoins")."""

LIVELY_TASK = """Напиши КОРОТКИЙ пост {lang} — як редактор популярного крипто-каналу,
що спокійно розповідає підписникам яскраву новину.
Формат:
- заголовок — просто зміст події, без емодзі;
- далі 3-5 коротких абзаців по 1-2 речення, розділених порожнім рядком:
  суть простими словами, важливі деталі, що це означає для читачів.
Без хештегів і тікерів у самому тексті, без посилань, без закликів купувати/продавати.
Не копіюй чужі пости — пиши своїми словами.
Окремо "summary" — 1-2 короткі речення (до 200 символів) суті: з 27.12.2026 текст "body" в каналі згорнутий,
видно лише заголовок і "summary". Не повторюй дослівно перший абзац "body".
""" + STYLE_RULES + """
Поверни ТІЛЬКИ JSON такого вигляду:
{{
  "headline": "<заголовок без емодзі, до 80 символів>",
  "summary": "<1-2 речення суті, до 200 символів>",
  "body": "<короткі абзаци, розділені порожнім рядком>",
  "tickers": ["BTC", "..."],
  "hashtags": ["#Bitcoin", "..."]
}}
ТЕГИ (англійською, щоб розуміли трейдери з усього світу):
- "tickers": тікери монет, про які РЕАЛЬНО йдеться в новині (наприклад "BTC", "ETH", "SOL"), 0-4 штуки,
  без знака $; якщо конкретної монети немає — порожній список;
- "hashtags": 2-4 тематичні хештеги англійською в стилі CamelCase без пробілів
  (наприклад "#Bitcoin", "#ETF", "#Regulation", "#Hack", "#DeFi", "#Whales", "#Stablecoins")."""


UKRAINE_EXTRA = """
ОСОБЛИВІСТЬ: це рубрика для українців. В обговоренні простими словами поясни,
що ця новина означає САМЕ для українців (в Україні або тих, хто живе в ЄС):
чи змінюється щось для їхніх бірж, карток, податків, документів; що варто перевірити чи зробити.
Не давай юридичних чи податкових порад як остаточних — радь уточнювати деталі в офіційних джерелах.
У "hashtags" додай доречні теги, наприклад "#Ukraine", "#MiCA", "#CryptoTax", "#Regulation", "#Exchanges"."""


def write_prompt(main_item, related, article_text, style):
    others = "\n".join(f"- ({it['source']}) {it['title']} — {it['summary'][:200]}" for it in related[:4])
    task = (LIVELY_TASK if style == "lively" else NEWS_TASK).format(lang=LANGUAGE)
    if style == "ukraine":
        task += UKRAINE_EXTRA
    return f"""Ти — автор популярного українського Telegram-каналу про криптовалюти.

Головна новина ({main_item['source']}): {main_item['title']}
Короткий опис: {main_item['summary']}

Текст статті:
{article_text or '(текст статті недоступний — спирайся на заголовок і опис)'}

Інші джерела про цю ж історію:
{others or '- (немає)'}

ВАЖЛИВО: використовуй лише факти з цих матеріалів. Нічого не вигадуй —
ні цифр, ні цитат, ні подробиць, яких тут немає.

НЕ ВТРАЧАЙ ГОЛОВНИЙ КОНТЕКСТ: заголовок і текст поста мають передавати головне з заголовка статті —
привід, причину, місце й подію (наприклад, якщо стаття «пожертвує 100 млн після ударів по Запоріжжю» —
у пості обов'язково має бути «після ударів по Запоріжжю»). Не обрізай новину до однієї деталі.

{task}"""


# ----------------------------- ИТОГ ДНЯ -----------------------------

def get_btc():
    r = requests.get("https://api.coingecko.com/api/v3/simple/price",
                     params={"ids": "bitcoin", "vs_currencies": "usd", "include_24hr_change": "true"},
                     headers=HEADERS, timeout=20)
    r.raise_for_status()
    data = r.json()["bitcoin"]
    return float(data["usd"]), float(data.get("usd_24h_change") or 0)


def get_fear_greed():
    r = requests.get("https://api.alternative.me/fng/", params={"limit": 2}, headers=HEADERS, timeout=20)
    r.raise_for_status()
    rows = r.json()["data"]
    today = rows[0]
    yesterday = int(rows[1]["value"]) if len(rows) > 1 else None
    return int(today["value"]), today["value_classification"], yesterday


def summary_prompt(today_titles, items):
    published = "\n".join(f"- {t}" for t in today_titles) or "- (сьогодні ще нічого)"
    return f"""Ти — автор популярного українського Telegram-каналу про криптовалюти.
Зроби вечірній підсумок дня {LANGUAGE}.

Що сьогодні вийшло в нашому каналі:
{published}

Інші свіжі новини за добу:
{news_list(items[:50])}

Обери 4-6 НАЙЯСКРАВІШИХ подій дня (в першу чергу — ті, що були в каналі, плюс найгучніші з інших).
Для кожної напиши ОДИН короткий спокійний рядок по суті, БЕЗ емодзі, без жартів та іронії, без знаків оклику.
Лише факти з цих матеріалів, нічого не вигадуй. Без посилань і хештегів.
ЗАБОРОНЕНО писати будь-які суми, ціни, відсотки та інші числа (долари, BTC, %, мільйони тощо) —
лише суть події та емоція. Наприклад, замість «перемістив 4650 BTC на $241 млн» пиши
«перемістив величезну суму біткоїнів».
Не використовуй довге тире «—», пиши дефіс «-». Назви бірж, монет і компаній - точно як у матеріалах.
Поверни ТІЛЬКИ JSON:
{{"items": ["<рядок>", "..."]}}"""


def build_summary(state, items):
    now = dt.datetime.now(TIMEZONE)
    esc = lambda s: html.escape(str(s or "").strip())
    lines = [f"<b>Підсумки дня · {now.day} {MONTHS_UK[now.month - 1]}</b>"]

    market = []
    try:
        price, change = get_btc()
        arrow = "▲" if change >= 0 else "▼"
        market.append(f"<b>Біткоїн:</b> ${price:,.0f}".replace(",", " ")
                      + f"  {arrow} {abs(change):.1f}% за добу")
    except Exception as e:
        print(f"[!] Не удалось получить цену BTC: {e}")
    try:
        value, cls, yesterday = get_fear_greed()
        name, emoji = FNG_UK.get(cls.lower(), (cls, "📊"))
        line = f"<b>Індекс страху і жадібності:</b> {value} - {name}"
        if yesterday is not None:
            line += f" (вчора {yesterday})"
        market.append(line)
    except Exception as e:
        print(f"[!] Не удалось получить индекс страха и жадности: {e}")
    if market:
        lines.append("\n".join(market))

    today = now.strftime("%Y-%m-%d")
    today_titles = [p["headline"] for p in state["posted"] if p.get("date") == today and p.get("headline")]
    try:
        digest = ask_gemini(summary_prompt(today_titles, items), "items")
        # страховка: строки с суммами/процентами выбрасываем, даже если ИИ их всё-таки написал
        money = re.compile(r"\$|%|€|\d[\d\s.,]*\s*(млн|млрд|тис|трлн|BTC|ETH|USD|USDT|дол)", re.I)
        points = ["- " + esc(EMOJI_RE.sub("", str(p)).strip().lstrip("-• ").strip())
                  for p in digest.get("items", [])[:6] if str(p).strip() and not money.search(str(p))]
        if points:
            lines.append("<b>Найяскравіше за день:</b>\n" + "\n".join(points))
    except Exception as e:
        print(f"[!] ИИ не ответил, итог будет без перечня новостей: {e}")

    if len(lines) == 1:
        return ""
    lines.append(html.escape(tag_line(["BTC"], ["#CryptoMarket", "#FearAndGreed"])))
    return "\n\n".join(lines)


# ----------------------------- TELEGRAM -----------------------------

CHANNEL_TAG = os.getenv("CHANNEL_HASHTAG", "#CryptoNews")


def tag_line(tickers, hashtags):
    """Строка тегов в конце поста: $BTC $ETH #Bitcoin #ETF #CryptoNews (только латиница)."""
    seen, out = set(), []
    for t in (tickers or [])[:4]:
        t = re.sub(r"[^A-Za-z0-9]", "", str(t)).upper()
        if 1 < len(t) <= 6 and not t.isdigit() and t not in seen:
            seen.add(t)
            out.append(f"${t}")
    channel = re.sub(r"[^A-Za-z0-9_]", "", CHANNEL_TAG)
    seen.add(channel.lower())
    for h in list(hashtags or [])[:4]:
        h = re.sub(r"[^A-Za-z0-9_]", "", str(h))
        if len(h) > 1 and not h.isdigit() and h.lower() not in seen:
            seen.add(h.lower())
            out.append(f"#{h}")
    out.append(f"#{channel}")
    return " ".join(out)


# с 27.12.2026 (решение пользователя): видно заголовок + 1-2 предложения сути, полный текст — свёрнутая цитата
# Telegram (раскрывается по нажатию). Новости, рубрика 🇺🇦 и живые посты; итог дня — открытый (build_summary).
COLLAPSE_FULL_TEXT = True


def _summary(choice, style):
    s = str(choice.get("summary") or "").strip()
    if s:
        return s
    src = str(choice.get("body" if style == "lively" else "news") or "").strip()
    m = re.match(r"(.+?[.!?])(\s|$)", src, re.S)
    return (m.group(1) if m else src[:200]).strip()


def format_post(choice, item, style="news"):
    esc = lambda s: html.escape(str(s or "").strip())
    tags = tag_line(choice.get("tickers"), choice.get("hashtags"))
    headline = f"<b>{esc(EMOJI_RE.sub('', str(choice.get('headline') or '')))}</b>"
    if style == "lively":
        body = esc(choice.get("body"))
        if COLLAPSE_FULL_TEXT and body:
            body = f"{esc(_summary(choice, style))}\n\n<blockquote expandable>{body}</blockquote>"
        return f"{headline}\n\n{body}\n\n{esc(tags)}"
    full = "\n\n".join(p for p in (esc(choice.get("news")),
                                    esc(choice.get('discussion')) if str(choice.get("discussion") or "").strip() else "") if p)
    if COLLAPSE_FULL_TEXT and full:
        full = f"{esc(_summary(choice, style))}\n\n<blockquote expandable>{full}</blockquote>"
    parts = [
        headline,
        full,
        f'🔗 <a href="{html.escape(item["link"], quote=True)}">Джерело: {esc(item["source"])}</a>',
    ]
    if tags:
        parts.append(esc(tags))
    return "\n\n".join(p for p in parts if p)


def send_to_telegram(text, image=""):
    """Картинка показывается НАД текстом; превью-баннер сайта не показывается."""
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


EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u2B00-\u2BFF]+")


def publish(text, image):
    text = text.replace("—", "-").replace("–", "-")  # длинное тире → дефис (правило 13.12.2026)
    print("\n----- ПОСТ -----\n" + text + "\n----------------\n")
    print(f"[ok] Картинка: {image or 'нет'}")
    if DRY_RUN:
        print("DRY_RUN: в Telegram не отправляем.")
        return False
    send_to_telegram(text, image)
    return True


# ----------------------------- ГЛАВНОЕ -----------------------------

STYLE_NAMES = {"news": "новость + обсуждение", "lively": "живой короткий", "summary": "итог дня",
               "ukraine": "новость для украинцев"}


def main():
    slot, style = current_slot()
    if not slot:
        print("Сейчас не время для поста — выходим.")
        return
    print(f"Слот: {slot}, вид: {STYLE_NAMES[style]}")
    state = load_state()
    if slot in state["slots"]:
        print(f"В слоте {slot} пост уже был — выходим.")
        return

    if not DRY_RUN and (not TELEGRAM_TOKEN or not TELEGRAM_CHANNEL):
        sys.exit("Не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHANNEL")
    if not GEMINI_KEY:
        sys.exit("Не задан GEMINI_API_KEY")

    all_items = fetch_news()
    if style == "ukraine":
        ua_items = fetch_news(UKRAINE_FEEDS, UKRAINE_MAX_AGE_HOURS)
        relevant = [it for it in all_items if UKRAINE_WORDS.search(it["title"] + " " + it["summary"])]
        print(f"[ok] Для украинской рубрики: {len(ua_items)} из спец-лент + {len(relevant)} подходящих из общих")

    # ---- итог дня ----
    if style == "summary":
        text = build_summary(state, all_items)
        if not text:
            print("[!] Не удалось собрать итог дня — пропускаем.")
            return
        fng_image = "https://alternative.me/crypto/fear-and-greed-index.png?d=" + \
                    dt.datetime.now(TIMEZONE).strftime("%Y%m%d")
        if publish(text, fng_image):
            state["slots"].append(slot)
            save_state(state)
        return

    # ---- обычный, украинский или живой пост ----
    posted_links = {normalize_link(p["link"]) for p in state["posted"]}
    posted_titles = {p.get("source_title", "").lower() for p in state["posted"]}

    def prepare(raw):
        seen, out = set(), []
        for it in raw:
            key = normalize_link(it["link"])
            if key in seen:
                continue
            seen.add(key)
            if key in posted_links or already_posted(it["title"], it["link"], state):
                continue
            out.append(it)
        return sorted(out, key=lambda x: x["age_h"] if x["age_h"] is not None else 99)[:MAX_ITEMS_FOR_AI]

    items = prepare(all_items)
    recent = recent_posted(state)
    recent_titles = ([p["headline"] for p in recent if p.get("headline")][-20:]
                     + [p["source_title"] for p in recent if p.get("source_title")][-20:])
    try:
        pick = None
        if style == "ukraine":
            ua_pool = prepare(ua_items + relevant)
            if ua_pool:
                pick = ask_gemini(pick_prompt(ua_pool, recent_titles, "ukraine"), "index")
                if isinstance(pick.get("index"), int) and 0 <= pick["index"] < len(ua_pool):
                    items = ua_pool
                else:
                    pick = None
            if pick is None:
                print("[..] Свежих новостей для украинцев нет — публикую обычную новость")
                style = "news"
        if not items:
            print("Новых новостей не нашлось — пропускаем этот раз.")
            return
        for attempt in (1, 2):
            if pick is None:
                pick = ask_gemini(pick_prompt(items, recent_titles, style), "index")
            index = pick.get("index")
            if not isinstance(index, int) or not 0 <= index < len(items):
                raise ValueError(f"неверный номер новости: {index}")
            item = items[index]
            if "news.google.com" in item["link"]:
                item["link"] = resolve_google_link(item["link"])
                print(f"[ok] Настоящая ссылка: {item['link']}")
            # ссылка Google News раскрывается только теперь — проверяем, не было ли этой статьи в канале
            if not already_posted(item["title"], item["link"], state):
                break
            print(f"[!] Это уже было в канале: {item['link']} — выбираем другую новость")
            items.pop(index)
            pick = None
            if attempt == 2 or not items:
                raise RuntimeError("подходящей новой новости не нашлось")
        related = [items[j] for j in pick.get("related", [])
                   if isinstance(j, int) and 0 <= j < len(items) and j != index]
        print(f"[ok] Выбрана новость: ({item['source']}) {item['title']}")

        article_text, page_image = load_article(item["link"])
        if len(article_text) < 300 and len(item.get("rss_text", "")) > len(article_text):
            article_text = item["rss_text"]
        print(f"[ok] Текст статьи: {len(article_text)} символов")

        choice = ask_gemini(write_prompt(item, related, article_text, style),
                            "body" if style == "lively" else "news")
    except Exception as e:
        # Без ИИ не публикуем (иначе пост вышел бы на английском) — ждём следующего раза.
        print(f"[!] ИИ не ответил, этот пост пропускаем: {e}")
        return

    text = format_post(choice, item, style)
    image = item.get("image") or page_image
    if not publish(text, image):
        return

    today = dt.datetime.now(TIMEZONE).strftime("%Y-%m-%d")
    for it in [item] + related:
        state["posted"].append({
            "date": today,
            "link": it["link"],
            "headline": choice.get("headline") if it is item else "",
            "source_title": it["title"],
        })
    state["slots"].append(slot)
    save_state(state)


if __name__ == "__main__":
    main()
