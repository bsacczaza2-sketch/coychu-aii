# coychu ai — Telegram Business

AI-помощник на Python, совместимый с Telegram Business webhook.

## Поддержка Business
- Получает `business_connection` и `business_message`.
- Отвечает от имени подключённого бизнес-аккаунта через `business_connection_id`.
- Проверяет `is_enabled` и право `can_reply`.
- После перезапуска восстанавливает данные соединения через `getBusinessConnection`.
- Также поддерживает обычные личные чаты с ботом.

## Переменные Render
- `TELEGRAM_BOT_TOKEN` — токен бота от BotFather.
- `GEMINI_API_KEY` — API-ключ Gemini.
- `WEBHOOK_SECRET` — случайная строка из латинских букв и цифр (1–64 символа).
- `GEMINI_MODEL` — по умолчанию `gemini-2.5-flash-lite`.

## Подключение
1. Создай бота через `@BotFather`.
2. В BotFather включи Business / Secretary Mode для бота (команда `/setbusinessmode`, если доступна в текущем меню BotFather).
3. Разверни проект на Render через Blueprint из `render.yaml`.
4. Добавь секреты в Environment на Render и запусти деплой.
5. В Telegram открой настройки Telegram Business → Chatbots → выбери `coychu ai`.
6. Выдай разрешение на ответы (`can_reply`) и выбери, каким личным чатам бот может отвечать.
7. Сохрани подключение и проверь его тестовым сообщением.

Названия пунктов меню могут отличаться в зависимости от версии Telegram.

## Важные ограничения
- Telegram Business требует подходящей подписки/доступности функции у аккаунта. Подключать бота нужно в настройках самого бизнес-аккаунта.
- Бот отвечает только в личных чатах, которые выбраны при подключении и для которых Telegram выдал право `can_reply`.
- `can_reply` ограничено правилами Telegram, в том числе окнами активности переписки.
- История диалога хранится в памяти процесса и очищается при перезапуске/сне Render.
- Бесплатные квоты Gemini могут ограничиваться и изменяться.
- Render Free Web Service может засыпать после периода без трафика; круглосуточная мгновенная работа не гарантируется.

## Локальный запуск
```bash
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN="..."
export GEMINI_API_KEY="..."
export WEBHOOK_SECRET="случайная-строка"
python app.py
```
Локальному запуску нужен публичный HTTPS URL для Telegram webhook. Не помещай реальные ключи в Git.
