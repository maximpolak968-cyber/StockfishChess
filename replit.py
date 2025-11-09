# replit.py
# Этот файл будет запускаться Replit по кнопке "Run"

# 1. Убедимся, что Replit видит нашу папку 'app'
import sys
import os
sys.path.append(os.path.abspath('app'))

# 2. Импортируем нашу функцию 'run' из app/main.py
from app import main

# 3. Запускаем приложение
if __name__ == "__main__":
    main.run()