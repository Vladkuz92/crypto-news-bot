# Крипто-новости в Telegram-канал

Бот 9 раз в день: в 9:00, 12:00, 15:00, 16:30, 18:00, 21:00 — новость + обсуждение, в 10:30, 13:30, 19:30 — короткий живой пост (по Берлину) находит самую обсуждаемую
крипто-новость, которой ещё не было в канале, и публикует короткий пост на украинском.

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

Дальше бот работает сам. Время постов меняется в `bot.py` (`POST_TIMES`) и в расписании `.github/workflows/crypto-news.yml`.
