import os
import django
from django.core.management import call_command
from django.db import connections

# 1. Настройка окружения (если скрипт запускается вне Django-контекста)
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'example_project.settings')
django.setup()


# 2. Выполнение миграции (default и gp)
def run_migrations():
    print("Запуск миграций (default)...")
    call_command('migrate', interactive=False)
    print("Запуск миграций (gp)...")
    call_command('migrate', database='gp', interactive=False)
    print("Миграции успешно выполнены.")


if __name__ == "__main__":
    run_migrations()
    with connections['gp'].cursor() as cursor:
        print("django_table_names(True):", connections['gp'].introspection.django_table_names(True))
        print(
            "get_table_description('testapp_events'):",
            connections['gp'].introspection.get_table_description(cursor, 'testapp_events'),
        )
        for tbl in ('testapp_events', 'testapp_orders', 'testapp_sales'):
            print(
                f"get_partition_info({tbl!r}):",
                connections['gp'].introspection.get_partition_info(cursor, tbl),
            )