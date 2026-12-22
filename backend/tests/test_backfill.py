"""Сборщик заранее собирает снимки всех матчей сезона (сыгранных и предстоящих) — открываются мгновенно."""
import asyncio

import pytest

from app import collector as collector_mod
from app import config, store
from app.collector import Collector
from app.sources import fotmob

from .conftest import load


@pytest.fixture()
def c(tmp_db):
    conn = store.connect()
    fx = fotmob.normalize_fixtures(load("fotmob_team_8633.json"))
    store.put(conn, "fixtures", "fotmob", fx)
    col = Collector(conn)
    fetched = []

    async def fake_refresh(fid, live=False):
        fetched.append(fid)
        store.put(conn, f"match:{fid}", "fotmob", {"id": int(fid)})
        return {"source": "fotmob"}

    col.refresh_match = fake_refresh
    yield col, conn, fx, fetched
    asyncio.run(col.close())
    conn.close()


def test_backfill_ids_three_upcoming_then_finished_then_rest(c):
    """Все предстоящие, а не только 3: кубковый матч из жеребьёвки не должен открываться пустым."""
    col, _, fx, _ = c
    done = [str(f["id"]) for f in fx if f["status"]["finished"]][::-1]
    upcoming = [str(f["id"]) for f in fx if not f["status"]["finished"]
                and f["status"]["state"] not in ("cancelled", "postponed")]
    assert len(upcoming) > 3
    assert col.backfill_ids(0) == upcoming[:3] + done + upcoming[3:]


def test_demand_fetches_missing_match_and_skips_known(c):
    col, conn, _, fetched = c
    store.put(conn, "match:111", "fotmob", {"id": 111})
    store.ask(conn, "111")
    store.ask(conn, "5868098")
    assert sorted(asyncio.run(col.tick_demand(1000.0))) == ["111", "5868098"]
    assert fetched == ["5868098"]                       # снимок уже есть — источник не трогаем
    assert asyncio.run(col.tick_demand(1001.0)) == []   # очередь пуста


def test_demand_failed_is_not_retried_every_poll(c):
    """Источники лежат, клиент переспрашивает раз в секунду — не чаще одного похода в DEMAND_RETRY секунд."""
    col, conn, _, _ = c
    calls = []

    async def failing(fid, live=False):
        calls.append(fid)
        return None

    col.refresh_match = failing
    for i in range(5):
        store.ask(conn, "5868098")
        asyncio.run(col.tick_demand(1000.0 + i))
    assert calls == ["5868098"]
    store.ask(conn, "5868098")
    asyncio.run(col.tick_demand(1000.0 + collector_mod.DEMAND_RETRY + 1))
    assert calls == ["5868098", "5868098"]


def test_demand_loop_does_not_wait_for_the_tick(c, monkeypatch):
    """Заявка обслуживается своей задачей: долгий шаг такта (здесь — «вечная» команда) её не держит."""
    col, conn, _, fetched = c
    monkeypatch.setattr(collector_mod, "DEMAND_POLL", 0.01)

    async def scenario():
        stop = asyncio.Event()

        async def slow_team():
            await asyncio.sleep(30)

        col.refresh_team = slow_team
        task = asyncio.create_task(col.run(stop))
        await asyncio.sleep(0.05)                       # такт уже висит в refresh_team
        store.ask(conn, "5868098")
        for _ in range(100):
            if fetched:
                break
            await asyncio.sleep(0.01)
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert fetched == ["5868098"]


def test_backfill_one_per_tick_and_stops_when_done(c, monkeypatch):
    col, conn, _, fetched = c
    monkeypatch.setattr(collector_mod, "BACKFILL_EVERY", 0.0)
    total = len(col.backfill_ids(0))
    for i in range(total + 3):
        asyncio.run(col.tick_backfill(1000.0 + i))
    assert len(fetched) == total            # каждый — ровно один раз
    assert len(set(fetched)) == total
    assert col.backfill_ids(0) == []        # всё собрано
    assert asyncio.run(col.tick_backfill(10_000.0)) is None


def test_live_does_not_wait_for_idle_due(c):
    """Окно открылось, а матч недавно обновлён в idle-режиме (срок через 30 мин) — лайв сразу."""
    col = c[0] if isinstance(c, tuple) else c
    col.match_due["5868098"] = 1000.0 + config.IDLE_MATCH_INTERVAL
    assert col.live_due("5868098", 1000.0)
    col.match_due["5868098"] = 1000.0 + config.LIVE_INTERVAL      # обычный лайв-срок — ждём его
    assert not col.live_due("5868098", 1000.0)
    assert col.live_due("5868098", 1000.0 + config.LIVE_INTERVAL)
    assert col.live_due("777", 1000.0)                            # ещё не обновляли


def test_demand_loop_serves_player_and_article_requests(c, monkeypatch):
    """Заявки на игрока и текст новости — в той же задаче: такт (здесь висит на команде) их не держит."""
    col, conn, _, _ = c
    monkeypatch.setattr(collector_mod, "DEMAND_POLL", 0.01)
    seen = {"players": 0, "articles": 0}

    async def players(now, squad=True, per_tick=2):
        assert squad is False                      # плановое обновление состава — только в такте
        seen["players"] += 1
        return []

    async def articles(now, per_tick=2):
        seen["articles"] += 1
        return []

    async def scenario():
        stop = asyncio.Event()

        async def slow_team():
            await asyncio.sleep(30)

        col.refresh_team = slow_team
        col.tick_players = players
        col.tick_articles = articles
        task = asyncio.create_task(col.run(stop))
        await asyncio.sleep(0.2)
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert seen["players"] >= 2 and seen["articles"] >= 2


def test_demand_taken_by_another_task_is_not_fetched_twice(c):
    """Такт и задача заявок смотрят одну очередь: снятая заявка второй раз не обслуживается."""
    _, conn, _, _ = c
    store.ask_player(conn, "325916")
    assert store.drop_player_demand(conn, "325916") is True
    assert store.drop_player_demand(conn, "325916") is False
    store.ask_article(conn, "abc")
    assert store.drop_article_demand(conn, "abc") is True
    assert store.drop_article_demand(conn, "abc") is False


def test_window_reads_only_snapshots_near_now(c, monkeypatch):
    """window() зовут каждую секунду: снимки матчей далеко от «сейчас» не читаем и не разбираем."""
    col, _, fx, _ = c
    f = next(f for f in fx if not f["status"]["finished"] and f["status"]["state"] == "scheduled")
    read, get = [], store.get
    monkeypatch.setattr(store, "get", lambda conn, key: read.append(key) or get(conn, key))
    assert col.window(collector_mod.ts(f["kickoff"])) == [str(f["id"])]
    assert [k for k in read if k.startswith("match:")] == [f"match:{f['id']}"]
