"""BSD (sports.bzzoiro.com, API v2) — добавка к основному источнику: оценки, xG, давление, судья, личные встречи,
травмы. Нужен бесплатный ключ BSD_API_KEY (7500 запросов в сутки); без ключа источник молчит.

Написан по документации (docs/football/*.md, openapi.json). Поле, которого нет в ответе, просто не попадёт в снимок.
"""
import os
from datetime import datetime, timedelta

from ..model import (compute_available, country_ref, empty_match, img_player, iso_utc, lineup_player, name_key, num,
                     person, resolve_player, same_team, stat_list)
from .base import HttpxSource, NotFound

BASE = "https://sports.bzzoiro.com/api/v2"


class BSD(HttpxSource):
    name = "bsd"
    timeout = 8

    def __init__(self, key: str | None = None):
        super().__init__()
        self.key = (os.environ.get("BSD_API_KEY", "") if key is None else key).strip()
        if self.key:
            self.client.headers["Authorization"] = f"Token {self.key}"

    def disabled(self) -> bool:
        return not self.key or super().disabled()

    async def teams(self, name: str) -> dict:
        return await self.get(f"{BASE}/teams/", {"name": name}, kind="teams")

    async def events(self, team_id, day_from: str, day_to: str) -> dict:
        return await self.get(f"{BASE}/events/", {"team_id": team_id, "date_from": day_from, "date_to": day_to},
                              kind="events")

    async def event(self, eid) -> dict:
        return await self.get(f"{BASE}/events/{eid}/", kind="event")

    async def part(self, eid, name: str) -> dict:
        """stats | player-stats | lineups | h2h; у матча этого нет — пустой ответ."""
        try:
            return await self.get(f"{BASE}/events/{eid}/{name}/", kind=name) or {}
        except NotFound:
            return {}

    async def referee(self, rid) -> dict:
        return await self.get(f"{BASE}/referees/{rid}/", kind="referee")

    async def squad(self, team_id) -> dict:
        return await self.get(f"{BASE}/teams/{team_id}/squad/", {"played_within_days": 365}, kind="squad")


def pick_team(raw: dict, name: str = "Real Madrid", country: str = "ES") -> int | None:
    """Мужская первая команда: точное имя, а не «Real Madrid Castilla» и не женская."""
    rows = [t for t in raw.get("results") or [] if name_key(t.get("name")) == name_key(name)
            and t.get("gender") != "F" and t.get("country_code") in (country, "", None)]
    return rows[0].get("id") if len(rows) == 1 else None


def day_range(kickoff: str) -> tuple[str, str]:
    d = datetime.strptime(kickoff[:10], "%Y-%m-%d")
    return tuple((d + timedelta(days=x)).strftime("%Y-%m-%d") for x in (-1, 1))


def find_event(raw: dict, our_id, home: str, away: str, we_home: bool) -> dict | None:
    """Матч Реала в эти дни: сторона Реала и имя соперника обязаны совпасть."""
    for e in raw.get("results") or []:
        if (str(e.get("home_team_id")) == str(our_id)) != we_home:
            continue
        if same_team(e.get("away_team") if we_home else e.get("home_team"), away if we_home else home):
            return e
    return None


# имена сверх восьми обязательных в документации перечислены не все — на каждый показатель несколько вариантов
_STATS = {
    "possession": ("ball_possession",), "shots_total": ("total_shots",), "shots_on_target": ("shots_on_target",),
    "shots_off_target": ("shots_off_target",), "shots_blocked": ("blocked_shots",),
    "shots_woodwork": ("hit_woodwork",), "corners": ("corner_kicks",), "fouls": ("fouls",),
    "offsides": ("offsides",), "yellow_cards": ("yellow_cards",), "red_cards": ("red_cards",),
    "big_chances": ("big_chances",), "big_chances_missed": ("big_chances_missed",),
    "shots_inside_box": ("shots_inside_box",), "shots_outside_box": ("shots_outside_box",),
    "touches_opp_box": ("touches_in_penalty_area", "touches_in_opposition_box"),
    "passes_total": ("passes", "total_passes"), "passes_accurate": ("accurate_passes",),
    "throws": ("throw_ins",), "tackles": ("tackles", "total_tackles"), "interceptions": ("interceptions",),
    "clearances": ("clearances",), "saves": ("goalkeeper_saves", "saves"),
}


def _stats(raw: dict) -> dict | None:
    def one(h, a):
        h, a = h or {}, a or {}

        def val(s, names):
            return next((num(s[n]) for n in names if s.get(n) is not None), None)

        pairs = {k: (val(h, n), val(a, n)) for k, n in _STATS.items()}

        def xg(s):
            x = s.get("xg")
            return num(x.get("actual")) if isinstance(x, dict) else num(s.get("expected_goals"))

        pairs["xg"] = tuple(round(v, 2) if v is not None else None for v in (xg(h), xg(a)))
        return stat_list({k: v for k, v in pairs.items() if None not in v})

    st = raw.get("stats") or {}
    out = {"all": one(st.get("home"), st.get("away"))}
    for per in ("first_half", "second_half"):
        out[per] = one((st.get(per) or {}).get("home"), (st.get(per) or {}).get("away"))
    return out if out["all"] else None


_OUTCOME = {"goal": "goal", "save": "saved", "miss": "miss", "block": "blocked", "post": "post"}
_SITUATION = {"assisted": "RegularPlay", "regular": "RegularPlay", "corner": "FromCorner", "set-piece": "SetPiece",
              "free-kick": "FreeKick", "penalty": "Penalty", "fast-break": "FastBreak",
              "throw-in-set-piece": "ThrowInSetPiece"}
_BODY = {"left-foot": "LeftFoot", "right-foot": "RightFoot", "head": "Header", "other": "OtherBodyParts"}


def _shots(raw: dict, players: dict) -> list:
    out, seen = [], set()
    for s in raw.get("shotmap") or []:
        pos, sit = s.get("pos") or {}, s.get("sit")
        x, y = num(pos.get("x")), num(pos.get("y"))
        key = (s.get("home"), s.get("min"), s.get("added"), s.get("player_id"), s.get("type"), x, y)
        if sit == "shootout" or x is None or y is None or key in seen:   # серия — не удары; повторы бывают в ленте
            continue
        seen.add(key)
        mi = s.get("min")
        out.append({"x": x, "y": y, "minute": mi, "added": s.get("added") or None,
                    "side": "home" if s.get("home") else "away", "player": players.get(s.get("player_id")),
                    "outcome": _OUTCOME.get(s.get("type"), "miss"), "own_goal": sit == "own-goal",
                    "xg": num(s.get("xg")), "xgot": num(s.get("xgot")), "situation": _SITUATION.get(sit),
                    "body": _BODY.get(s.get("body")),
                    "period": None if mi is None else "FirstHalf" if mi <= 45 else "SecondHalf"})
    # у нас чужие ворота — x = 100; если источник считает от ворот, большинство ударов лежит у нуля
    if out and sum(1 for s in out if s["x"] < 50) > len(out) / 2:
        for s in out:
            s["x"], s["y"] = round(100 - s["x"], 1), round(100 - s["y"], 1)
    return out


def _momentum(raw: dict) -> list:
    pts = [(num(p.get("m")), num(p.get("v"))) for p in raw.get("momentum") or []]
    pts = [(m, v) for m, v in pts if m is not None and v is not None]
    top = max((abs(v) for _, v in pts), default=0)
    k = 100 / top if top > 100 else 1      # шкала фронта ±100, у источника бывает больше
    return [{"minute": m, "value": round(v * k)} for m, v in pts]


def _h2h(raw: dict) -> dict | None:
    if not raw.get("total_matches"):
        return None
    return {"summary": {"home_wins": raw.get("home_wins"), "draws": raw.get("draws"), "away_wins": raw.get("away_wins")},
            "matches": [{"kickoff": iso_utc(x.get("date")), "tournament": None,
                         "home": {"id": None, "name": x.get("home")}, "away": {"id": None, "name": x.get("away")},
                         "score": f"{x['home_score']} - {x['away_score']}"
                         if x.get("home_score") is not None and x.get("away_score") is not None else None,
                         "finished": x.get("home_score") is not None}
                        for x in raw.get("recent_matches") or []][:10]}


def _referee(raw: dict) -> dict | None:
    if not raw.get("name"):
        return None

    def scale(v):
        v = num(v)
        return None if v is None else {"per_match": round(v, 2), "avg": None, "total": None, "level": None,
                                       "fill": None, "avg_fill": None}

    return {"id": None, "photo": None, "matches": num(raw.get("matches")), "league": None,
            "yellow": scale(raw.get("avg_yellow_per_match")), "fouls": scale(raw.get("avg_fouls_per_match")),
            "red": num(raw.get("total_red_cards")), "pens": None}


def normalize_match(b: dict, ctx: dict | None = None) -> dict:
    """b = {event, stats, player-stats, lineups, h2h, referee} → блоки в нашей форме (для blend.fill)."""
    m = empty_match()
    ev, st, lu = b.get("event") or {}, b.get("stats") or {}, b.get("lineups") or {}
    marks = {}
    for r in (b.get("player-stats") or {}).get("player_stats") or []:
        v = num(r.get("rating")) or num(r.get("bsd_rating"))
        if v and (r.get("minutes_played") or 0) > 0:
            marks[r.get("player_id")] = round(float(v), 1)

    players, best = {}, None
    if lu.get("lineup_status") == "confirmed" and lu.get("lineups"):
        m["lineups"] = {"confirmed": True}
        for side in ("home", "away"):
            t = (lu["lineups"] or {}).get(side) or {}

            def pl(p, side=side):
                fid = resolve_player(ctx, side, p.get("jersey_number"), p.get("name"))
                players[p.get("id")] = person(name=p.get("name"), fotmob_id=fid)
                return lineup_player(p.get("name"), p.get("jersey_number"), fotmob_id=fid, position=p.get("position"),
                                     rating=marks.get(p.get("id")), captain=p.get("captain"), source_id=p.get("id"))

            coach = ev.get(f"{side}_coach") or {}
            rows = {"starters": [pl(p) for p in t.get("players") or []], "subs": [pl(p) for p in t.get("substitutes") or []]}
            m["lineups"][side] = {
                "team_id": None, "formation": t.get("formation"), "rating": None, **rows,
                "coach": {"id": None, "name": coach["name"]} if coach.get("name") else None,
                "unavailable": [{"id": fid, "name": p.get("name"), "photo": img_player(fid),
                                 "type": "suspension" if "suspen" in str(p.get("reason") or "").lower() else "injury",
                                 "expected_return": None}
                                for p in ((lu.get("unavailable_players") or {}).get(side) or [])
                                for fid in [resolve_player(ctx, side, None, p.get("name"))]]}
            for p in rows["starters"] + rows["subs"]:
                if p["rating"] is not None and (best is None or p["rating"] > best[0]["rating"]):
                    best = (p, side)
    # лучший игрок — высшая оценка матча, и только после свистка
    if best and ev.get("status") == "finished":
        m["potm"] = {**person(name=best[0]["name"], fotmob_id=best[0]["id"]), "side": best[1], "rating": best[0]["rating"]}
    m["stats"] = _stats(st)
    m["shots"] = _shots(st, players)
    m["momentum"] = _momentum(st)
    m["h2h"] = _h2h(b.get("h2h") or {})
    ref = b.get("referee") or {}
    if ref.get("name"):
        m["referee"] = ref["name"]
        m["referee_country"] = country_ref(ref.get("nationality_a3"), ref.get("country"))
        m["referee_info"] = _referee(ref)
    m["attendance"] = num(ev.get("attendance"))
    m["source"], m["available"] = "bsd", compute_available(m)
    return m


def normalize_injuries(raw: dict, ctx: dict | None = None) -> list:
    out = []
    for p in raw.get("players") or []:
        if p.get("availability") not in ("injured", "suspended", "doubtful"):
            continue
        fid = resolve_player(ctx, None, None, p.get("name"))
        out.append({"id": fid, "name": p.get("name"), "photo": img_player(fid),
                    "type": "suspension" if p["availability"] == "suspended" else "injury",
                    "expected_return": p.get("injury_expected_return")})
    return out
