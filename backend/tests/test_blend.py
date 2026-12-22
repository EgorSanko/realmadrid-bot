"""«Солянка»: ESPN — основа, остальное блоками из других источников; карточки игроков — из наших матчей."""
import asyncio
import copy
import json
import time

import pytest

from app import blend, config, own_stats, store
from app.collector import Collector
from app.sources import bsd, espn, fotmob, weather
from app.sources.base import SourceError

from .conftest import load
from .test_failover import _fake_collector


def run(coro):
    return asyncio.run(coro)


def _fm():
    return fotmob.normalize_match(load("fotmob_match_6106274.json"))


def _es():
    return espn.normalize_match(load("espn_summary_401915414.json"), {})


# ---------- ESPN ----------

def test_espn_positions_match_fotmob_pitch():
    st = [{"formationPlace": str(n), "starter": True} for n in range(1, 12)]
    p = espn.positions("4-2-3-1", st)
    assert p[1] == (0.5, 0.1) and p[9][0] == 0.5
    assert p[2][0] < p[5][0] < p[6][0] < p[3][0]        # правый защитник … левый
    assert p[7][0] < p[10][0] < p[11][0] and p[8][1] == p[4][1]


def test_espn_positions_unknown_scheme_by_role():
    ab = ["G", "RB", "LB", "CM-R", "CD-R", "CD-L", "CM", "CM-L", "F", "AM-R", "AM-L"]
    st = [{"formationPlace": str(i + 1), "position": {"abbreviation": a}} for i, a in enumerate(ab)]
    p = espn.positions("4-3-2-1", st)
    assert p[2][0] < p[5][0] < p[6][0] < p[3][0] and p[4][0] < p[7][0] < p[8][0] and p[9] == (0.5, 0.87)
    assert espn.positions(None, st) == {} and espn.positions("4-4-2", st[:10]) == {}


def test_espn_shots_and_stats():
    m = _es()
    st = {x["key"]: x for x in m["stats"]["all"]}
    for side in ("home", "away"):
        assert sum(1 for s in m["shots"] if s["side"] == side) == st["shots_total"][side]
    assert st["passes_accurate"]["home_pct"] > 50 and "shots_inside_box" in st
    assert "lineup_positions" in m["available"] and "shotmap" in m["available"] and "xg" not in m["available"]


def test_espn_commentary_ru_and_original():
    d = espn.normalize_commentary(load("espn_summary_401915414.json"))
    assert len({i["id"] for i in d["items"]}) == len(d["items"])
    goal = next(i for i in d["items"] if i["type"] == "goal")
    assert goal["text_ru"].startswith("Гол! ") and goal["text"].startswith("Goal!") and goal["side"]
    assert espn.normalize_commentary({"commentary": []}) is None
    for en, ru in (("Jude Bellingham (Real Madrid) wins a free kick on the left wing.", "Заработал штрафной: Jude Bellingham"),
                   ("VAR Decision: No Goal Real Betis 1-0 Real Madrid.", "VAR: гол отменён"),
                   ("VAR Decision: Goal Roma 3-2 Real Madrid (Carlos Espí).", "VAR: гол засчитан (Carlos Espí)"),
                   ("VAR Decision: No Penalty Real Madrid.", "VAR: пенальти не будет (Real Madrid)"),
                   ("Something new happened.", None)):
        assert espn._plain_ru(en) == ru


# ---------- смешивание ----------

def test_fill_takes_only_missing_blocks_and_never_score():
    m, o = _es(), _fm()
    score, events = m["home"]["score"], copy.deepcopy(m["events"])
    poss = next(x for x in m["stats"]["all"] if x["key"] == "possession")["home"]
    o["home"]["score"] = 99
    next(x for x in o["stats"]["all"] if x["key"] == "possession")["home"] = 1
    got = blend.fill(m, o, "bsd")
    assert {"ratings", "stats", "shotmap", "momentum", "potm"} <= set(got)
    assert m["home"]["score"] == score and m["events"] == events
    st = {x["key"]: x for x in m["stats"]["all"]}
    assert st["possession"]["home"] == poss and "xg" in st
    assert m["mixed"]["ratings"] == "bsd" and {"ratings", "xg", "shot_xg"} <= set(m["available"])
    assert blend.fill(m, o, "bsd") == []


def test_players_from_squad_are_not_unavailable():
    m, o = _es(), _fm()
    played = m["lineups"]["home"]["starters"][0]
    o["lineups"]["home"]["unavailable"] = [{"id": None, "name": played["name"]}, {"id": 5, "name": "Nobody Known"}]
    m["lineups"]["home"]["unavailable"] = []
    blend.fill(m, o, "bsd")
    assert [u["name"] for u in m["lineups"]["home"]["unavailable"]] == ["Nobody Known"]


def test_coach_photo_from_older_match(own_db):
    ms = own_stats.load_matches(own_db)
    old = ms[0]["lineups"][ms[0]["_us"]]["coach"]
    new = json.loads(json.dumps(ms[0]))
    new["lineups"][new["_us"]]["coach"] = {"id": None, "name": old["name"]}
    team = {"squad": {}, "available": [], "_coaches": [old["name"].split()[-1]]}
    assert own_stats.enrich_team(team, [ms[0], new], {})["coach"]["id"] == old["id"]


def test_ratings_not_given_to_wrong_player():
    pool = [{"id": 1, "name": "Pedro Silva", "number": 7}, {"id": 2, "name": "João Silva", "number": 8}]
    assert blend.find_player(pool, {"id": None, "name": "Bernardo Silva", "number": 20}) is None
    assert blend.find_player(pool, {"id": None, "name": "Joao Silva", "number": None})["id"] == 2
    assert blend.find_player(pool, {"id": None, "name": "Karim Benzema", "number": 7}) is None


# ---------- погода ----------

def test_weather_hour_and_place():
    raw = {"hourly": {"time": ["2026-12-20T19:00", "2026-12-20T20:00"], "temperature_2m": [9.4, 8.6],
                      "relative_humidity_2m": [80, 82], "cloud_cover": [10, 20], "precipitation": [0, 0.1],
                      "weather_code": [0, 61]}}
    w = weather.normalize(raw, "2026-12-20T20:00:00Z")
    assert w["temp"] == 9 and w["key"] == "weather_condition_light_rain" and w["humidity"] == 82
    assert weather.normalize(raw, "2026-12-21T20:00:00Z") is None
    geo = {"results": [{"latitude": 1, "longitude": 2, "country": "Colombia", "population": 9_000_000},
                       {"latitude": 3, "longitude": 4, "country": "Spain", "country_code": "ES", "population": 5}]}
    assert weather.pick_place(geo, "Mexico") is None
    assert weather.pick_place(geo, "Spain") == (3, 4) and weather.pick_place({}, "Spain") is None


# ---------- BSD (по документации) ----------

def _bsd_bundle():
    return {
        "event": {"id": 5, "status": "finished", "home_coach": {"name": "A"}, "away_coach": None, "attendance": 100},
        "stats": {"stats": {"home": {"ball_possession": 54, "total_shots": 13, "xg": {"actual": 1.62, "estimated": False}},
                            "away": {"ball_possession": 46, "total_shots": 9, "xg": {"actual": 0.4}},
                            "first_half": {"home": {"ball_possession": 50}, "away": {"ball_possession": 50}}},
                  "shotmap": [{"player_id": 1, "home": True, "min": 23, "type": "goal", "sit": "assisted", "body": "left-foot",
                               "pos": {"x": 88.2, "y": 44.1}, "xg": 0.34, "xgot": 0.61},
                              {"player_id": 1, "home": True, "min": 121, "type": "goal", "sit": "shootout", "pos": {"x": 89, "y": 50}}],
                  "momentum": [{"m": 1, "v": 200}, {"m": 2, "v": -50}]},
        "player-stats": {"player_stats": [{"player_id": 1, "minutes_played": 90, "rating": 8.44},
                                          {"player_id": 2, "minutes_played": 0, "rating": None}]},
        "lineups": {"lineup_status": "confirmed", "lineups": {
            "home": {"formation": "4-4-2", "players": [{"id": 1, "name": "K. One", "jersey_number": 10}],
                     "substitutes": [{"id": 2, "name": "K. Two", "jersey_number": 11}]},
            "away": {"players": [], "substitutes": []}}},
        "h2h": {"total_matches": 3, "home_wins": 1, "draws": 1, "away_wins": 1,
                "recent_matches": [{"date": "2026-04-04T16:30:00+00:00", "home": "A", "away": "B", "home_score": 1, "away_score": 0}]},
        "referee": {"name": "R", "matches": 10, "avg_yellow_per_match": 4.456},
    }


def test_bsd_normalize_documented_shape():
    m = bsd.normalize_match(_bsd_bundle(), {"numbers": {"home": {"10": 777}}})
    assert m["potm"]["id"] == 777 and m["potm"]["rating"] == 8.4
    assert len(m["shots"]) == 1 and m["shots"][0]["xg"] == 0.34 and m["shots"][0]["x"] == 88.2
    assert m["momentum"] == [{"minute": 1, "value": 100}, {"minute": 2, "value": -25}]
    assert {x["key"] for x in m["stats"]["all"]} == {"possession", "shots_total", "xg"}
    assert m["h2h"]["matches"][0]["score"] == "1 - 0" and m["referee_info"]["yellow"]["per_match"] == 4.46


def test_bsd_empty_and_predicted_give_nothing():
    m = bsd.normalize_match({"lineups": {"lineup_status": "predicted", "lineups": {"home": {}, "away": {}}}})
    assert m["available"] == [] and m["lineups"] is None


def test_bsd_predicted_lineup_with_positions():
    t = {"formation": "4-4-2", "players": [{"id": i, "name": f"P {i}", "jersey_number": i} for i in range(1, 12)]}
    m = bsd.normalize_match({"lineups": {"lineup_status": "predicted", "lineups": {"home": t, "away": t}}})
    st = m["lineups"]["home"]["starters"]
    assert m["lineups"]["confirmed"] is False and (st[0]["x"], st[0]["y"]) == (0.5, 0.1) and st[1]["x"] < st[4]["x"]


def test_bsd_real_quirks():
    side = {"expected_goals": 1.43, "xg": {"actual": 1.88}, "crosses": {"value": 5, "total": 22, "pct": 23}}
    st = {x["key"]: x for x in bsd._stats({"stats": {"home": side, "away": side}})["all"]}
    assert st["xg"]["home"] == 1.43 and (st["crosses_accurate"]["home"], st["crosses_accurate"]["home_pct"]) == (5, 23)
    ev = {"results": [{"id": 9, "home_team_id": 1, "home_team": "Real Racing Club", "away_team_id": 57,
                       "away_team": "Real Madrid", "event_date": "2026-09-01T19:00:00+00:00"}]}
    assert bsd.find_event(ev, 57, "Racing Santander", "Real Madrid", False, "2026-09-01T19:00:00Z")["id"] == 9
    assert bsd.find_event(ev, 57, "Racing Santander", "Real Madrid", False, "2026-09-02T19:00:00Z") is None
    assert bsd._return("2027-02-10") == "Early February 2027" and bsd._return(None) is None
    assert blend._same_referee("Alejandro José Hernández Hernández", "Alejandro Hernandez")
    assert not blend._same_referee("Javier Alberola Rojas", "Jesús Gil Manzano")


def test_bsd_shots_flipped_when_counted_from_goal():
    st = {"shotmap": [{"home": True, "min": 5, "type": "miss", "pos": {"x": 10, "y": 40}}]}
    assert bsd.normalize_match({"stats": st})["shots"][0]["x"] == 90


def test_bsd_team_and_event_lookup():
    raw = {"results": [{"id": 1, "name": "Real Madrid", "gender": "F", "country_code": "ES"},
                       {"id": 2, "name": "Real Madrid Castilla", "gender": "M", "country_code": "ES"},
                       {"id": 3, "name": "Real Madrid", "gender": "M", "country_code": "ES"}]}
    assert bsd.pick_team(raw) == 3
    ev = {"results": [{"id": 9, "home_team_id": 3, "home_team": "Real Madrid", "away_team_id": 4, "away_team": "Osasuna"}]}
    assert bsd.find_event(ev, 3, "Real Madrid", "CA Osasuna", True)["id"] == 9
    assert bsd.find_event(ev, 3, "Osasuna", "Real Madrid", False) is None


def test_bsd_silent_without_key(tmp_db):
    s = bsd.BSD(key="")
    assert not s.available()
    run(s.close())


# ---------- сборщик ----------

def test_collector_mixes_and_survives_broken_addon(tmp_db, monkeypatch):
    conn = store.connect()
    c, _ = _fake_collector(conn, monkeypatch)
    (tmp_db / "disabled_sources").write_text("fotmob,sofascore")
    c.bsd.key = "x"

    async def blocks(fid, m):
        return _fm()

    async def broken(fid, m):
        raise SourceError("нет ответа")

    monkeypatch.setattr(c, "_weather", broken)
    monkeypatch.setattr(c, "_bsd_blocks", blocks)
    m = run(c.refresh_match("6106274"))
    assert m["source"] == "espn" and m["mixed"]["ratings"] == "bsd" and "momentum" in m["available"]
    # BSD отвалился: добытое раньше остаётся
    monkeypatch.setattr(c, "_bsd_blocks", broken)
    m = run(c.refresh_match("6106274"))
    assert m["source"] == "espn" and "ratings" in m["available"] and m["mixed"]["ratings"] == "bsd"
    assert store.get(conn, "ltc:6106274")["source"] == "espn"
    run(c.close())


def test_slow_addon_does_not_hold_match(tmp_db, monkeypatch):
    conn = store.connect()
    c, _ = _fake_collector(conn, monkeypatch)
    (tmp_db / "disabled_sources").write_text("fotmob,sofascore,openmeteo")
    monkeypatch.setattr(config, "ENRICH_TIMEOUT", 0.05)
    c.bsd.key = "x"

    async def slow(fid, m):
        await asyncio.sleep(30)

    monkeypatch.setattr(c, "_bsd_blocks", slow)
    t = time.time()
    assert run(c.refresh_match("6106274"))["source"] == "espn" and time.time() - t < 5
    run(c.close())


def test_addon_refreshes_in_background_and_survives_timeout(tmp_db):
    async def go():
        c, n = Collector(store.connect()), []

        async def fetch():
            n.append(1)
            await asyncio.sleep(0.05)
            return len(n)

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(c._add("bsd", "1", "stats", 60, fetch), 0.01)
        await asyncio.sleep(0.1)
        assert await c._add("bsd", "1", "stats", 60, fetch) == 1      # оборванная загрузка дошла до кэша
        t = time.time()
        assert await c._add("bsd", "1", "stats", 0, fetch) == 1 and time.time() - t < 0.04   # старое сразу
        await asyncio.sleep(0.1)
        assert await c._add("bsd", "1", "stats", 60, fetch) == 2
        await c.close()

    run(go())


def test_new_cup_match_gets_stable_number(tmp_db):
    conn = store.connect()
    c = Collector(conn)
    f = {"id": "espn:401945482", "ids": {"fotmob": None, "espn": "401945482", "espn_league": "esp.copa_del_rey"}}
    c._number_fixtures([f])
    assert f["id"] == config.ESPN_ID_BASE + 401945482 < 2 ** 53
    assert store.to_fotmob(conn, "match", "espn", "401945482") == str(f["id"])
    run(c.close())


# ---------- карточки из своих матчей ----------

@pytest.fixture()
def own_db(tmp_db):
    conn = store.connect()
    store.put(conn, "match:6106274", "fotmob", _fm())
    return conn


def test_own_card_equals_match(own_db):
    ms = own_stats.load_matches(own_db)
    assert len(ms) == 1
    us = ms[0]["_us"]
    goal = next((e for e in ms[0]["events"] if e["type"] == "goal" and e["side"] == us and not e.get("own_goal")), None)
    p = goal["player"] if goal else ms[0]["lineups"][us]["starters"][0]
    card = own_stats.player_card(ms, p["id"], {"name": p["name"], "line": "attackers"}, None)
    assert card["source"] == "own" and card["season"]["totals"]["matches"] == 1
    if goal:
        assert card["season"]["totals"]["goals"] >= 1
    assert 1 <= card["recent"][0]["minutes"] <= 90
    json.dumps(card)


def test_own_card_keeps_bio_and_richer_season(own_db):
    ms = own_stats.load_matches(own_db)
    p = ms[0]["lineups"][ms[0]["_us"]]["starters"][3]
    old = {"id": p["id"], "name": p["name"], "height": 190, "career": [{"team": {"id": 1}}], "recent": [],
           "season": {"name": "2026/2027", "totals": {"matches": 30}}}
    card = own_stats.player_card(ms, p["id"], {"name": p["name"]}, old)
    assert card["height"] == 190 and card["career"] and card["season"]["totals"]["matches"] == 30
