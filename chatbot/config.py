"""Загрузка настроек из .env"""
import os
from pathlib import Path

from dotenv import load_dotenv

# .env в папке chatbot
_env = Path(__file__).resolve().parent / ".env"
load_dotenv(_env)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
if not TELEGRAM_BOT_TOKEN:
    raise ValueError("Задайте TELEGRAM_BOT_TOKEN в .env (скопируйте из .env.example)")
