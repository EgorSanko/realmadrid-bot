"""«Время уточняется»: источник отдаёт kickoff-заглушку (00:00 UTC), а рядом — признак, что час/день не назначен.
Флаги time_tbd / date_tbd идут из календаря во все ответы API, где есть время матча; бот о таком матче молчит."""
import copy

import pytest
from fastapi.testclient import TestClient

from app import reminders, store
from app.model import ts
from app.predictions.snapshot_provider import SnapshotProvider
from app.sources import espn, fotmob, sofascore

from .conftest import load

COPA = 1000025098   # Кубок Испании, Real Ávila — Real Madrid: день известен, час — нет


def _copa_raw() -> dict:
    return {"id": COPA, "tournament": {"leagueId": 138, "name": "Copa del Rey", "stage": "16th Finals"},
            "home": {"id": 189689, "name": "Real Ávila"}, "away": {"id": 8633, "name": "Real Madrid"},
            "status": {"utcTime": "2026-12-16T00:00:00.000Z", "matchDateTbd": False, "matchTimeTbd": True,
                       "started": False, "cancelled": False, "finished": False}}


def _team_with_copa() -> dict:
    raw = copy.deepcopy(load("fotmob_team_8633.json"))
    raw["fixtures"]["allFixtures"]["fixtures"].append(_copa_raw())
    return raw


def test_fotmob_fixture_flags():
    fx = fotmob.normalize_fixtures(_team_with_copa())
    copa = next(f for f in fx if f["id"] == COPA)
    assert copa["kickoff"] == "2026-12-16T00:00:00Z" and copa["time_tbd"] is True and copa["date_tbd"] is False
    assert all(isinstance(f["time_tbd"], bool) and isinstance(f["date_tbd"], bool) for f in fx)
    # сыгранные — всегда «назначено»; тур Ла Лиги без утверждённого дня — date_tbd
    assert not any(f["time_tbd"] or f["date_tbd"] for f in fx if f["status"]["finished"])
    assert next(f for f in fx if f["id"] == 5868139)["date_tbd"] is True
    assert next(f for f in fx if f["id"] == 5868098)["date_tbd"] is False      # ближайший — день утверждён
    # начавшийся матч с забытым флагом источника — уже не «уточняется»
    # флага нет, но час — заглушка 00:00 UTC в испанском/еврокубковом турнире (так FotMob отдаёт этот матч)
    bare = _copa_raw()
    del bare["status"]["matchTimeTbd"], bare["status"]["matchDateTbd"]
    assert fotmob._fixture(bare)["time_tbd"] is True
    tour = {**bare, "tournament": {"leagueId": 489, "name": "Club Friendlies"}}
    assert fotmob._fixture(tour)["time_tbd"] is False      # товарищеский в США может начаться в 00:00 UTC
    live = _copa_raw()
    live["status"].update(started=True, liveTime={"short": "12'"})
    assert fotmob._fixture(live)["time_tbd"] is False


def test_fallback_calendars_have_flags():
    sched = {s: [load(f"espn_sched_{s}_past.json"), load(f"espn_sched_{s}_next.json")]
             for s in ("esp.1", "uefa.champions", "esp.copa_del_rey", "esp.super_cup")}
    ef = espn.normalize_fixtures(sched)
    assert all(f["date_tbd"] is False and isinstance(f["time_tbd"], bool) for f in ef)
    assert not any(f["time_tbd"] for f in ef if f["status"]["finished"])
    assert next(f for f in ef if f["ids"]["espn"] == "401915414")["time_tbd"] is False
    assert any(f["time_tbd"] for f in ef)                  # дальние туры Ла Лиги: timeValid=false
    # ESPN пишет «TBD» в статусе матча без назначенного часа
    ev = copy.deepcopy(load("espn_sched_esp.super_cup_next.json"))
    comp = ev["events"][0]["competitions"][0]
    comp["timeValid"] = True
    comp["status"]["type"]["detail"] = "TBD"
    assert espn.normalize_fixtures({"esp.super_cup": [ev]})[0]["time_tbd"] is True
    evs = load("sofa_team_last.json")["events"] + load("sofa_team_next.json")["events"]
    assert all(f["time_tbd"] is False and f["date_tbd"] is False for f in sofascore.normalize_fixtures(evs, {}))


@pytest.fixture()
def client(tmp_db):
    conn = store.connect()
    raw = _team_with_copa()
    store.put(conn, "fixtures", "fotmob", fotmob.normalize_fixtures(raw))
    store.put(conn, "tables", "fotmob", fotmob.normalize_tables(raw))
    store.put(conn, "team", "fotmob", fotmob.normalize_team(raw))
    store.put(conn, "match:6106274", "fotmob", fotmob.normalize_match(load("fotmob_match_6106274.json")))
    from app.main import app
    yield TestClient(app), conn
    conn.close()


def test_api_fixtures_home_and_match_carry_flags(client, monkeypatch):
    c, conn = client
    rows = {f["id"]: f for f in c.get("/api/fixtures").json()["matches"]}
    assert rows[COPA]["time_tbd"] is True and rows[COPA]["date_tbd"] is False
    assert rows[6106274]["time_tbd"] is False

    # матч без снимка (pending) — флаги из строки календаря
    p = c.get(f"/api/match/{COPA}").json()
    assert p["pending"] is True and p["time_tbd"] is True and p["date_tbd"] is False
    # снимок матча флагов не знает — берём из календаря по id
    snap = {**store.get(conn, "match:6106274")["data"], "id": COPA, "kickoff": "2026-12-16T00:00:00Z",
            "status": {"state": "scheduled", "live": False, "finished": False, "minute": None, "added": None,
                       "label": None}}
    store.put(conn, f"match:{COPA}", "fotmob", snap)
    m = c.get(f"/api/match/{COPA}").json()
    assert "pending" not in m and m["time_tbd"] is True and m["date_tbd"] is False
    done = c.get("/api/match/6106274").json()
    assert done["time_tbd"] is False and done["date_tbd"] is False
    # матч начался (снимок свежее календаря) — «уточняется» больше не пишем
    snap["status"] = {**snap["status"], "state": "live", "live": True, "minute": 5}
    store.put(conn, f"match:{COPA}", "fotmob", snap)
    assert c.get(f"/api/match/{COPA}").json()["time_tbd"] is False

    # главная: «следующий матч» — кубковый с заглушкой времени
    store.put(conn, f"match:{COPA}", "fotmob", {**snap, "status": {**snap["status"], "state": "scheduled",
                                                                 "live": False, "minute": None}})
    monkeypatch.setattr("app.main._clock", lambda: ts("2026-12-15T12:00:00Z"))
    fx = [f for f in store.get(conn, "fixtures")["data"] if f["id"] == COPA or f["status"]["finished"]]
    store.put(conn, "fixtures", "fotmob", fx)
    h = c.get("/api/home").json()
    assert h["next"]["id"] == COPA and h["next"]["time_tbd"] is True and h["next"]["date_tbd"] is False
    assert h["last"]["time_tbd"] is False


def test_api_old_fixtures_snapshot_without_flags(client):
    """Снимок календаря, собранный до появления флагов: поля есть и равны False, ничего не падает."""
    c, conn = client
    old = [{k: v for k, v in f.items() if k not in ("time_tbd", "date_tbd")}
           for f in store.get(conn, "fixtures")["data"]]
    store.put(conn, "fixtures", "fotmob", old)
    p = c.get(f"/api/match/{COPA}").json()
    assert p["time_tbd"] is False and p["date_tbd"] is False
    assert c.get("/api/home").status_code == 200


def test_reminder_skips_match_without_time():
    """Заглушка 00:00 UTC — это 03:00 МСК: без проверки бот написал бы «через 10 минут» в 02:50 ночи."""
    fx = fotmob.normalize_fixtures(_team_with_copa())
    copa = next(f for f in fx if f["id"] == COPA)
    k = ts(copa["kickoff"])
    assert reminders.due([copa], k - 600) is None
    assert reminders.due([{**copa, "time_tbd": False, "date_tbd": True}], k - 600) is None
    named = {**copa, "time_tbd": False}
    assert reminders.due([named], k - 600) is named        # час назначили — напоминаем как обычно


def test_predictions_match_has_flags(tmp_db):
    conn = store.connect()
    raw = _team_with_copa()
    store.put(conn, "fixtures", "fotmob", fotmob.normalize_fixtures(raw))
    store.put(conn, "team", "fotmob", fotmob.normalize_team(raw))
    try:
        p = SnapshotProvider(clock=lambda: ts("2026-12-15T12:00:00Z"))
        m = p.get_match(str(COPA))
        assert m["kickoff_utc"] == "2026-12-16T00:00:00Z" and m["time_tbd"] is True and m["date_tbd"] is False
        assert p.get_match("5868098")["time_tbd"] is False
    finally:
        conn.close()
