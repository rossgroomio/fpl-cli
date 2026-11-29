"""Tests for the `league-season` command (issue #566, slice 1)."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

from click.testing import CliRunner

from fpl_cli.cli.league_season import league_season_command
from fpl_cli.models.league_history import LedgerLostClaim, LedgerPlayer, LedgerTransaction
from fpl_cli.services.league_history import LeagueHistoryStore
from tests.conftest import make_history_row

SEASON = "2026-27"
LEAGUE_ID = 42

_SETTINGS: dict[str, Any] = {"fpl": {"classic_league_id": LEAGUE_ID, "draft_league_id": LEAGUE_ID}}

_POSITIONS = ["GK", *["DEF"] * 4, *["MID"] * 4, *["FWD"] * 2, "GK", "DEF", "MID", "FWD"]


def _squad(base_code: int, bench_mid_points: int = 0) -> list[LedgerPlayer]:
    return [
        LedgerPlayer(
            name=f"P{base_code + slot}", team="ARS", position=position,
            code=base_code + slot,
            points=2 if slot < 11 else (bench_mid_points if slot == 13 else 0),
            contributed=slot < 11,
        )
        for slot, position in enumerate(_POSITIONS)
    ]


def _store(fpl_format: str = "classic") -> LeagueHistoryStore:
    return LeagueHistoryStore(SEASON, fpl_format, LEAGUE_ID)  # type: ignore[arg-type]


def _row(gw: int, key: int, name: str, *, fpl_format: str = "classic", **kwargs):
    return make_history_row(
        season=SEASON, fpl_format=fpl_format, league_id=LEAGUE_ID,
        gameweek=gw, manager_key=key, manager_name=name, **kwargs,
    )


def _invoke(args: list[str] | None = None, *, settings: dict[str, Any] | None = None):
    with (
        patch("fpl_cli.cli.league_season.get_settings", return_value=settings or _SETTINGS),
        patch("fpl_cli.cli.league_season.season_label", return_value=SEASON),
    ):
        return CliRunner().invoke(league_season_command, args or [])


def _seed_classic() -> None:
    store = _store()
    for gw in (1, 2):
        store.append_rows(gw, [
            _row(gw, 1, "Alice", gross_points=60, transfer_cost=4, squad=_squad(100, 9)),
            _row(gw, 2, "Bob", gross_points=50, transfer_cost=0, squad=_squad(200)),
        ])


def _seed_draft() -> None:
    store = _store("draft")
    won = LedgerTransaction(
        player_in="Target", player_in_team="CHE", player_in_code=777,
        player_out="P105", player_out_team="ARS", player_out_code=105,
    )
    lost = LedgerLostClaim(
        player_in="Target", player_in_team="CHE", player_in_code=777,
        player_out="P205", player_out_team="ARS", player_out_code=205, priority=1,
    )
    store.append_rows(1, [
        _row(1, 1, "Alice", fpl_format="draft", gross_points=40, squad=_squad(100),
             transactions=[won], lost_claims=[]),
        _row(1, 2, "Bob", fpl_format="draft", gross_points=30, squad=_squad(200),
             lost_claims=[lost]),
    ])


def _payload(result) -> dict[str, Any]:
    return json.loads(result.stdout)


class TestTableOutput:
    def test_the_tables_name_every_manager_best_first(self):
        _seed_classic()

        result = _invoke()

        assert result.exit_code == 0, result.output
        output = result.output.replace("\n", "")
        assert output.index("Alice") < output.index("Bob")
        assert "2-0-0" in output
        assert "hindsight" in output

    def test_a_gap_is_named_beneath_the_tables(self):
        store = _store()
        for gw in (1, 3):
            store.append_rows(gw, [_row(gw, 1, "Alice", gross_points=50)])

        output = _invoke().output.replace("\n", "")

        assert "GW2 was never captured" in output

    def test_an_empty_partition_explains_where_history_comes_from(self):
        result = _invoke()

        assert result.exit_code == 0, result.output
        assert "No league history is recorded" in result.output.replace("\n", "")

    def test_draft_shows_contested_claims(self):
        _seed_draft()

        output = _invoke(["--draft"]).output.replace("\n", "")

        assert "Contested claims" in output
        assert "Target" in output

    def test_a_manager_name_with_markup_is_not_interpreted(self):
        _store().append_rows(1, [_row(1, 1, "[b]A[/b]", gross_points=50)])

        output = _invoke().output.replace("\n", "")

        assert "[b]A[/b]" in output


class TestJsonOutput:
    def test_the_envelope_carries_the_measures_and_their_coverage(self):
        _seed_classic()

        result = _invoke(["--format", "json"])

        assert result.exit_code == 0, result.output
        payload = _payload(result)
        assert payload["command"] == "league-season"
        meta = payload["metadata"]
        assert meta["season"] == SEASON
        assert meta["gameweek"] == 2
        assert meta["manager_count"] == 2
        assert meta["hindsight_measures"] == ["bench", "keeper"]
        assert meta["gaps"]["uncaptured"] == []
        alice = payload["data"]["managers"][0]
        assert alice["manager_name"] == "Alice"
        assert alice["scores"]["mean"] == 56.0, "net of the four-point hit"
        assert alice["scores"]["gameweeks"] == [1, 2]
        assert alice["all_play"] == {
            "gameweeks": [1, 2], "wins": 2, "draws": 0, "losses": 0, "win_share": 1.0,
        }
        assert alice["bench"]["points"] == 14
        assert alice["bench"]["hindsight"] is True
        assert payload["data"]["ownership"] is None
        assert payload["data"]["contested_claims"] is None

    def test_draft_payload_carries_ownership_and_claims_by_code(self):
        _seed_draft()

        data = _payload(_invoke(["--draft", "--format", "json"]))["data"]

        claim = data["contested_claims"][0]
        assert claim["code"] == 777
        assert claim["winner_manager_name"] == "Alice"
        assert claim["losers"] == [{"manager_key": 2, "manager_name": "Bob", "priority": 1}]
        assert all(isinstance(p["code"], int) and p["code"] > 0 for p in data["ownership"])

    def test_stdout_stays_parseable_when_the_ledger_is_empty(self):
        result = _invoke(["--format", "json"])

        assert result.exit_code == 0, result.output
        assert _payload(result)["data"]["managers"] == []

    def test_a_missing_league_id_is_an_error_envelope_and_exit_one(self):
        result = _invoke(["--format", "json"], settings={"fpl": {}})

        assert result.exit_code == 1
        payload = _payload(result)
        assert payload["command"] == "league-season"
        assert "league id" in payload["error"]

    def test_a_bad_season_label_is_an_error_envelope(self):
        result = _invoke(["--season", "2026", "--format", "json"])

        assert result.exit_code == 1
        assert "not a season label" in _payload(result)["error"]

    def test_an_explicit_gameweek_bounds_the_measures(self):
        _seed_classic()

        payload = _payload(_invoke(["-g", "1", "--format", "json"]))

        assert payload["metadata"]["gameweek"] == 1
        assert payload["data"]["managers"][0]["scores"]["gameweeks"] == [1]


class TestReviewFollowUps:
    def test_the_configured_format_picks_the_draft_ledger_without_the_flag(self):
        from fpl_cli.cli._context import Format

        _seed_draft()
        with patch("fpl_cli.cli.league_season.get_format", return_value=Format.DRAFT):
            payload = _payload(_invoke(["--format", "json"]))

        assert payload["metadata"]["fpl_format"] == "draft"
        assert payload["data"]["contested_claims"]

    def test_a_gameweek_past_the_latest_recorded_is_clamped_to_it(self):
        _seed_classic()

        payload = _payload(_invoke(["-g", "99", "--format", "json"]))

        assert payload["metadata"]["gameweek"] == 2
        assert payload["metadata"]["gaps"]["uncaptured"] == []

    def test_a_gameweek_below_one_is_rejected(self):
        result = _invoke(["-g", "0"])

        assert result.exit_code == 2

    def test_qualifiers_go_to_stderr_and_the_tables_to_stdout(self):
        store = _store()
        for gw in (1, 3):
            store.append_rows(gw, [_row(gw, 1, "Alice", gross_points=50)])

        result = _invoke()

        assert "GW2 was never captured" in result.stderr.replace("\n", "")
        assert "GW2 was never captured" not in result.stdout.replace("\n", "")
        assert "Alice" in result.stdout

    def test_nothing_measured_shows_a_dash_and_null_not_zero(self):
        _store().append_rows(1, [_row(1, 1, "Alice", gross_points=50, tier="coarse")])

        payload = _payload(_invoke(["--format", "json"]))
        alice = payload["data"]["managers"][0]

        assert alice["bench"]["points"] is None
        assert alice["players"]["used"] is None
        assert alice["scores"]["stdev"] is None, "one gameweek is no spread"
