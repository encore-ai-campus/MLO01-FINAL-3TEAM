"""Only the four anonymous login files use content-addressed CDN paths."""
from django.conf import settings
from django.contrib.staticfiles.storage import ManifestStaticFilesStorage, StaticFilesStorage

LOGIN_FILES = frozenset({
    "accounts/login.css", "accounts/login.js", "shared/legacy.js", "shared/vip-logo.webp",
})


class LoginStorage(ManifestStaticFilesStorage):
    def post_process(self, paths, **kwargs):
        selected = {key: paths[key] for key in LOGIN_FILES if key in paths}
        yield from super().post_process(selected, **kwargs)

    def url(self, name, **kwargs):
        if name in LOGIN_FILES and settings.VIP_HASHED_LOGIN_ASSETS:
            return super().url(name, **kwargs)
        return StaticFilesStorage.url(self, name)
