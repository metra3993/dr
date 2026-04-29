# Render: запуск Telegram-бота 24/7

1. Запушьте проект в GitHub.
2. В Render: New -> Blueprint -> выберите репозиторий.
3. Render прочитает `render.yaml` и создаст worker `cafeteria-bot`.
4. В Env Vars задайте `TELEGRAM_BOT_TOKEN` (обязательно).
5. Нажмите Deploy.

## Логи
В Render откройте сервис -> Logs.
Нормальный старт: `Бот запущен.` без `TimedOut`.
