"""Test environment: the bot may run with UI_PREVIEW_MODE=1 locally, but automated tests must exercise real backends."""
import atexit
import os
import shutil
import tempfile
import pytest_asyncio

os.environ["UI_PREVIEW_MODE"] = "0"
os.environ["GROQ_API_KEY"] = ""  # Never upload test media using deployment credentials.
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
_TEST_TEMP_DIR = tempfile.mkdtemp(prefix="chanteh_pytest_")
os.environ["TEMP_DIR"] = _TEST_TEMP_DIR
os.environ["DB_PATH"] = os.path.join(_TEST_TEMP_DIR, "test-default.db")
atexit.register(shutil.rmtree, _TEST_TEMP_DIR, ignore_errors=True)


@pytest_asyncio.fixture(autouse=True)
async def isolated_runtime_resources():
    """Tests use fresh rate limits/event-loop resources and always close pooled HTTP sessions."""
    from utils import queue_manager
    from utils.http import close_http_pools
    queue_manager._manager = None
    yield
    manager = queue_manager._manager
    if manager is not None and manager._notice_task is not None:
        await manager._notice_task
    queue_manager._manager = None
    await close_http_pools()
