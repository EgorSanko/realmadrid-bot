"""Статистика игроков Реала из наших же снимков матчей: сезон, последние матчи, лидеры команды.
Источник матча неважен (FotMob, ESPN…), лишних запросов нет. Биография и карьера — из прежней карточки."""
import json

from . import config
from .model import age_on, empty_player, finish_player, img_player, name_key

RECENT_LIMIT = 10


def load_matches(conn) -> list[dict]:
    """Сыгранные матчи Реала с составом, старые первыми."""
    out = []
    for (raw,) in conn.execute("SELECT data FROM snapshots WHERE key LIKE 'match:%'"):
        m = json.loads(raw)
        if not m["status"]["finished"] or not m.get("kickoff") or not (m.get("lineups") or {}).get("home"):
            continue
        side = next((s for s in ("home", "away") if str(m[s].get("id")) == str(config.TEAM_ID)), None)
        if side and (m["tournament"] or {}).get("id") in config.LEAGUES:
            out.append({**m, "_us": side})
    return sorted(out, key=lambda m: m["kickoff"])


def season_bounds(kickoff: str) -> tuple[str, str, str]:
    y = int(kickoff[:4]) - (int(kickoff[5:7]) < 7)
    return f"{y}/{y + 1}", f"{y}-07-01", f"{y + 1}-07-01"


def known_names(matches: list[dict]) -> dict:
    """Имя → id FotMob по всем составам сезона; одно имя у двух разных людей — не берём."""
    seen: dict[str, set] = {}
    for m in matches:
        for side in ("home", "away"):
            lu = m["lineups"].get(side) or {}
            for p in (lu.get("starters") or []) + (lu.get("subs") or []):
                if p.get("id") and name_key(p.get("name")):
                    seen.setdefault(name_key(p["name"]), set()).add(p["id"])
    return {k: next(iter(v)) for k, v in seen.items() if len(v) == 1}


def _is(p: dict | None, pid: int, key: str) -> bool:
    if not p:
        return False
    return str(p["id"]) == str(pid) if p.get("id") else bool(key) and name_key(p.get("name")) == key


def match_row(m: dict, pid: int, name: str | None) -> dict | None:
    """Строка игрока за матч; в заявке не было — None."""
    us, them, key = m["_us"], "away" if m["_us"] == "home" else "home", name_key(name)
    lu = m["lineups"].get(us) or {}
    st = next((p for p in lu.get("starters") or [] if _is(p, pid, key)), None)
    sb = None if st else next((p for p in lu.get("subs") or [] if _is(p, pid, key)), None)
    p = st or sb
    if not p:
        return None
    ev = [e for e in m["events"] if e.get("side") == us and not e.get("shootout")]
    goals = [e for e in ev if e["type"] == "goal" and not e.get("own_goal")]
    cards = [e for e in ev if e["type"] == "card" and _is(e.get("player"), pid, key)]
    red = next((e for e in cards if e.get("card") in ("red", "second_yellow")), None)
    played = bool(st) or p.get("sub_in") is not None
    minutes = None
    if played:
        ends = [x for x in (p.get("sub_out"), red and red.get("minute")) if x is not None]
        minutes = max(1, min(90, *ends, 90) - (0 if st else min(90, p["sub_in"])))
    ours, theirs = m[us]["score"], m[them]["score"]
    return {
        "match_id": m["id"], "kickoff": m["kickoff"],
        "tournament": {k: m["tournament"].get(k) for k in ("id", "name", "logo")},
        "team": {k: m[us].get(k) for k in ("id", "name", "logo")},
        "opponent": {k: m[them].get(k) for k in ("id", "name", "logo")},
        "home": us == "home", "score": [m["home"]["score"], m["away"]["score"]],
        "result": "W" if ours > theirs else "L" if ours < theirs else "D", "conceded": theirs,
        "played": played, "bench": not played, "minutes": minutes, "started": bool(st),
        "goals": sum(_is(e.get("player"), pid, key) for e in goals),
        "assists": sum(_is(e.get("assist"), pid, key) for e in goals),
        "yellow": sum(e.get("card") == "yellow" for e in cards), "red": int(red is not None),
        "rating": p.get("rating"),
        "potm": bool(m.get("potm")) and _is(m["potm"], pid, key),
    }


_SUM = ("minutes", "goals", "assists", "yellow", "red")


def _totals(rows: list[dict], keeper: bool) -> dict:
    marks = [r["rating"] for r in rows if r["rating"] is not None]
    out = {"matches": len(rows), "started": sum(r["started"] for r in rows), **{k: sum(r[k] for r in rows) for k in _SUM},
           # средняя честна, только если оценка есть почти за все матчи
           "rating": round(sum(marks) / len(marks), 2) if marks and len(marks) >= 0.8 * len(rows) else None,
           "clean_sheets": None, "conceded": None, "saves": None}
    if keeper:
        out["conceded"] = sum(r["conceded"] or 0 for r in rows)
        out["clean_sheets"] = sum(r["conceded"] == 0 for r in rows)
    return out


def rows_of(matches: list[dict], pid: int, name: str | None) -> list[dict]:
    if not matches:
        return []
    _, start, end = season_bounds(matches[-1]["kickoff"])
    rows = (match_row(m, pid, name) for m in matches if start <= m["kickoff"] < end)
    return [r for r in rows if r and r["played"]]


def player_card(matches: list[dict], pid: int, squad: dict, old: dict | None) -> dict | None:
    """Карточка: биография и карьера — прежние, сезон и последние матчи — посчитаны."""
    name = squad.get("name") or (old or {}).get("name")
    rows = rows_of(matches, pid, name)
    if not old and not rows:
        return None
    p = {**empty_player(pid), **(old or {})}
    for k in ("fallback_errors", "updated_at"):
        p.pop(k, None)
    p["name"] = p["name"] or name
    p["number"] = squad.get("number") or p["number"]
    p["birth"] = p["birth"] or squad.get("birth")
    p["age"] = age_on(p["birth"]) or p["age"]
    p["country"] = p["country"] or squad.get("country")
    p["team"] = p["team"] or {"id": config.TEAM_ID, "name": "Real Madrid", "logo": f"/img/team/{config.TEAM_ID}.png",
                              "on_loan": False}
    if p["role"] is None:
        p["role"] = {"goalkeepers": "GK", "defenders": "DF", "midfielders": "MF", "attackers": "FW"}.get(squad.get("line"))
    p["status"] = None      # травмы — свежие, из снимка команды (collector._merge_team_status)
    if rows:
        keeper, by_league = p["role"] == "GK", {}
        for r in rows:
            by_league.setdefault(r["tournament"]["id"], []).append(r)
        was = ((old or {}).get("season") or {})
        season = season_bounds(rows[-1]["kickoff"])[0]
        # карточка источника знает больше матчей, чем наши снимки (пропуск в истории) — её сезон и оставляем
        if was.get("name") != season or ((was.get("totals") or {}).get("matches") or 0) <= len(rows):
            total = _totals(rows, keeper)
            if not keeper:
                for k in ("clean_sheets", "conceded", "saves"):
                    total.pop(k)
            total.pop("started")
            p["season"] = {"name": season, "team": rows[-1]["team"], "totals": total,
                           "tournaments": [{"league": rs[-1]["tournament"], **_totals(rs, keeper)}
                                           for rs in sorted(by_league.values(), key=len, reverse=True)]}
        fresh = {str(r["match_id"]): {k: v for k, v in r.items() if k != "started"} for r in rows}
        for r in (old or {}).get("recent") or []:
            fresh[str(r["match_id"])] = r          # матчи сборной и клуба из прежней карточки
        p["recent"] = sorted(fresh.values(), key=lambda r: r["kickoff"] or "", reverse=True)[:RECENT_LIMIT]
    return finish_player(p, "own")


def enrich_team(team: dict, matches: list[dict], cards: dict[int, dict]) -> dict:
    """Состав от ESPN: голы, передачи, карточки, рост, стоимость, амплуа; лидеры сезона и тренер."""
    board = []
    for line, players in team["squad"].items():
        for p in players:
            if not p.get("id"):
                continue
            rows = rows_of(matches, p["id"], p["name"])
            t = _totals(rows, line == "goalkeepers")
            p.update({k: t[k] for k in ("goals", "assists", "yellow", "red", "rating")})
            c = cards.get(int(p["id"])) or {}
            p["height"] = p.get("height") or c.get("height")
            p["value_eur"] = p.get("value_eur") or c.get("value_eur")
            p["position"] = ",".join(c.get("positions") or []) or p.get("position")
            if (c.get("country") or {}).get("code"):
                p["country"] = {k: c["country"].get(k) for k in ("code", "name", "flag")}
            board.append((p, t))

    def top(key, ok=lambda t: True):
        rows = sorted((x for x in board if x[1][key] and ok(x[1])), key=lambda x: -x[1][key])
        return [{"id": p["id"], "name": p["name"], "value": t[key], "photo": img_player(p["id"])} for p, t in rows[:3]]

    half = max((t["matches"] for _, t in board), default=0) / 3
    leaders = {"goals": top("goals"), "assists": top("assists"), "rating": top("rating", lambda t: t["matches"] >= half)}
    if any(leaders.values()):
        team["leaders"] = leaders
    for m in reversed(matches):
        coach = m["lineups"][m["_us"]].get("coach")
        if coach and coach.get("name"):
            # тренер из последнего состава — только если ESPN сейчас тоже называет его
            if not coach.get("id"):      # BSD даёт только имя — id (и фото) из прежних составов
                same = (x["lineups"][x["_us"]].get("coach") or {} for x in reversed(matches))
                coach = next((c for c in same if c.get("id") and name_key(c.get("name")) == name_key(coach["name"])), coach)
            if name_key(coach["name"].split()[-1]) in {name_key(x) for x in team.get("_coaches") or []}:
                team["coach"] = {"id": coach.get("id"), "name": coach["name"], "photo": img_player(coach.get("id")), "country": None}
            break
    team.pop("_coaches", None)
    for k in ("leaders", "coach"):
        if team.get(k) and k not in team["available"]:
            team["available"].append(k)
    return team
