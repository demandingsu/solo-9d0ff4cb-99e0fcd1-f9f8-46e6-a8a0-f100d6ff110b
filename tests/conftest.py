"""pytest 夹具：每个测试用独立临时数据目录 + TestClient。"""
import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="guji-test-")
    monkeypatch.setenv("DATA_DIR", tmp)
    monkeypatch.setenv("DB_PATH", os.path.join(tmp, "citations.db"))

    # 延迟导入，确保模块级常量读到被 monkeypatch 后的环境变量
    import importlib

    import app.main as main
    importlib.reload(main)

    with TestClient(main.app) as c:
        c.app_module = main  # type: ignore[attr-defined]
        yield c
