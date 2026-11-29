"""Tests for draft swap value and squad-place regret (issue #566, slices 2 and 3)."""

from __future__ import annotations

from fpl_cli.models.league_history import LedgerPlayer, LedgerTransaction
from fpl_cli.services.league_history import LeagueHistoryStore
from fpl_cli.services.league_season import build_league_season
from tests.conftest import make_history_row

# Codes: Alice holds 100-114, Bob 200-214. Free agents are in the 900s.
_POSITIONS = ["GK", *["DEF"] * 4, *["MID"] * 4, *["FWD"] * 2, "GK", "DEF", "MID", "FWD"]


def _points(gw: int, code: int, table: dict[tuple[int, int], int]) -> int:
    """Every player scores 1 unless the test says otherwise."""
    return table.get((gw, code), 1)


def _squad(codes: list[int], gw: int, table: dict[tuple[int, int], int]) -> list[LedgerPlayer]:
    return [
        LedgerPlayer(
            name=f"P{code}", team="ARS", position=_POSITIONS[slot], code=code,
            points=_points(gw, code, table), contributed=slot < 11,
        )
        for slot, code in enumerate(codes)
    ]


def _move(code_in: int, code_out: int, kind: str = "w") -> LedgerTransaction:
    return LedgerTransaction(
        player_in=f"P{code_in}", player_in_team="CHE", player_in_code=code_in,
        player_out=f"P{code_out}", player_out_team="ARS", player_out_code=code_out, kind=kind,
    )


def _all_points(
    gameweeks: range, table: dict[tuple[int, int], int], codes: set[int],
) -> dict[int, dict[int, int]]:
    return {gw: {code: _points(gw, code, table) for code in codes} for gw in gameweeks}


class _League:
    """A draft ledger built gameweek by gameweek, with every player's points."""

    def __init__(self, gameweeks: int = 6) -> None:
        self.store = LeagueHistoryStore("2026-27", "draft", 1)
        self.table: dict[tuple[int, int], int] = {}
        self.gameweeks = range(1, gameweeks + 1)
        self.codes: set[int] = set(range(100, 115)) | set(range(200, 215)) | set(range(900, 910))
        self.squads = {1: list(range(100, 115)), 2: list(range(200, 215))}
        self.moves: dict[tuple[int, int], list[LedgerTransaction]] = {}
        self.skip: set[tuple[int, int]] = set()

    def swap(self, gw: int, key: int, code_in: int, code_out: int) -> None:
        self.moves.setdefault((gw, key), []).append(_move(code_in, code_out))
        self.codes |= {code_in, code_out}

    def build(self, *, points: dict[int, dict[int, int]] | None | str = "all", through: int = 6):
        # Apply moves to squads as each gameweek is written.
        squads = {k: list(v) for k, v in self.squads.items()}
        for gw in self.gameweeks:
            if gw > through:
                break
            rows = []
            for key in (1, 2):
                moves = self.moves.get((gw, key), [])
                for m in moves:
                    if m.player_out_code in squads[key]:
                        squads[key][squads[key].index(m.player_out_code)] = m.player_in_code
                if (gw, key) in self.skip:
                    continue
                rows.append(make_history_row(
                    fpl_format="draft", gameweek=gw, manager_key=key, manager_name=f"M{key}",
                    gross_points=40, squad=_squad(squads[key], gw, self.table),
                    transactions=moves, lost_claims=[],
                ))
            self.store.append_rows(gw, rows)
        swap_points = (
            _all_points(self.gameweeks, self.table, self.codes) if points == "all" else points
        )
        return build_league_season(self.store, through, swap_points=swap_points)  # type: ignore[arg-type]


def _moves(result, key: int = 1):
    return [m for m in result.swaps.moves if m.manager_key == key]


def _manager(result, key: int = 1):
    return next(m for m in result.managers if m.manager_key == key).swaps


class TestSwapValue:
    def test_the_incoming_player_is_measured_while_he_stays_against_the_outgoing_one(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.swap(5, 1, 901, 900)  # 900 leaves at GW5, so he stayed GW2-4
        league.table.update({(2, 900): 6, (3, 900): 2, (4, 900): 8, (3, 105): 10})

        result = league.build()

        move = _moves(result)[0]
        assert move.gameweeks == [2, 3, 4]
        assert move.still_held is False
        assert move.in_points == 16
        assert move.out_points == 1 + 10 + 1
        assert move.value == 4

    def test_bench_points_count(self):
        league = _League()
        league.swap(2, 1, 900, 114)  # a bench slot
        league.table.update({(2, 900): 5})

        move = _moves(league.build(through=2))[0]

        assert move.in_points == 5

    def test_a_chain_in_one_gameweek_is_the_move_it_amounts_to(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.swap(2, 1, 901, 900)  # 900 dropped again before he played

        moves = _moves(league.build(through=3))

        assert len(moves) == 1
        assert (moves[0].player_in.code, moves[0].player_out.code) == (901, 105)
        assert moves[0].passed_through == ["P900"]

    def test_a_closed_loop_is_no_move(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.swap(2, 1, 105, 900)

        result = league.build(through=3)

        assert _moves(result) == []
        assert result.swaps.coverage.closed_loops == 1

    def test_a_gameweek_without_a_recorded_squad_inside_the_stay_counts_but_not_at_its_end(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.skip |= {(3, 1), (6, 1)}

        move = _moves(league.build())[0]

        assert move.gameweeks == [2, 3, 4, 5]
        assert move.still_held is True


class TestPoints:
    def test_a_gameweek_without_published_points_is_left_out_on_both_sides_and_named(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        points = _all_points(league.gameweeks, league.table, league.codes)
        del points[3]

        result = league.build(points=points, through=4)

        move = _moves(result)[0]
        assert move.gameweeks == [2, 4]
        assert move.skipped_gameweeks == [3]
        assert result.swaps.coverage.unpublished == [3]
        assert any("GW3 has no published player points" in q for q in result.qualifiers)

    def test_a_gameweek_whose_points_disagree_with_the_ledger_is_left_out(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        points = _all_points(league.gameweeks, league.table, league.codes)
        points[3][100] = 9  # the ledger recorded 1

        result = league.build(points=points, through=4)

        assert result.swaps.coverage.disagreeing == {3: 1}
        assert _moves(result)[0].gameweeks == [2, 4]
        assert any(q.startswith("GW3: the player points dataset disagrees") for q in result.qualifiers)

    def test_a_player_with_no_points_row_leaves_the_move_unmeasured_not_zero(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.swap(3, 1, 901, 106)
        points = _all_points(league.gameweeks, league.table, league.codes)
        for gw in points:
            points[gw].pop(901)

        result = league.build(points=points, through=4)

        unmeasured = next(m for m in _moves(result) if m.player_in.code == 901)
        assert unmeasured.value is None
        summary = _manager(result)
        assert (summary.moves, summary.measured) == (2, 1)
        assert summary.total == 0

    def test_a_stay_whose_every_gameweek_is_left_out_is_unmeasured_not_a_zero(self):
        league = _League()
        league.swap(2, 1, 900, 105)  # a bad move, measurable
        league.swap(6, 1, 901, 106)  # made in the latest gameweek, which gets left out
        league.table.update({(gw, 900): 0 for gw in range(1, 7)})
        league.table.update({(gw, 105): 6 for gw in range(1, 7)})
        points = _all_points(league.gameweeks, league.table, league.codes)
        points[6][100] = 9  # the ledger recorded 1: GW6 disagrees

        result = league.build(points=points, through=6)

        late = next(m for m in _moves(result) if m.player_in.code == 901)
        assert late.gameweeks == [] and late.skipped_gameweeks == [6]
        assert (late.in_points, late.out_points, late.value) == (None, None, None)
        assert late.regret.value is None
        summary = _manager(result)
        assert (summary.moves, summary.measured) == (2, 1)
        assert (summary.wins, summary.losses, summary.level) == (0, 1, 0)
        assert summary.hit_rate == 0.0
        assert summary.total == -24
        assert summary.best is not None and summary.best.player_in.code == 900
        # One firm measured move is named once, as best, not as worst too.
        assert summary.worst is None

    def test_a_dataset_with_no_published_gameweek_leaves_every_figure_null(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.swap(3, 1, 901, 106)

        result = league.build(points={}, through=4)

        assert all(m.value is None and m.regret.value is None for m in _moves(result))
        summary = _manager(result)
        assert (summary.moves, summary.measured) == (2, 0)
        assert summary.total is None
        assert summary.hit_rate is None
        assert summary.best is None and summary.worst is None
        assert summary.regret_total is None
        assert result.swaps.coverage.unpublished == [1, 2, 3, 4]

    def test_a_gameweek_the_ledger_never_recorded_is_unverified_and_left_out(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.skip |= {(3, 1), (3, 2)}  # nobody's GW3 was captured
        league.table[(3, 900)] = 50  # and the dataset's GW3 has nothing to be checked against

        result = league.build(through=4)

        assert result.swaps.coverage.unverified == [3]
        move = _moves(result)[0]
        assert move.gameweeks == [2, 4]
        assert move.skipped_gameweeks == [3]
        assert move.in_points == 2
        assert any(q.startswith("GW3: no recorded squads") for q in result.qualifiers)

    def test_unreachable_points_leave_every_figure_null(self):
        league = _League()
        league.swap(2, 1, 900, 105)

        result = league.build(points=None, through=3)

        assert _moves(result)[0].value is None
        assert _manager(result).total is None
        assert _manager(result).regret_total is None
        assert any("could not be fetched" in q for q in result.qualifiers)


class TestRegret:
    def test_the_place_is_followed_through_later_moves(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.swap(4, 1, 901, 900)
        league.table.update({(gw, 105): 5 for gw in range(2, 7)})
        league.table.update({(2, 900): 3, (3, 900): 0, (4, 901): 7})

        move = next(m for m in _moves(league.build()) if m.player_out.code == 105)

        regret = move.regret
        assert regret.gameweeks == [2, 3, 4, 5, 6]
        assert regret.followed == [900, 901]
        assert regret.released_points == 25
        assert regret.place_points == 3 + 0 + 7 + 1 + 1
        assert regret.value == 13
        assert regret.place_lost_at is None

    def test_a_place_changed_twice_counts_once_in_the_managers_regret(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.swap(5, 1, 901, 900)
        league.table.update({(gw, 105): 6 for gw in range(2, 7)})
        league.table.update({(gw, 900): 2 for gw in range(2, 7)})
        league.table.update({(5, 901): 10, (6, 901): 10})

        result = league.build()

        first = next(m for m in _moves(result) if m.player_out.code == 105)
        second = next(m for m in _moves(result) if m.player_out.code == 900)
        # 105 over GW2-6 scored 30; the place scored 2 + 2 + 2 + 10 + 10 = 26.
        assert first.regret.value == 4
        assert first.continues_place is False
        # 900 over GW5-6 scored 4 against 20 from his successor, a stretch the
        # first move's regret already includes.
        assert second.regret.value == -16
        assert second.continues_place is True
        summary = _manager(result)
        assert summary.regret_total == 4
        assert summary.regret_measured == 1
        assert summary.worst_regret is first

    def test_separate_places_each_count_in_the_managers_regret(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.swap(3, 1, 901, 106)
        league.table.update({(gw, 105): 5 for gw in range(2, 7)})
        league.table.update({(gw, 106): 4 for gw in range(3, 7)})

        result = league.build()

        regrets = [m.regret.value for m in _moves(result)]
        assert all(not m.continues_place for m in _moves(result))
        summary = _manager(result)
        assert summary.regret_measured == 2
        assert summary.regret_total == sum(r for r in regrets if r is not None)

    def test_a_trade_breaks_the_trail(self):
        store = LeagueHistoryStore("2026-27", "draft", 1)
        table: dict[tuple[int, int], int] = {}
        squad = list(range(100, 115))
        for gw in range(1, 5):
            if gw == 2:
                squad[5] = 900
            if gw == 4:
                squad[5] = 960  # arrived by trade: no transaction
            moves = [_move(900, 105)] if gw == 2 else []
            store.append_rows(gw, [make_history_row(
                fpl_format="draft", gameweek=gw, manager_key=1, manager_name="M1",
                gross_points=40, squad=_squad(squad, gw, table), transactions=moves,
                lost_claims=[],
            )])
        codes = set(range(100, 115)) | {900, 960}
        result = build_league_season(store, 4, swap_points=_all_points(range(1, 5), table, codes))

        regret = result.swaps.moves[0].regret
        assert regret.gameweeks == [2, 3]
        assert regret.place_lost_at == 4


class TestTotals:
    def test_totals_hit_rate_and_best_and_worst(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        league.swap(3, 1, 901, 106)
        league.swap(4, 1, 902, 107)
        league.table.update({(gw, 900): 4 for gw in range(2, 7)})  # +3 a week, 5 weeks
        league.table.update({(gw, 106): 3 for gw in range(3, 7)})  # 901 loses 2 a week
        # 902 for 107 is level.

        summary = _manager(league.build())

        assert summary.moves == summary.measured == 3
        assert summary.total == 15 - 8 + 0
        assert (summary.wins, summary.losses, summary.level) == (1, 1, 1)
        assert summary.hit_rate == round(1 / 3, 3)
        assert summary.best is not None and summary.best.player_in.code == 900
        assert summary.worst is not None and summary.worst.player_in.code == 901

    def test_a_manager_with_no_moves_has_a_measured_zero(self):
        league = _League()
        league.swap(2, 1, 900, 105)

        summary = _manager(league.build(through=3), key=2)

        assert summary.moves == 0
        assert summary.total == 0
        assert summary.hit_rate is None
        assert summary.best is None

    def test_classic_has_no_swap_measures(self):
        store = LeagueHistoryStore("2026-27", "classic", 1)
        store.append_rows(1, [make_history_row(gameweek=1, manager_key=1, gross_points=50)])

        result = build_league_season(store, 1, swap_points={})

        assert result.swaps is None
        assert result.managers[0].swaps is None


class TestRedraft:
    def _snapshot(self, draft_id: int, event: int | None) -> None:
        import json

        from fpl_cli.services.league_history_drafts import draft_snapshot_path

        path = draft_snapshot_path("2026-27", 1, draft_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        body: dict = {"choices": []}
        if event is not None:
            body["league_draft"] = {"id": draft_id, "event": event}
        path.write_text(json.dumps(body), encoding="utf-8")

    def test_a_redraft_ends_every_stay_and_trail_the_gameweek_before(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        # The same manager drafts 900 again at the GW4 redraft and keeps him.
        self._snapshot(1, 1)
        self._snapshot(2, 4)

        result = league.build()

        move = _moves(result)[0]
        assert move.gameweeks == [2, 3]
        assert move.regret.gameweeks == [2, 3]
        assert result.swaps.redrafts == [4]
        assert move.still_held is False, "the stay ended at the redraft"
        assert any("A redraft came into force in GW4" in q for q in result.qualifiers)

    def test_a_snapshot_with_no_gameweek_is_named(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        self._snapshot(1, None)

        result = league.build(through=3)

        assert result.swaps.unplaced_drafts == 1
        assert any("could not be placed" in q for q in result.qualifiers)

    def test_the_nearest_later_redraft_cuts_each_move(self):
        league = _League(gameweeks=8)
        league.swap(2, 1, 900, 105)
        league.swap(5, 1, 901, 106)
        self._snapshot(1, 1)
        self._snapshot(2, 4)
        self._snapshot(3, 7)

        result = league.build(through=8)

        by_in = {m.player_in.code: m for m in _moves(result)}
        assert by_in[900].gameweeks == [2, 3]
        assert by_in[901].gameweeks == [5, 6]
        assert result.swaps.redrafts == [4, 7]

    def test_a_draft_at_or_before_the_start_cuts_nothing(self):
        league = _League()
        league.swap(2, 1, 900, 105)
        self._snapshot(1, 1)

        move = _moves(league.build())[0]

        assert move.gameweeks == [2, 3, 4, 5, 6]
        assert move.still_held is True

    def test_a_lost_draft_marker_still_places_its_redraft(self):
        import json

        from fpl_cli.services.league_history_drafts import lost_draft_path

        league = _League()
        league.swap(2, 1, 900, 105)
        self._snapshot(1, 1)
        marker = lost_draft_path("2026-27", 1, 2)
        marker.write_text(json.dumps({"draft_id": 2, "league_draft": {"id": 2, "event": 4}}),
                          encoding="utf-8")

        move = _moves(league.build())[0]

        assert move.gameweeks == [2, 3]

    def test_an_unreadable_snapshot_is_counted_as_unplaced(self):
        from fpl_cli.services.league_history_drafts import draft_snapshot_path

        league = _League()
        league.swap(2, 1, 900, 105)
        path = draft_snapshot_path("2026-27", 1, 1)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")

        result = league.build(through=3)

        assert result.swaps.unplaced_drafts == 1
        assert any("can't be read" in q for q in result.qualifiers)

    def test_no_draft_recorded_says_a_redraft_could_not_be_seen(self):
        league = _League()
        league.swap(2, 1, 900, 105)

        result = league.build(through=3)

        assert result.swaps.drafts_recorded is False
        assert any("No draft is recorded" in q for q in result.qualifiers)
