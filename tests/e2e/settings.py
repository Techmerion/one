"""Settings for the live end-to-end run (tests/e2e): the app's own settings unchanged, except that the run's files,
mail and collected static files live in the run's own directory (.runtime/e2e/<run>), never in the shared
checkout's."""

import os
from pathlib import Path
from config.settings import *  # noqa: F401,F403
from config.settings import STORAGES

_RUN = Path(os.environ["TECHMERION_E2E_DIR"])
STORAGES = {
    **STORAGES,
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
        "OPTIONS": {"location": str(_RUN / "ciphertext")},
    },
}
EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
EMAIL_FILE_PATH = _RUN / "mail"
STATIC_ROOT = _RUN / "static"
