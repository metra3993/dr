# Хостинг сайта и Telegram-бота

Сайт и бот — **два отдельных процесса**. Их можно держать на **одной VPS** (удобнее всего) или на двух сервисах в облаке.

## Вариант 1: одна VPS (Linux) + systemd

Подойдёт любой недорогой VPS (Timeweb, Selectel, DigitalOcean, Hetzner и т.д.) с Ubuntu 22.04+.

### 1. На сервере

- Установите Python 3.11+, `nginx`, при необходимости PostgreSQL.
- Скопируйте проект (git clone или rsync) в каталог, например `/var/www/cafeteria/`.
- Создайте venv, установите зависимости:
  ```bash
  cd /var/www/cafeteria/qwetest && python3 -m venv venv && source venv/bin/activate
  pip install -r requirements.txt gunicorn
  pip install -r ../chatbot/requirements.txt
  ```
- Настройте `.env` или переменные окружения: `SECRET_KEY`, `DEBUG=False`, `ALLOWED_HOSTS`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, для PostgreSQL — `DATABASE_URL` или настройки в `settings.py`.
- В продакшене лучше **PostgreSQL**, не SQLite.

### 2. Сайт — Gunicorn + Nginx

Пример unit-файла: `cafeteria-gunicorn.service.example`.  
Nginx проксирует на `127.0.0.1:8000` (или сокет gunicorn).

### 3. Бот — отдельный systemd-сервис

Пример: `cafeteria-bot.service.example`.  
Рабочая директория и `PYTHONPATH` должны указывать на `qwetest`, в `Environment` — токен и `DJANGO_SETTINGS_MODULE`.

Включение автозапуска:

```bash
sudo cp cafeteria-gunicorn.service.example /etc/systemd/system/cafeteria-gunicorn.service
sudo cp cafeteria-bot.service.example /etc/systemd/system/cafeteria-bot.service
# отредактируйте пути и пользователя в файлах
sudo systemctl daemon-reload
sudo systemctl enable --now cafeteria-gunicorn cafeteria-bot
sudo systemctl status cafeteria-bot
```

## Вариант 2: PaaS без своего сервера

| Сервис | Сайт | Бот |
|--------|------|-----|
| **Railway / Render** | Web Service из репозитория (Gunicorn) | Второй процесс **Worker** с командой `python chatbot/bot.py` |
| **Fly.io** | Два `process` в `fly.toml`: `web` и `bot` | |
| **PythonAnywhere** | хостинг Django по инструкции сайта | бот там же сложнее (нет долгих процессов на бесплатном тарифе) — проще VPS |

На Render/Railway в настройках укажите переменные окружения (тот же `TELEGRAM_BOT_TOKEN`, что у бота).

## Важно для бота

- Токен и доступ к **той же БД**, что и у сайта (или к одному PostgreSQL).
- Уведомления о статусе заказа с сайта используют `TELEGRAM_BOT_TOKEN` в окружении **процесса Django** — задайте его и на веб-сервисе.

## HTTPS и домен

Купите домен, в DNS укажите A-запись на IP VPS.  
**Let's Encrypt** (`certbot`) выдаст бесплатный сертификат для Nginx.

## Без «вечного» компьютера

Пока сайт и бот крутятся только на вашем ПК, они работают только когда ПК включён и процессы запущены. Для «всегда работали» нужен **удалённый сервер** или **облачный worker**, как выше.
