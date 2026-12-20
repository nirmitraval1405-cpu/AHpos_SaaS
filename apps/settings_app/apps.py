from django.apps import AppConfig


class SettingsAppConfig(AppConfig):
    name = "apps.settings_app"
    verbose_name = "Settings"

    def ready(self):
        from . import signals  # noqa: F401
