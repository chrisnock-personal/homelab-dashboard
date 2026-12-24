"""Guard for #201: the default data-file paths of create_app() must not point into the app folder during tests."""
from pathlib import Path

import app as app_module


def test_default_data_files_are_not_in_the_app_folder():
    defaults = app_module.create_app.__kwdefaults__
    in_app_folder = sorted(name for name, value in defaults.items()
                           if isinstance(value, Path) and value.parent == app_module.BASE_DIR)
    assert in_app_folder == [], f"these defaults point into the app folder: {in_app_folder}"
