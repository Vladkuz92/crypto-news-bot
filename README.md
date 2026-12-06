# Крипто-новости в Telegram-канал

Бот 10 раз в день (по Берлину): 📰 9:00, 16:30, 21:00 — новость + обсуждение; 🇺🇦 12:00 — новость для украинцев (законы Украины и ЕС, MiCA, биржи, налоги, платежи); 😁 10:30, 13:30, 15:00, 18:00, 19:30 — короткий живой пост; 🌙 21:30 — итог дня (цена BTC, индекс страха и жадности, самые яркие новости).

## Что нужно один раз настроить

1. **Бот**: в Telegram открыть @BotFather → `/newbot` → получить токен.
   Добавить бота в свой канал **администратором** (право «Публикация сообщений»).
2. **Ключ Gemini** (бесплатно): https://aistudio.google.com/apikey → «Create API key».
3. **GitHub**: создать репозиторий и загрузить в него все файлы этой папки
   (включая скрытую папку `.github`).
4. В репозитории: Settings → Secrets and variables → Actions → New repository secret:
   - `TELEGRAM_BOT_TOKEN` — токен от BotFather
   - `TELEGRAM_CHANNEL` — адрес канала, например `@my_crypto_channel`
   - `GEMINI_API_KEY` — ключ Gemini
5. Проверка: вкладка **Actions** → «Crypto news to Telegram» → **Run workflow** —
   пост сразу появится в канале.

Дальше бот работает сам. Время постов меняется в `bot.py` (`NEWS_TIMES`, `LIVELY_TIMES`, `SUMMARY_TIMES`) и в расписании `.github/workflows/crypto-news.yml`.
