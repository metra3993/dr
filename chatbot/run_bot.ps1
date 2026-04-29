# Запуск Telegram-бота (PowerShell). Запускайте из папки dr или из chatbot.
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Qwetest = Split-Path -Parent $ScriptDir | Join-Path -ChildPath "qwetest"
$env:PYTHONPATH = $Qwetest
$env:DJANGO_SETTINGS_MODULE = "freshmarket.settings"
python $ScriptDir\bot.py
