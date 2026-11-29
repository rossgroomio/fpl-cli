"""Tests for classic transfers as season swap moves (issue #566)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fpl_cli.models.league_history import LedgerPlayer
from fpl_cli.services.league_history import LeagueHistoryStore
from fpl_cli.services.league_season import build_league_season
from fpl_cli.services.league_season_classic_moves import (
    ClassicPlayer,
    ClassicTransfer,
    collapse_gameweek,
    read_classic_transfers,
    reconciles,
)
from fpl_cli.services.league_season_swaps import SwapPlayer
from tests.conftest import make_history_row

_T0 = datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc)


def _t(out: int, into: int, *, seconds: float = 0.0, position: str = "MID", gw: int = 2):
    return ClassicTransfer(
        gameweek=gw, time=_T0 + timedelta(seconds=seconds),
        player_out=SwapPlayer(out, f"P{out}", "ARS"), player_in=SwapPlayer(into, f"P{into}", "CHE"),
        position=position,
    )


def _pairs(moves):
    return sorted((m.player_out.code, m.player_in.code) for m in moves)


class TestCollapse:
    def test_a_lone_transfer_is_firm(self):
        moves, closed = collapse_gameweek([_t(1, 2)])

        assert _pairs(moves) == [(1, 2)]
        assert moves[0].firm is True
        assert moves[0].group_size == 1
        assert closed == 0

    def test_moves_in_one_position_confirmed_together_are_not_firm(self):
        moves, _ = collapse_gameweek([_t(1, 2), _t(3, 4, seconds=0.2)])

        assert all(not m.firm for m in moves)
        assert all(m.group_size == 2 for m in moves)

    def test_moves_in_different_positions_confirmed_together_are_firm(self):
        moves, _ = collapse_gameweek([_t(1, 2), _t(3, 4, seconds=0.2, position="DEF")])

        assert all(m.firm for m in moves)

    def test_moves_in_one_position_confirmed_separately_are_firm(self):
        moves, _ = collapse_gameweek([_t(1, 2), _t(3, 4, seconds=90)])

        assert all(m.firm for m in moves)
        assert all(m.group_size == 2 for m in moves)

    def test_a_chain_collapses_end_to_end(self):
        moves, _ = collapse_gameweek([_t(1, 2), _t(2, 3, seconds=60)])

        assert _pairs(moves) == [(1, 3)]
        assert moves[0].passed_through == ("P2",)
        assert moves[0].firm is True

    def test_a_player_sold_and_bought_back_in_his_slot_is_no_move(self):
        moves, closed = collapse_gameweek([_t(1, 2), _t(2, 1, seconds=60)])

        assert moves == []
        assert closed == 1

    def test_a_player_bought_back_in_another_slot_hands_the_place_on(self):
        # Sell A for B, then sell C to buy A back: B in for C.
        moves, _ = collapse_gameweek([_t(1, 2), _t(3, 1, seconds=60)])

        assert _pairs(moves) == [(3, 2)]
        assert moves[0].firm is False


class TestReconcile:
    def test_matches_the_change_of_squad(self):
        moves, _ = collapse_gameweek([_t(1, 2)])

        assert reconciles(moves, frozenset({1, 9}), frozenset({2, 9})) is True
        assert reconciles(moves, frozenset({1, 9}), frozenset({1, 9})) is False
        assert reconciles(moves, None, frozenset({2, 9})) is None


def test_a_transfer_naming_an_unknown_player_is_counted_not_guessed():
    lookup = {5: ClassicPlayer(code=105, name="P105", team="ARS", position="MID")}
    read = read_classic_transfers(
        [{"element_in": 999, "element_out": 5, "event": 2, "time": "2026-08-20T10:00:00Z"}],
        lookup,
    )

    assert read.by_gameweek == {}
    assert read.unplaced == 1


# ---------------------------------------------------------------------------
# Through the season sweep
# ---------------------------------------------------------------------------

_POSITIONS = ["GK", *["DEF"] * 4, *["MID"] * 4, *["FWD"] * 2, "GK", "DEF", "MID", "FWD"]


def _squad(codes: list[int]) -> list[LedgerPlayer]:
    return [
        LedgerPlayer(name=f"P{c}", team="ARS", position=_POSITIONS[i], code=c, points=1,
                     contributed=i < 11)
        for i, c in enumerate(codes)
    ]


def _lookup(codes: set[int]) -> dict[int, ClassicPlayer]:
    # Element id = code + 10000, so a test that joins on the wrong one fails.
    return {
        c + 10000: ClassicPlayer(code=c, name=f"P{c}", team="ARS", position="MID")
        for c in codes
    }


def _row(t: tuple[int, int, int], seconds: float = 0.0) -> dict:
    out, into, gw = t
    return {
        "element_out": out + 10000, "element_in": into + 10000, "event": gw,
        "time": (_T0 + timedelta(days=gw, seconds=seconds)).isoformat(),
    }


def _season(squads: dict[int, list[int]], *, chips: dict[int, str] | None = None,
            hits: dict[int, int] | None = None):
    store = LeagueHistoryStore("2026-27", "classic", 1)
    for gw, codes in squads.items():
        store.append_rows(gw, [make_history_row(
            gameweek=gw, manager_key=1, gross_points=40, squad=_squad(codes),
            transfer_cost=(hits or {}).get(gw, 0), active_chip=(chips or {}).get(gw),
        )])
    return store


def _points(gws, codes: set[int], extra: dict[tuple[int, int], int] | None = None):
    extra = extra or {}
    return {gw: {c: extra.get((gw, c), 1) for c in codes} for gw in gws}


BASE = list(range(100, 115))


def _with(base: list[int], out: int, into: int) -> list[int]:
    return [into if c == out else c for c in base]


class TestSweep:
    def test_a_free_hit_week_is_neither_a_move_nor_a_measured_gameweek(self):
        after = _with(BASE, 105, 900)
        free_hit = _with(BASE, 106, 901)
        store = _season({1: BASE, 2: after, 3: free_hit, 4: after}, chips={3: "freehit"})
        codes = set(BASE) | {900, 901}
        read = read_classic_transfers(
            [_row((105, 900, 2)), _row((106, 901, 3)), _row((901, 106, 4))], _lookup(codes),
        )

        result = build_league_season(
            store, 4, swap_points=_points(range(1, 5), codes), classic_transfers={1: read},
        )

        moves = result.swaps.moves
        assert [(m.player_out.code, m.player_in.code) for m in moves] == [(105, 900)]
        assert moves[0].gameweeks == [2, 4]
        assert 3 in moves[0].skipped_gameweeks

    def test_transfers_that_do_not_match_the_squad_change_are_set_aside(self):
        store = _season({1: BASE, 2: _with(BASE, 105, 900)})
        codes = set(BASE) | {900, 901}
        read = read_classic_transfers([_row((105, 901, 2))], _lookup(codes))

        result = build_league_season(
            store, 2, swap_points=_points(range(1, 3), codes), classic_transfers={1: read},
        )

        assert result.swaps.moves == []
        assert result.swaps.coverage.unreconciled == [(1, 2)]
        assert any("don't account for the change" in q for q in result.qualifiers)

    def test_best_and_worst_come_from_firm_moves_and_hits_are_netted_once(self):
        gw2 = _with(_with(BASE, 105, 900), 106, 901)
        store = _season({1: BASE, 2: gw2, 3: gw2}, hits={2: 4})
        codes = set(BASE) | {900, 901}
        # Two MIDs confirmed together: unfirm. Both sold players blank afterwards.
        read = read_classic_transfers(
            [_row((105, 900, 2)), _row((106, 901, 2), seconds=0.1)], _lookup(codes),
        )
        points = _points(range(1, 4), codes, {(gw, c): 0 for gw in (2, 3) for c in (105, 106)})

        result = build_league_season(store, 3, swap_points=points, classic_transfers={1: read})

        summary = result.managers[0].swaps
        assert all(not m.firm for m in result.swaps.moves)
        assert summary.best is None and summary.worst is None
        assert summary.total == 4
        assert summary.hits == 4
        assert summary.net_total == 0
        assert all(m.week_hit == 4 for m in result.swaps.moves)

    def test_a_manager_whose_history_failed_is_named(self):
        store = _season({1: BASE, 2: BASE})

        result = build_league_season(store, 2, swap_points=_points(range(1, 3), set(BASE)),
                                     classic_transfers={})

        assert result.swaps.coverage.transfers_missing == [1]
        assert result.managers[0].swaps.total is None
