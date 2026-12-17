import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# Select test storage before any test can import the module-level database engine.
tmp = tempfile.TemporaryDirectory()
os.environ["WRITER_DATA"] = tmp.name


@pytest.fixture
def api():
    from app.main import app

    with TestClient(app, base_url="http://testserver/api/v1/") as c:
        yield c


@pytest.fixture
def scratch_dir():
    with tempfile.TemporaryDirectory() as path:
        yield Path(path)
