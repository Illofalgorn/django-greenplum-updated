class TestAppRouter:
    """
    Направляет все модели приложения testapp в Greenplum (gp),
    а всё остальное — в стандартную базу default.
    """
    def db_for_read(self, model, **hints):
        if model._meta.app_label == 'testapp':
            return 'gp'
        return 'default'

    def db_for_write(self, model, **hints):
        if model._meta.app_label == 'testapp':
            return 'gp'
        return 'default'

    def allow_relation(self, obj1, obj2, **hints):
        # Разрешаем связи только внутри одной базы
        if obj1._meta.app_label == 'testapp' or obj2._meta.app_label == 'testapp':
            return obj1._meta.app_label == obj2._meta.app_label
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        if app_label == 'testapp':
            return db == 'gp'
        return db == 'default'