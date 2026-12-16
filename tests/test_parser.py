import asyncio
from datetime import date

import pandas as pd

from bga_arknova.dashboard import (
    _filter_matchups,
    _load_preferences,
    _normalize_date_range,
    _opponent_rating_summary,
    _refresh_all_stored_players,
    _save_preferences,
    _scrape_with_login_fallback,
)
from bga_arknova.parser import parse_history_api_row, parse_history_row, parse_replay_payload, performance_rating
from bga_arknova.scraper import BgaLoginRequiredError, _is_finished_history_row, _request_json_with_retry
from bga_arknova.seasons import ARENA_SEASONS, season_code_for_date


def test_history_row():
    row = {"title": "方舟动物园 #947744175", "date": "2026/11/14 14:58 48 mn",
           "results": "第1名 example_player 115 第2名 example_opponent 108", "rating": "+6 → 1952 分 4 → 703",
           "player_names": ["example_player", "example_opponent"], "player_ids": ["12345678", "87654321"]}
    game = parse_history_row(row, 12345678, "example_player")
    assert game["table_id"] == 947744175
    assert game["is_arena"] == 1
    assert game["player_elo_before"] == 1946
    assert game["won"] == 1


def test_replay_payload():
    got = parse_replay_payload([{"move_nbr": 32, "zoo_map": "A", "log": "example_player upgraded Animals action"}])
    assert got["moves"] == 32
    assert got["map_name"] == "A"
    assert got["action_animals"] == 1


def test_performance_rating_balanced():
    assert performance_rating(5, 5, 1800) == 1800


def test_history_api_keeps_arena_separate_from_elo():
    row = {"table_id": "1", "players": "12345678,2", "player_names": "example_player,opponent",
           "scores": "115,108", "ranks": "1,2", "start": "1794244753", "end": "1794246783",
           "elo_win": "8", "elo_after": "1959", "arena_win": "0.0014", "arena_after": "501.1880",
           "normalend": "1", "unranked": "0", "concede": "0"}
    game = parse_history_api_row(row, 12345678, "example_player")
    assert game["player_elo_after"] == 1959
    assert game["arena_rating_after"] == 501.188
    assert "arena_after" not in game


def test_matchup_filters_combine_rating_moves_and_action_state():
    games = pd.DataFrame([
        {"table_id": 1, "opponent_name": "Alpha", "opponent_bga_rating": 600, "moves": 30, "won": 1,
         "surrendered": 0, "unfinished": 0, "action_animals": 1},
        {"table_id": 2, "opponent_name": "Beta", "opponent_bga_rating": 750, "moves": 36, "won": 0,
         "surrendered": 0, "unfinished": 0, "action_animals": 0},
        {"table_id": 3, "opponent_name": "Alpha Two", "opponent_bga_rating": 680, "moves": 33, "won": 1,
         "surrendered": 1, "unfinished": 0, "action_animals": 1},
    ])
    result = _filter_matchups(
        games,
        opponent_query="alpha",
        opponent_rating_col="opponent_bga_rating",
        opponent_rating_range=(550, 700),
        moves_range=(28, 32),
        results={1},
        ending="正常完成",
        action_filters={"action_animals": "已升级"},
    )
    assert result.table_id.tolist() == [1]


def test_ark_nova_arena_season_boundaries():
    assert len(ARENA_SEASONS) == 14
    assert season_code_for_date("2023-07-10") is None
    assert season_code_for_date("2023-07-11") == "S1"
    assert season_code_for_date("2023-10-09") == "S1"
    assert season_code_for_date("2023-10-10") == "S2"
    assert season_code_for_date("2026-07-14") == "S12"
    assert season_code_for_date("2026-07-15") == "S13"
    assert season_code_for_date("2026-10-13") == "S14"
    assert season_code_for_date("2027-01-11") == "S14"
    assert season_code_for_date("2027-01-12") is None


def test_refresh_all_saved_players_continues_after_failure(monkeypatch, tmp_path):
    calls = []

    async def fake_scrape(root, player_id, **kwargs):
        calls.append(player_id)
        kwargs["progress_callback"]("history", 1, 1, "历史完成")
        if player_id == 2:
            raise RuntimeError("测试失败")
        kwargs["progress_callback"]("tables", 1, 1, "统计完成")

    monkeypatch.setattr("bga_arknova.dashboard.scrape", fake_scrape)
    players = [
        {"id": 1, "name": "Alpha", "path": tmp_path / "1.sqlite3"},
        {"id": 2, "name": "Beta", "path": tmp_path / "2.sqlite3"},
        {"id": 3, "name": "Gamma", "path": tmp_path / "3.sqlite3"},
    ]
    progress = []
    successes, failures, warnings = asyncio.run(
        _refresh_all_stored_players(tmp_path, players, lambda current, total, message: progress.append((current, total, message)))
    )
    assert calls == [1, 2, 3]
    assert successes == ["Alpha", "Gamma"]
    assert len(failures) == 1 and "Beta" in failures[0]
    assert warnings == []
    assert progress[-1][0] == 3.0


def test_bga_json_request_retries_empty_responses(monkeypatch):
    class FakeResponse:
        status = 200

        def __init__(self, body):
            self.body = body

        async def text(self):
            return self.body

    class FakeRequest:
        def __init__(self):
            self.calls = 0

        async def get(self, url, **kwargs):
            self.calls += 1
            body = "" if self.calls < 3 else '{"status": 1, "data": {}}'
            return FakeResponse(body)

    class FakeContext:
        def __init__(self):
            self.request = FakeRequest()

    monkeypatch.setattr("bga_arknova.scraper.random.uniform", lambda *_: 0)
    context = FakeContext()
    status, payload = asyncio.run(
        _request_json_with_retry(context, "https://example.invalid", headers={}, label="test", attempts=3)
    )
    assert status == 200
    assert payload["status"] == 1
    assert context.request.calls == 3


def test_dashboard_refresh_opens_login_and_retries(monkeypatch, tmp_path):
    scrape_calls = []
    login_calls = []
    progress = []

    async def fake_scrape(root, player_id, **kwargs):
        scrape_calls.append((player_id, kwargs["headless"]))
        if len(scrape_calls) == 1:
            raise BgaLoginRequiredError("expired")
        return tmp_path / "player.sqlite3"

    async def fake_login(root, player_id):
        login_calls.append(player_id)

    monkeypatch.setattr("bga_arknova.dashboard.scrape", fake_scrape)
    monkeypatch.setattr("bga_arknova.dashboard.login_bga", fake_login)
    result = asyncio.run(
        _scrape_with_login_fallback(
            tmp_path,
            123,
            progress_callback=lambda phase, current, total, message: progress.append((phase, current, message)),
        )
    )
    assert result == tmp_path / "player.sqlite3"
    assert scrape_calls == [(123, True), (123, True)]
    assert login_calls == [123]
    assert [item[0] for item in progress] == ["login", "login"]


def test_history_filter_skips_live_games_but_keeps_completed_abnormal_endings():
    assert not _is_finished_history_row({"table_id": 1, "end": "0", "normalend": "0"})
    assert not _is_finished_history_row({"table_id": 2, "end": None})
    assert _is_finished_history_row({"table_id": 3, "end": "1794246783", "normalend": "1"})
    assert _is_finished_history_row({"table_id": 4, "end": "1794246783", "normalend": "0", "concede": "1"})


def test_dashboard_preferences_survive_restart(tmp_path):
    state = {
        "filter_seasons": ["S12", "S13"],
        "filter_date_range": (date(2026, 1, 2), date(2026, 11, 3)),
        "filter_maps": ["Map A"],
        "filter_window": 45,
        "chart_moves": False,
        "unrelated_secret": "must not be persisted",
    }
    _save_preferences(tmp_path, state)
    restored = _load_preferences(tmp_path)
    assert restored["filter_seasons"] == ["S12", "S13"]
    assert restored["filter_date_range"] == (date(2026, 1, 2), date(2026, 11, 3))
    assert restored["filter_maps"] == ["Map A"]
    assert restored["filter_window"] == 45
    assert restored["chart_moves"] is False
    assert "unrelated_secret" not in restored


def test_date_range_migrates_string_and_partial_values():
    lower = date(2023, 7, 11)
    upper = date(2026, 12, 12)
    assert _normalize_date_range(("2026-12-03",), lower, upper) == (date(2026, 12, 3), upper)
    assert _normalize_date_range(("2026-01-02", "2026-11-03"), lower, upper) == (
        date(2026, 1, 2), date(2026, 11, 3)
    )
    assert _normalize_date_range("invalid", lower, upper) == (lower, upper)


def test_opponent_rating_summary_uses_displayed_bga_bands():
    games = pd.DataFrame(
        {"opponent_bga_rating": [99, 100, 150, 199, 200, None], "won": [1, 1, 0, 1, 0, 1]}
    )
    summary = _opponent_rating_summary(games)
    assert summary["对手BGA分段"].tolist() == ["0–99", "100–199", "200–299"]
    assert summary["对局"].tolist() == [1, 3, 1]
    assert summary["胜率"].tolist() == [1.0, 2 / 3, 0.0]

