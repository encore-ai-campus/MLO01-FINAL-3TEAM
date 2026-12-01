class OperatorDatabaseRouter:
    app_label = "platform_operators"
    alias = "operators"

    def db_for_read(self, model, **hints):
        if model._meta.app_label == self.app_label:
            return self.alias

    db_for_write = db_for_read

    def allow_migrate(self, db, app_label, **hints):
        if app_label == self.app_label or db == self.alias:
            return app_label == self.app_label and db == self.alias
