"""Прогнозы на матч без назначенного часа: флаги time_tbd / date_tbd в ответе, правила приёма прежние
(приём закрывается по kickoff источника — заглушке 00:00 UTC, пока час не назначат)."""
from datetime import datetime, timezone

from app import store
from app.predictions.service import PredictionService
from app.predictions.snapshot_provider import SnapshotProvider
from app.sources import fotmob

from ..test_tbd import COPA, _team_with_copa


def test_predict_matches_view_has_flags_and_closes_at_stub(tmp_db, env):
    conn = store.connect()
    raw = _team_with_copa()
    fx = [f for f in fotmob.normalize_fixtures(raw) if f["id"] == COPA or f["status"]["finished"]]
    store.put(conn, "fixtures", "fotmob", fx)
    store.put(conn, "team", "fotmob", fotmob.normalize_team(raw))
    conn.close()
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    svc = PredictionService(SnapshotProvider(clock=lambda: now.timestamp()), clock=lambda: now)
    nxt = svc.matches(None)["next"]
    assert nxt["id"] == str(COPA) and nxt["time_tbd"] is True and nxt["date_tbd"] is False
    assert nxt["accepting"] is True and nxt["closes_at"] == nxt["kickoff_utc"] == "2026-12-16T00:00:00Z"
    assert all(m["time_tbd"] is False for m in svc.matches(None)["recent"])
