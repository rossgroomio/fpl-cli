"""Tests for the `league-season` command (issue #566, slice 1)."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from fpl_cli.cli.league_season import _fetch_classic_transfers as _real_fetch_classic_transfers
from fpl_cli.cli.league_season import _fetch_draft_elements as _real_fetch_draft_elements
from fpl_cli.cli.league_season import _fetch_listed_drafts as _real_fetch_listed_drafts
from fpl_cli.cli.league_season import _fetch_swap_points as _real_fetch_swap_points
from fpl_cli.cli.league_season import league_season_command
from fpl_cli.models.league_history import LedgerLostClaim, LedgerPlayer, LedgerTransaction
from fpl_cli.services.league_history import LeagueHistoryStore
from tests.conftest import make_history_row, make_player, make_team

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


@pytest.fixture(autouse=True)
def _no_points_fetch():
    """The draft swap measures fetch player points; no test reaches the network."""
    with patch(
        "fpl_cli.cli.league_season._fetch_swap_points", new=AsyncMock(return_value=None),
    ) as fetch:
        yield fetch


@pytest.fixture(autouse=True)
def _no_transfers_fetch():
    """Classic swap measures fetch FPL's transfer history; no test reaches the network."""
    with patch(
        "fpl_cli.cli.league_season._fetch_classic_transfers", new=AsyncMock(return_value=None),
    ) as fetch:
        yield fetch


@pytest.fixture(autouse=True)
def _no_draft_elements_fetch():
    """The measures against the draft fetch the draft game's player list; no test reaches it."""
    with patch(
        "fpl_cli.cli.league_season._fetch_draft_elements", new=AsyncMock(return_value=None),
    ) as fetch:
        yield fetch


@pytest.fixture(autouse=True)
def _no_listed_drafts_fetch():
    """The draft league's list of held drafts comes from FPL; no test reaches it."""
    with patch(
        "fpl_cli.cli.league_season._fetch_listed_drafts", new=AsyncMock(return_value=None),
    ) as fetch:
        yield fetch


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


def _recorded_points(*extra: int) -> dict[int, int]:
    """Points that agree with what `_squad(100)` recorded: starters 2, bench 0."""
    points = {p.code: p.points for p in _squad(100) if p.code is not None}
    points.update({code: 2 for code in extra})
    return points


class TestSwapValue:
    def _seed(self) -> None:
        # Alice swaps P105 (a MID) for Target in GW2 and keeps him.
        store = _store("draft")
        swap = LedgerTransaction(
            player_in="Target", player_in_team="CHE", player_in_code=777,
            player_out="P105", player_out_team="ARS", player_out_code=105,
        )
        gw2 = [p for p in _squad(100) if p.code != 105]
        gw2.append(LedgerPlayer(name="Target", team="CHE", position="MID", code=777, points=2,
                                contributed=True))
        store.append_rows(1, [
            _row(1, 1, "Alice", fpl_format="draft", gross_points=40, squad=_squad(100),
                 lost_claims=[]),
        ])
        store.append_rows(2, [
            _row(2, 1, "Alice", fpl_format="draft", gross_points=40, squad=gw2,
                 transactions=[swap], lost_claims=[]),
        ])

    def test_the_payload_carries_each_move_and_the_points_it_was_measured_on(
        self, _no_points_fetch,
    ):
        self._seed()
        # Squad players score 2 as recorded; the dropped one scored 7 elsewhere.
        points = {gw: _recorded_points(777) for gw in (1, 2)}
        points[2][105] = 7
        _no_points_fetch.return_value = points

        payload = _payload(_invoke(["--draft", "--format", "json"]))

        move = payload["data"]["swaps"][0]
        assert move["player_in"] == {"code": 777, "name": "Target", "team": "CHE"}
        assert move["gameweeks"] == [2]
        assert move["value"] == -5
        assert move["regret"]["value"] == 5
        alice = payload["data"]["managers"][0]["swaps"]
        assert alice["total"] == -5
        assert alice["hit_rate"] == 0.0
        meta = payload["metadata"]["swap_points"]
        assert meta["reachable"] is True
        assert meta["gameweeks"] == [1, 2]
        assert meta["unverified"] == []
        _no_points_fetch.assert_awaited_once()

    def test_only_recorded_gameweeks_are_fetched_and_a_gap_is_unverified(
        self, _no_points_fetch,
    ):
        store = _store("draft")
        for gw in (1, 3):
            store.append_rows(gw, [
                _row(gw, 1, "Alice", fpl_format="draft", gross_points=40, squad=_squad(100),
                     lost_claims=[]),
            ])
        _no_points_fetch.return_value = {gw: _recorded_points() for gw in (1, 3)}

        payload = _payload(_invoke(["--draft", "--format", "json"]))

        _no_points_fetch.assert_awaited_once()
        assert list(_no_points_fetch.await_args.args[1]) == [1, 3]
        meta = payload["metadata"]["swap_points"]
        assert meta["unverified"] == [2]
        assert meta["unpublished"] == []

    def test_unreachable_points_leave_the_measures_null_and_say_why(self):
        self._seed()

        result = _invoke(["--draft", "--format", "json"])
        payload = _payload(result)

        assert payload["data"]["swaps"][0]["value"] is None
        assert payload["data"]["managers"][0]["swaps"]["total"] is None
        assert payload["metadata"]["swap_points"]["reachable"] is False
        assert any("could not be fetched" in q for q in payload["metadata"]["qualifiers"])

    def test_the_table_shows_the_moves(self, _no_points_fetch):
        self._seed()
        _no_points_fetch.return_value = {gw: _recorded_points(777) for gw in (1, 2)}

        output = _invoke(["--draft"]).output.replace("\n", "")

        assert "Waiver and free-agent moves" in output
        assert "Target" in output
        assert "(+0:" in output



class TestClassicSwapValue:
    def _seed(self, chip: str | None = None) -> None:
        # Alice sells P105 (a MID) for Target before GW2 and takes a 4-point hit.
        store = _store()
        gw2 = [p for p in _squad(100) if p.code != 105]
        gw2.append(LedgerPlayer(name="Target", team="CHE", position="MID", code=777, points=2,
                                contributed=True))
        store.append_rows(1, [_row(1, 1, "Alice", gross_points=40, transfer_cost=0,
                                   squad=_squad(100))])
        store.append_rows(2, [_row(2, 1, "Alice", gross_points=40,
                                   transfer_cost=0 if chip else 4, squad=gw2, active_chip=chip)])

    def _transfers(self, sold_element: int = 5):
        from fpl_cli.services.league_season_classic_moves import (
            ClassicPlayer,
            read_classic_transfers,
        )

        lookup = {
            5: ClassicPlayer(code=105, name="P105", team="ARS", position="MID"),
            6: ClassicPlayer(code=106, name="P106", team="ARS", position="MID"),
            77: ClassicPlayer(code=777, name="Target", team="CHE", position="MID"),
        }
        rows = [{"element_in": 77, "element_out": sold_element, "event": 2,
                 "time": "2026-08-20T10:00:00.123Z"}]
        return {1: read_classic_transfers(rows, lookup)}

    def test_a_transfer_is_measured_and_the_hit_netted(self, _no_points_fetch, _no_transfers_fetch):
        self._seed()
        points = {gw: _recorded_points(777) for gw in (1, 2)}
        points[2][105] = 7
        _no_points_fetch.return_value = points
        _no_transfers_fetch.return_value = self._transfers()

        payload = _payload(_invoke(["--format", "json"]))

        move = payload["data"]["swaps"][0]
        assert move["kind"] == "transfer"
        assert move["value"] == -5
        assert move["firm"] is True
        assert move["week_hit"] == 4
        alice = payload["data"]["managers"][0]["swaps"]
        assert (alice["total"], alice["hits"], alice["net_total"]) == (-5, 4, -9)
        _no_transfers_fetch.assert_awaited_once_with({1: 1})

    def test_best_carries_both_sides_of_its_gain_and_marks_a_wildcard_week(
        self, _no_points_fetch, _no_transfers_fetch,
    ):
        self._seed(chip="wildcard")
        points = {gw: _recorded_points(777) for gw in (1, 2)}
        points[2][105] = 0
        _no_points_fetch.return_value = points
        _no_transfers_fetch.return_value = self._transfers()

        payload = _payload(_invoke(["--format", "json"]))

        assert payload["data"]["swaps"][0]["wildcard"] is True
        best = payload["data"]["managers"][0]["swaps"]["best"]
        assert (best["value"], best["in_points"], best["out_points"]) == (2, 2, 0)
        assert best["wildcard"] is True
        assert "(WC)" in _invoke().stdout

    def test_an_ordinary_week_is_not_marked_a_wildcard(self, _no_points_fetch, _no_transfers_fetch):
        self._seed()
        _no_points_fetch.return_value = {gw: _recorded_points(777) for gw in (1, 2)}
        _no_transfers_fetch.return_value = self._transfers()

        payload = _payload(_invoke(["--format", "json"]))

        assert payload["data"]["swaps"][0]["wildcard"] is False
        assert "(WC)" not in _invoke().stdout

    def test_the_measure_legends_print_with_the_tables(self, _no_points_fetch, _no_transfers_fetch):
        self._seed()
        _no_points_fetch.return_value = {gw: _recorded_points(777) for gw in (1, 2)}
        _no_transfers_fetch.return_value = self._transfers()

        result = _invoke()

        stdout = " ".join(result.stdout.split())
        assert "Gain: the incoming player's points" in stdout
        assert "* hindsight" in stdout

    def test_a_set_aside_week_is_named_on_the_manager_and_the_table_still_shows(
        self, _no_points_fetch, _no_transfers_fetch,
    ):
        self._seed()
        _no_points_fetch.return_value = {gw: _recorded_points(777) for gw in (1, 2)}
        # FPL lists P106 sold, the squad shows P105 gone: the two do not agree.
        _no_transfers_fetch.return_value = self._transfers(sold_element=6)

        payload = _payload(_invoke(["--format", "json"]))

        alice = payload["data"]["managers"][0]["swaps"]
        assert alice["set_aside"] == [2]
        assert (alice["moves"], alice["total"], alice["net_total"]) == (0, None, None)
        assert alice["hits"] == 4
        swap_points = payload["metadata"]["swap_points"]
        assert swap_points["unreconciled"] == [{"manager_key": 1, "gameweek": 2}]
        assert swap_points["unchecked"] == []
        output = _invoke().output
        assert "Transfers" in output
        assert "GW2" in output

    def test_an_earlier_season_says_why_classic_swaps_cannot_be_taken(self, _no_transfers_fetch):
        store = LeagueHistoryStore("2025-26", "classic", LEAGUE_ID)
        store.append_rows(1, [make_history_row(
            season="2025-26", league_id=LEAGUE_ID, gameweek=1, manager_key=1,
            manager_name="Alice", gross_points=40, squad=_squad(100),
        )])

        payload = _payload(_invoke(["--season", "2025-26", "--format", "json"]))

        assert any("only for the season in progress" in q for q in payload["metadata"]["qualifiers"])
        _no_transfers_fetch.assert_not_awaited()

    def test_unreachable_transfers_are_named(self):
        self._seed()

        payload = _payload(_invoke(["--format", "json"]))

        assert payload["data"]["swaps"] == []
        assert any("transfer history could not be fetched" in q
                   for q in payload["metadata"]["qualifiers"])

    def test_the_table_shows_hits_and_net(self, _no_points_fetch, _no_transfers_fetch):
        self._seed()
        _no_points_fetch.return_value = {gw: _recorded_points(777) for gw in (1, 2)}
        _no_transfers_fetch.return_value = self._transfers()

        output = _invoke().output.replace("\n", "")

        assert "Transfers" in output
        assert "Hits" in output


def test_an_unreachable_dataset_degrades_to_none():
    import asyncio
    import csv

    import httpx

    class _Failing:
        error: Exception = httpx.ConnectError("offline")

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def get_gameweek_points(self, gameweeks):
            raise self.error

    with (
        patch("fpl_cli.api.core_insights.CoreInsightsClient", _Failing),
        patch("fpl_cli.api.core_insights.make_core_insights_fetcher"),
    ):
        assert asyncio.run(_real_fetch_swap_points(SEASON, [1, 2, 3])) is None
        # An unwritable cache or a malformed file degrades the same way (#170).
        for error in (
            PermissionError("cache is read-only"),
            csv.Error("bad row"),
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        ):
            _Failing.error = error
            assert asyncio.run(_real_fetch_swap_points(SEASON, [1, 2, 3])) is None


class TestClassicTransferFetch:
    """The per-manager transfer fetch isolates a bad answer to the manager it came from.

    Anything else that escapes gives exit 1 and nothing on stdout under
    `--format json` (#170), losing every other manager's measures with it.
    """

    @staticmethod
    def _client(bodies: dict[int, Any], players_error: Exception | None = None):
        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return None

            async def get_players(self):
                if players_error is not None:
                    raise players_error
                return [
                    make_player(id=5, code=105, web_name="P105", team_id=1),
                    make_player(id=77, code=777, web_name="Target", team_id=1),
                ]

            async def get_teams(self):
                return [make_team(id=1, short_name="ARS")]

            async def get_manager_transfers(self, entry_id):
                body = bodies[entry_id]
                if isinstance(body, Exception):
                    raise body
                return body

        return _Client

    @staticmethod
    def _fetch(client, entries: dict[int, int]):
        import asyncio

        with patch("fpl_cli.api.fpl.FPLClient", client):
            return asyncio.run(_real_fetch_classic_transfers(entries))

    GOOD = [{"element_in": 77, "element_out": 5, "event": 2, "time": "2026-08-20T10:00:00.123Z"}]

    def test_a_good_history_is_read(self):
        result = self._fetch(self._client({11: self.GOOD}), {1: 11})

        assert result is not None and set(result) == {1}
        assert list(result[1].by_gameweek) == [2]

    def test_a_bad_answer_for_one_manager_leaves_that_manager_out_and_the_rest_in(self):
        import httpx

        bad_bodies: list[Any] = [
            httpx.ConnectError("offline"),
            PermissionError("cache is read-only"),
            ValueError("not json"),
            {"detail": "Not found."},
            None,
            "not a list",
        ]
        for bad in bad_bodies:
            result = self._fetch(self._client({11: self.GOOD, 12: bad}), {1: 11, 2: 12})

            assert result is not None, bad
            assert set(result) == {1}, bad

    def test_a_malformed_row_is_counted_not_fatal(self):
        body = ["not a row", None, *self.GOOD]

        result = self._fetch(self._client({11: body}), {1: 11})

        assert result is not None
        assert result[1].unplaced == 2
        assert list(result[1].by_gameweek) == [2]

    def test_an_unreadable_player_list_gives_none(self):
        for error in (PermissionError("cache is read-only"), ValueError("not json")):
            assert self._fetch(self._client({}, players_error=error), {1: 11}) is None


def test_a_move_label_gives_the_gain_its_two_sides_and_a_wildcard_tag():
    from fpl_cli.cli.league_season import _move_label
    from fpl_cli.services.league_season_swaps import PlaceRegret, SwapMove, SwapPlayer

    move = SwapMove(
        manager_key=1, manager_name="Alice", gameweek=4, kind="transfer",
        player_in=SwapPlayer(1, "Verbruggen", "BHA"), player_out=SwapPlayer(2, "Martinez", "AVL"),
        passed_through=[], gameweeks=[4, 5], skipped_gameweeks=[], still_held=True,
        in_points=50, out_points=16, value=34,
        regret=PlaceRegret(gameweeks=[], released_points=None, place_points=None, value=None,
                           followed=[], place_lost_at=None),
        wildcard=True,
    )

    assert _move_label(move) == "Verbruggen for Martinez GW4 (+34: 50 v 16) (WC)"


class TestAgainstTheDraft:
    @staticmethod
    def _seed(
        _no_points_fetch, _no_draft_elements_fetch, *, points: bool = True, pool: bool = False,
    ) -> None:
        import json as _json

        from fpl_cli.services.league_history_drafts import draft_snapshot_path
        from fpl_cli.services.league_season_draft import DraftElement

        store = _store("draft")
        for gw in (1, 2):
            store.append_rows(gw, [_row(gw, 1, "Alice", fpl_format="draft", entry_id=4242,
                                        gross_points=40, squad=_squad(100), lost_claims=[])])
        path = draft_snapshot_path(SEASON, LEAGUE_ID, 7)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_json.dumps({
            "choices": [
                {"draft": 7, "index": i + 1, "round": i + 1, "pick": i + 1, "entry": 4242,
                 "element": 9000 + i}
                for i in range(15)
            ],
            "league_draft": {"id": 7, "event": 1},
        }))
        _no_points_fetch.return_value = (
            {gw: _recorded_points() for gw in (1, 2)} if points else None
        )
        # Draft element ids differ from the codes, as the draft game numbers its own.
        _no_draft_elements_fetch.return_value = {
            9000 + i: DraftElement(code=100 + i, name=f"P{100 + i}", team="ARS",
                                   position=_POSITIONS[i])
            for i in range(15)
        }
        if pool:
            # Players nobody drafted, enough to field an eleven from.
            _no_draft_elements_fetch.return_value.update({
                9100 + i: DraftElement(code=300 + i, name=f"Q{300 + i}", team="CHE",
                                       position=_POSITIONS[i])
                for i in range(15)
            })

    def test_the_payload_and_table_carry_the_draft_measures(
        self, _no_points_fetch, _no_draft_elements_fetch,
    ):
        self._seed(_no_points_fetch, _no_draft_elements_fetch)

        payload = _payload(_invoke(["--draft", "--format", "json"]))

        alice = payload["data"]["managers"][0]
        assert alice["draft_hold"]["difference"] == 0
        assert alice["draft_hold"]["gameweeks"] == [1, 2]
        draft = payload["data"]["drafts"][0]
        assert (draft["first_gameweek"], draft["problem"]) == (1, None)
        assert draft["picks"][0]["player"]["code"] == 100
        # Both figures a round's points can mean, so the table can say which is which.
        assert draft["rounds"][0]["held_points"] == draft["rounds"][0]["points"]
        assert draft["picks"][0]["held_points"] == draft["picks"][0]["points"]
        out = _invoke(["--draft"]).stdout
        assert out.count("Points by draft round") == 1
        assert "(total)" in out and "drafter" in out

    def test_a_listed_draft_with_no_snapshot_is_named_in_the_payload(
        self, _no_points_fetch, _no_draft_elements_fetch, _no_listed_drafts_fetch,
    ):
        from fpl_cli.services.league_season_draft import ListedDraft

        self._seed(_no_points_fetch, _no_draft_elements_fetch)
        # FPL lists a redraft from GW2 that `league-recap --draft` never saved.
        _no_listed_drafts_fetch.return_value = [ListedDraft(7, 1), ListedDraft(8, 2)]

        payload = _payload(_invoke(["--draft", "--format", "json"]))

        first, second = payload["data"]["drafts"]
        assert (first["draft_id"], first["last_gameweek"], first["problem"]) == (7, 1, None)
        assert second["draft_id"] == 8
        assert "no snapshot of its picks was saved" in second["problem"]

    def test_an_unreadable_draft_listing_is_named_in_the_payload(
        self, _no_points_fetch, _no_draft_elements_fetch, _no_listed_drafts_fetch,
    ):
        self._seed(_no_points_fetch, _no_draft_elements_fetch)
        # The autouse stand-in returns None, as a failed league-details request does.
        payload = _payload(_invoke(["--draft", "--format", "json"]))

        assert any(
            "list of this league's drafts could not be read" in q
            for q in payload["metadata"]["qualifiers"]
        )

        _no_listed_drafts_fetch.return_value = []
        payload = _payload(_invoke(["--draft", "--format", "json"]))

        assert not any(
            "list of this league's drafts" in q for q in payload["metadata"]["qualifiers"]
        )

    def test_the_hindsight_note_is_said_once_in_the_table_and_kept_in_the_json(
        self, _no_points_fetch, _no_draft_elements_fetch,
    ):
        self._seed(_no_points_fetch, _no_draft_elements_fetch, pool=True)

        table = _invoke(["--draft"])
        payload = _payload(_invoke(["--draft", "--format", "json"]))

        said = " ".join((table.stdout + table.stderr).split())
        assert said.count("positive means the squad built since") == 1
        assert " ".join(table.stdout.split()).count("positive means the squad built since") == 1
        assert "Draft-and-hold is hindsight" not in table.stderr
        assert any("Draft-and-hold is hindsight" in q for q in payload["metadata"]["qualifiers"])
        # And the undrafted line says what "undrafted" means.
        assert "not drafted on draft day" in table.stdout

    def test_a_draft_whose_points_could_not_be_fetched_prints_no_round_table(
        self, _no_points_fetch, _no_draft_elements_fetch,
    ):
        self._seed(_no_points_fetch, _no_draft_elements_fetch, points=False)

        result = _invoke(["--draft"])
        payload = _payload(_invoke(["--draft", "--format", "json"]))

        assert "Points by draft round" not in result.stdout
        draft = payload["data"]["drafts"][0]
        assert draft["problem"] == "the player points could not be fetched"
        assert draft["rounds"] == [] and draft["picks"] == []
        assert any("isn't measured" in q for q in payload["metadata"]["qualifiers"])

    def test_a_classic_league_has_no_draft_measures(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, "Alice", gross_points=50)])

        payload = _payload(_invoke(["--format", "json"]))

        assert payload["data"]["drafts"] is None
        assert payload["data"]["managers"][0]["draft_hold"] is None


def test_the_draft_player_list_is_read_through_each_code():
    import asyncio as _asyncio

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_bootstrap_static(self):
            return {
                "teams": [{"id": 3, "short_name": "ARS"}],
                "elements": [
                    {"id": 11, "code": 223094, "web_name": "Saka", "team": 3, "element_type": 3},
                    {"id": 12, "code": 0, "web_name": "NoCode", "team": 3, "element_type": 2},
                    "junk",
                ],
            }

    with patch("fpl_cli.api.fpl_draft.FPLDraftClient", new=_Client):
        elements = _asyncio.run(_real_fetch_draft_elements())

    assert elements is not None and list(elements) == [11]
    assert (elements[11].code, elements[11].position, elements[11].team) == (223094, "MID", "ARS")


def test_the_listed_drafts_are_the_held_ones_with_their_gameweeks():
    import asyncio as _asyncio

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_league_details(self, league_id):
            return {"league": {"drafts": [
                {"id": 7, "event": 1, "draft_completed": "2026-08-01T10:00:00Z"},
                # Scheduled but not held yet: nothing has changed squads, so nothing to name.
                {"id": 8, "event": 18, "draft_completed": None},
                {"id": 9, "draft_completed": True},
                "junk",
            ]}}

    with patch("fpl_cli.api.fpl_draft.FPLDraftClient", new=_Client):
        listed = _asyncio.run(_real_fetch_listed_drafts(123))

    assert listed is not None
    assert [(d.draft_id, d.gameweek) for d in listed] == [(7, 1), (9, None)]


def test_a_failed_league_details_read_leaves_the_listing_out():
    import asyncio as _asyncio

    import httpx

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_league_details(self, league_id):
            raise httpx.ConnectError("no route")

    with patch("fpl_cli.api.fpl_draft.FPLDraftClient", new=_Client):
        assert _asyncio.run(_real_fetch_listed_drafts(123)) is None


def test_the_bench_legend_names_the_armband_only_for_classic():
    for fmt in ("classic", "draft"):
        store = _store(fmt)
        store.append_rows(1, [_row(1, 1, "Alice", fpl_format=fmt, gross_points=50,
                                   squad=_squad(100), lost_claims=[] if fmt == "draft" else None)])
        args = ["--draft"] if fmt == "draft" else []
        result = _invoke(args)
        text = " ".join((result.stdout + result.stderr).split())
        assert ("armband" in text) is (fmt == "classic"), fmt
