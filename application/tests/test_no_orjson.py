"""
WaterBot must run without orjson.

orjson 3.13.0, the newest release, has four known security problems with no fix yet
(PYSEC-2026-4403 to 4406: memory overflows and a key mix-up). Nothing in WaterBot
needs it: it is only pulled in by LangChain's helper libraries, and langsmith falls
back to Python's standard json module without it. So the Dockerfile and CI uninstall
it, and requirements_full.txt no longer lists it.

This test starts the app in a separate Python process where orjson cannot be
imported, so if anyone adds code or a library that needs orjson, it fails here
instead of on the live site.
"""
import os
import subprocess
import sys

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Runs in the child process. Same safety settings as conftest.py: no real .env,
# no database, fake API key.
CHILD = r"""
import sys
sys.modules["orjson"] = None  # any "import orjson" now raises ImportError

import dotenv
dotenv.load_dotenv = lambda *args, **kwargs: False

import main  # the whole app, with every library it loads
import langchain_openai, langchain_community.document_loaders, langchain_text_splitters

# LangSmith tracing (if a teammate ever switches it on) must work without orjson.
from langsmith._internal import _orjson
from langsmith.run_trees import RunTree
assert _orjson.dumps({"question": "x" * 5000, "nested": [1, [2, [3]]]})
RunTree(name="check", run_type="chain", inputs={"question": "how much water"})

print("OK")
"""


def test_app_runs_without_orjson():
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "DB_HOST")}
    env["OPENAI_API_KEY"] = "test-key-not-real"
    result = subprocess.run(
        [sys.executable, "-c", CHILD],
        cwd=APP_DIR, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0 and result.stdout.strip().endswith("OK"), result.stderr[-2000:]
