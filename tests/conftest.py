"""Test environment: the bot may run with UI_PREVIEW_MODE=1 locally, but automated tests must exercise real backends."""
import atexit
import os
import shutil
import tempfile

os.environ["UI_PREVIEW_MODE"] = "0"
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
_TEST_TEMP_DIR = tempfile.mkdtemp(prefix="chanteh_pytest_")
os.environ["TEMP_DIR"] = _TEST_TEMP_DIR
atexit.register(shutil.rmtree, _TEST_TEMP_DIR, ignore_errors=True)
