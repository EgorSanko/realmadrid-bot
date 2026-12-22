import json
import os

import pytest

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def load(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return json.load(f)


def sofa_bundle() -> dict:
    return {"event": load("sofa_event.json"), "incidents": load("sofa_incidents.json"),
            "lineups": load("sofa_lineups.json"), "statistics": load("sofa_statistics.json"),
            "shotmap": load("sofa_shotmap.json"), "graph": load("sofa_graph.json"), "best": load("sofa_best.json")}


def ls_bundle() -> dict:
    return {k: load(f"livescore_{k}_1882774.json") for k in ("scoreboard", "incidents", "lineups", "statistics")}


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "rm.sqlite3"))
    monkeypatch.setattr(config, "DISABLED_FILE", str(tmp_path / "disabled_sources"))
    monkeypatch.setattr(config, "HEARTBEAT_FILE", str(tmp_path / "hb"))
    monkeypatch.delenv("DISABLED_SOURCES", raising=False)
    return tmp_path


@pytest.fixture(autouse=True)
def _no_addon_network(monkeypatch):
    """Добавки к матчу (погода, BSD) в тестах в сеть не ходят: нужен ответ — тест подменяет его сам."""
    from app.sources import weather
    from app.sources.base import SourceError

    async def offline(self, url, params):
        raise SourceError("в тестах сети нет")

    monkeypatch.setattr(weather.OpenMeteo, "_fetch", offline, raising=False)
    monkeypatch.delenv("BSD_API_KEY", raising=False)


@pytest.fixture(autouse=True, scope="session")
def _one_ssl_context():
    """Сборщик создаёт с десяток httpx-клиентов, и каждый заново читает сертификаты (~0,5 с). В тестах — один раз."""
    import httpx._transports.default as transport

    ready = transport.create_ssl_context()
    original, transport.create_ssl_context = transport.create_ssl_context, lambda *a, **k: ready
    yield
    transport.create_ssl_context = original
