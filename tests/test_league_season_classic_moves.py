"""Tests for classic transfers as season swap moves (issue #566)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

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
            hits: dict[int, int | None] | None = None, coarse: set[int] | None = None,
            unknown: set[int] | None = None):
    """One manager's ledger. A gameweek in `coarse` holds headline numbers only
    (no squad, so no chip either) and one in `unknown` is a failed capture;
    `hits` of None records no cost for that gameweek."""
    store = LeagueHistoryStore("2026-27", "classic", 1)
    for gw, codes in squads.items():
        if gw in (coarse or set()):
            row = make_history_row(
                gameweek=gw, manager_key=1, tier="coarse", gross_points=40, transfer_cost=0,
            )
        elif gw in (unknown or set()):
            row = make_history_row(gameweek=gw, manager_key=1, capture_status="unknown")
        else:
            row = make_history_row(
                gameweek=gw, manager_key=1, gross_points=40, squad=_squad(codes),
                transfer_cost=(hits or {}).get(gw, 0),
                active_chip=(chips or {}).get(gw),
            )
        store.append_rows(gw, [row])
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

    def test_a_manager_whose_only_transfers_were_set_aside_is_not_a_measured_zero(self):
        store = _season({1: BASE, 2: _with(BASE, 105, 900)}, hits={2: 8})
        codes = set(BASE) | {900, 901}
        read = read_classic_transfers([_row((105, 901, 2))], _lookup(codes))

        result = build_league_season(
            store, 2, swap_points=_points(range(1, 3), codes), classic_transfers={1: read},
        )

        summary = result.managers[0].swaps
        assert summary.set_aside == [2]
        assert summary.total is None
        assert summary.regret_total is None
        assert summary.net_total is None
        assert summary.hits == 8

    def test_net_is_withheld_when_a_gameweek_with_a_hit_was_set_aside(self):
        gw2 = _with(BASE, 105, 900)
        store = _season({1: BASE, 2: gw2, 3: _with(gw2, 106, 902)}, hits={3: 8})
        codes = set(BASE) | {900, 901, 902}
        # GW3's transfer names 901, the squad shows 902: set aside, hit and all.
        read = read_classic_transfers(
            [_row((105, 900, 2)), _row((106, 901, 3))], _lookup(codes),
        )

        result = build_league_season(
            store, 3, swap_points=_points(range(1, 4), codes), classic_transfers={1: read},
        )

        summary = result.managers[0].swaps
        assert summary.total is not None and summary.moves == 1
        assert summary.set_aside == [3]
        assert summary.hits == 8
        assert summary.net_total is None

    def test_net_is_withheld_for_a_move_in_a_gameweek_with_no_recorded_hit(self):
        store = _season({1: BASE, 2: _with(BASE, 105, 900)}, hits={2: None})
        codes = set(BASE) | {900}
        read = read_classic_transfers([_row((105, 900, 2))], _lookup(codes))

        result = build_league_season(
            store, 2, swap_points=_points(range(1, 3), codes), classic_transfers={1: read},
        )

        summary = result.managers[0].swaps
        assert summary.total is not None
        assert result.swaps.moves[0].week_hit is None
        assert summary.net_total is None

    def test_a_squad_that_changed_with_no_transfers_listed_is_set_aside(self):
        # An empty list, a truncated one, and a list whose rows were all
        # unplaced look the same: the squad moved and FPL names nothing.
        store = _season({1: BASE, 2: _with(BASE, 105, 900)}, hits={2: 4})
        codes = set(BASE) | {900}

        result = build_league_season(
            store, 2, swap_points=_points(range(1, 3), codes),
            classic_transfers={1: read_classic_transfers([], _lookup(codes))},
        )

        assert result.swaps.coverage.unreconciled == [(1, 2)]
        summary = result.managers[0].swaps
        assert summary.total is None and summary.net_total is None
        assert summary.hits == 4
        assert any("none are listed" in q for q in result.qualifiers)

    def test_a_truncated_history_names_the_gameweek_it_lost(self):
        gw2 = _with(BASE, 105, 900)
        store = _season({1: BASE, 2: gw2, 3: _with(gw2, 106, 901)})
        codes = set(BASE) | {900, 901}
        read = read_classic_transfers([_row((105, 900, 2))], _lookup(codes))

        result = build_league_season(
            store, 3, swap_points=_points(range(1, 4), codes), classic_transfers={1: read},
        )

        assert result.swaps.coverage.unreconciled == [(1, 3)]
        assert [(m.player_out.code, m.player_in.code) for m in result.swaps.moves] == [(105, 900)]

    @pytest.mark.parametrize("variant", ["missing", "coarse", "unknown"])
    def test_a_gap_in_the_ledger_leaves_both_sides_unchecked_not_blamed(self, variant):
        # GW2 holds no squad (never captured, headline numbers only, or a failed
        # capture), so neither GW2's transfers nor GW3's, which are measured
        # against the last recorded squad, have anything to be checked against.
        gw3 = _with(_with(BASE, 105, 900), 106, 901)
        squads = {1: BASE, 2: BASE, 3: gw3}
        if variant == "missing":
            del squads[2]
        store = _season(
            squads, coarse={2} if variant == "coarse" else None,
            unknown={2} if variant == "unknown" else None,
        )
        codes = set(BASE) | {900, 901}
        read = read_classic_transfers(
            [_row((105, 900, 2)), _row((106, 901, 3))], _lookup(codes),
        )

        result = build_league_season(
            store, 3, swap_points=_points(range(1, 4), codes), classic_transfers={1: read},
        )

        coverage = result.swaps.coverage
        assert coverage.unchecked == [(1, 2), (1, 3)]
        assert coverage.unreconciled == []
        assert result.swaps.moves == []
        assert any("no recorded squad on one side" in q for q in result.qualifiers)
        assert not any("don't account for the change" in q for q in result.qualifiers)

    @pytest.mark.parametrize("row", ["coarse", "unknown"])
    def test_a_free_hit_week_the_ledger_cannot_name_is_not_counted_as_moves(self, row):
        # GW3 was a free hit, but its row holds no chip. Counted as ordinary
        # transfers, its pick 901 would be one move in GW3 and, bought again
        # for real in GW4, a second over the same stay.
        after = _with(BASE, 105, 900)
        real = _with(after, 108, 901)
        squads = {1: BASE, 2: after, 3: after, 4: real}
        store = _season(
            squads, coarse={3} if row == "coarse" else None,
            unknown={3} if row == "unknown" else None,
        )
        codes = set(BASE) | {900, 901, 902}
        read = read_classic_transfers(
            [_row((105, 900, 2)), _row((106, 901, 3)), _row((107, 902, 3), seconds=90),
             _row((108, 901, 4))],
            _lookup(codes),
        )

        result = build_league_season(
            store, 4, swap_points=_points(range(1, 5), codes), classic_transfers={1: read},
        )

        assert result.swaps.coverage.unchecked == [(1, 3), (1, 4)]
        assert [(m.player_out.code, m.player_in.code) for m in result.swaps.moves] == [(105, 900)]
        assert result.managers[0].swaps.net_total is None

    def test_a_recorded_free_hit_still_lets_the_next_real_move_through(self):
        # The control for the two above: with the chip on the row, GW3 is
        # skipped and GW4's transfer reconciles against the pre-free-hit squad.
        after = _with(BASE, 105, 900)
        real = _with(after, 108, 901)
        store = _season({1: BASE, 2: after, 3: _with(after, 106, 901), 4: real},
                        chips={3: "freehit"})
        codes = set(BASE) | {900, 901}
        read = read_classic_transfers(
            [_row((105, 900, 2)), _row((106, 901, 3)), _row((108, 901, 4))], _lookup(codes),
        )

        result = build_league_season(
            store, 4, swap_points=_points(range(1, 5), codes), classic_transfers={1: read},
        )

        assert result.swaps.coverage.unchecked == []
        assert [(m.player_out.code, m.player_in.code) for m in result.swaps.moves] == [
            (105, 900), (108, 901),
        ]

    def test_worst_regret_never_names_an_unfirm_pairing(self):
        gw2 = _with(_with(BASE, 105, 900), 106, 901)
        store = _season({1: BASE, 2: gw2, 3: gw2})
        codes = set(BASE) | {900, 901}
        read = read_classic_transfers(
            [_row((105, 900, 2)), _row((106, 901, 2), seconds=0.1)], _lookup(codes),
        )
        # The players sold go on to score; the ones bought score what the ledger
        # recorded for them, a point a week.
        extra = {(gw, c): 10 for gw in (2, 3) for c in (105, 106)}

        result = build_league_season(
            store, 3, swap_points=_points(range(1, 4), codes, extra),
            classic_transfers={1: read},
        )

        summary = result.managers[0].swaps
        assert all(not m.firm for m in result.swaps.moves)
        assert summary.worst_regret is None
        assert summary.regret_total is not None and summary.regret_total > 0

    def test_nineteen_managers_read_the_same_in_any_order(self):
        keys = list(range(1, 20))
        codes = set(BASE) | {900 + k for k in keys}

        def build(order: list[int]):
            store = LeagueHistoryStore("2026-27", "classic", 1)
            reads = {}
            for gw in (1, 2, 3):
                rows = []
                for k in order:
                    out = BASE[5 + k % 8]
                    squad = _with(BASE, out, 900 + k) if gw >= 2 else BASE
                    rows.append(make_history_row(
                        gameweek=gw, manager_key=k, manager_name=f"Manager {k}",
                        gross_points=40 + k, squad=_squad(squad),
                        transfer_cost=4 if gw == 2 and k % 3 == 0 else 0,
                    ))
                store.append_rows(gw, rows)
            for k in order:
                out = BASE[5 + k % 8]
                reads[k] = read_classic_transfers([_row((out, 900 + k, 2))], _lookup(codes))
            return build_league_season(
                store, 3, swap_points=_points(range(1, 4), codes), classic_transfers=reads,
            )

        forward, backward = build(keys), build(list(reversed(keys)))

        assert len(forward.managers) == 19
        assert forward.swaps.coverage.unreconciled == [] == forward.swaps.coverage.unchecked
        assert [(m.manager_key, m.swaps) for m in forward.managers] == [
            (m.manager_key, m.swaps) for m in backward.managers
        ]
        assert forward.swaps.moves == backward.swaps.moves
        # Every point is one, so each gain is level and the net is the hit alone.
        assert {m.swaps.net_total for m in forward.managers} == {0, -4}
