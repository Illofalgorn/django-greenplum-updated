import os
import django
from django.core.management import call_command

# 1. Настройка окружения (если скрипт запускается вне Django-контекста)
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'example_project.settings')
django.setup()

# 2. Выполнение миграции
def run_migrations():
    print("Запуск миграций...")
    # Можно передать конкретное приложение или параметры (например, fake=True)
    call_command('migrate', interactive=False)
    print("Миграции успешно выполнены.")

if __name__ == "__main__":
    run_migrations()
    pass