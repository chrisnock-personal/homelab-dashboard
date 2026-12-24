"""Guard for #201: during tests, the app keeps its data files in a temporary folder, never in the app folder."""
from pathlib import Path

import app as app_module


def test_data_folder_is_not_the_app_folder():
    assert app_module.DATA_DIR != app_module.BASE_DIR, "tests must set HOMELAB_DATA_DIR before the app is imported"


def test_default_data_files_are_not_in_the_app_folder():
    defaults = app_module.create_app.__kwdefaults__
    in_app_folder = sorted(name for name, value in defaults.items()
                           if isinstance(value, Path) and value.parent == app_module.BASE_DIR)
    assert in_app_folder == [], f"these defaults point into the app folder: {in_app_folder}"
